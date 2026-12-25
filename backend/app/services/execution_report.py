"""Pure helpers for correlating backup evidence without guessing coverage."""

import re


def snapshot_evidence(snapshots: list[dict], snapshot_id: str | None, job_id: str, run_id: str) -> dict | None:
    """Accept only one matching snapshot with the run's tags and a full ID.

    A short restic ID is usable only when the listing contains exactly one
    matching full ID. The tags prevent another run's snapshot being attributed
    to this execution. Metadata is evidence of roots/filters, not file reads.
    """
    if not snapshot_id or not re.fullmatch(r"[0-9a-f]{8,64}", snapshot_id):
        return None
    matches = [
        snap
        for snap in snapshots
        if isinstance(snap, dict)
        and isinstance(snap.get("id"), str)
        and re.fullmatch(r"[0-9a-f]{64}", snap["id"])
        and snap["id"].startswith(snapshot_id)
    ]
    if len(matches) != 1:
        return None
    snap = matches[0]
    if not {f"job:{job_id}", f"run:{run_id}"}.issubset(snap.get("tags") or []):
        return None

    # Do not store the full raw repository response. Missing fields are
    # unknown rather than empty, which could imply that no filters applied.
    def strings(key):
        value = snap.get(key)
        return value if isinstance(value, list) and all(isinstance(v, str) for v in value) else None

    return {
        "snapshot_id": snap["id"],
        "tree": snap.get("tree"),
        "paths": strings("paths"),
        "excludes": strings("excludes"),
    }
