"""Pure helpers for exact snapshot identity and bounded sample evidence."""

import hashlib
import random
import re
from pathlib import Path, PurePosixPath

from app.services.execution_report import snapshot_evidence


def resolve_snapshot(snapshots, snapshot_id, job_id, run_id, *, historical=False):
    evidence = snapshot_evidence(snapshots, snapshot_id, job_id, run_id)
    if evidence:
        match = next(s for s in snapshots if isinstance(s, dict) and s.get("id") == evidence["snapshot_id"])
        evidence["tags"] = list(match.get("tags") or [])
        evidence["run_tags"] = "match"
        return evidence
    if not historical or not re.fullmatch(r"[0-9a-f]{8,64}", snapshot_id or ""):
        return None
    matches = [
        s
        for s in snapshots
        if isinstance(s, dict)
        and isinstance(s.get("id"), str)
        and re.fullmatch(r"[0-9a-f]{64}", s["id"])
        and s["id"].startswith(snapshot_id)
    ]
    if len(matches) != 1:
        return None
    snap = matches[0]
    tags = snap.get("tags") or []
    if not isinstance(tags, list) or not all(isinstance(t, str) for t in tags):
        return None
    if any(
        t.startswith("run:") and t != f"run:{run_id}" or t.startswith("job:") and t != f"job:{job_id}" for t in tags
    ):
        return None

    # Legacy snapshots may have no Arkive tags. The recorded target and
    # unique snapshot ID establish identity, not verification of missing tags.
    def strings(key):
        value = snap.get(key)
        return value if isinstance(value, list) and all(isinstance(v, str) for v in value) else None

    return {
        "snapshot_id": snap["id"],
        "paths": strings("paths"),
        "excludes": strings("excludes"),
        "legacy_identity": True,
        "run_tags": "unknown",
    }


def compare(expected, observed):
    if not all(isinstance(values, list) and all(isinstance(v, str) for v in values) for values in (expected, observed)):
        return "unknown"
    return "match" if set(expected) == set(observed) else "mismatch"


def choose_files(entries, policy):
    candidates = []
    seen = set()
    for entry in entries:
        path, size = entry.get("path"), entry.get("size")
        if not isinstance(path, str) or not path.startswith("/") or type(size) is not int or path in seen:
            continue
        # Restic --include is a glob, not a literal path. Do not select glob
        # metacharacters, traversal or noncanonical paths.
        if (
            path == "/"
            or str(PurePosixPath(path)) != path
            or ".." in PurePosixPath(path).parts
            or any(c in path for c in "*?[]\\")
            or any(ord(c) < 32 for c in path)
            or not 0 <= size <= policy.max_file_bytes
        ):
            continue
        candidates.append((path, size))
        seen.add(path)
    random.shuffle(candidates)  # nosec B311 - non-security sampling
    chosen = []
    total = 0
    for path, size in candidates:
        if total + size <= policy.max_total_bytes:
            chosen.append((path, size))
            total += size
        if len(chosen) >= policy.max_files:
            break
    return chosen


def hash_sample(root: Path, path: str, expected_size: int) -> str:
    restored = root / path.lstrip("/")
    if not restored.resolve().is_relative_to(root.resolve()) or restored.is_symlink() or not restored.is_file():
        raise ValueError("Exact restored file missing or unsafe")
    if restored.stat().st_size != expected_size:
        raise ValueError("Restored file size differs from snapshot listing")
    with restored.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()
