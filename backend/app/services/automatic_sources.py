"""Conservative, read-only source selection for opt-in Docker file backups.

The discovery inventory is ephemeral. Never persist it as watched directories.
Root readability is not proof of backup coverage or application consistency.
"""

import configparser
import os
from pathlib import Path

from app.utils.directory_excludes import _matches_prefix, filter_explicit_sources

SETTING = "automatic_docker_backup"
AUTO_JOB_TYPES = {"full", "custom"}
USER_EXCLUDED_REASON = "Excluded by user mount policy"
# These are direct network backends, not wrappers around a local filesystem.
NETWORK_REMOTE_TYPES = {"pcloud", "b2", "s3", "drive", "dropbox", "sftp", "onedrive", "webdav", "azureblob"}


def _absolute(path: str) -> str:
    if not isinstance(path, str) or not path.startswith("/") or any(ord(c) < 32 or ord(c) == 127 for c in path):
        raise ValueError("Invalid absolute backup path")
    if ".." in path.split("/"):
        raise ValueError("Parent traversal in backup path")
    return "/" + os.path.normpath(path).lstrip("/")


def _under(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip("/") + "/")


def _overlap(a: str, b: str) -> bool:
    return _under(a, b) or _under(b, a)


def local_repository_paths(repositories: list[str], rclone_config: Path) -> list[str]:
    """Resolve direct local repositories and absolute rclone aliases.

    Unknown wrappers and environment overrides are not guessed. Refuse the
    automatic run when storage cannot be classified, without logging secrets.
    """
    result = []
    parser = configparser.ConfigParser(interpolation=None)
    if any(repo.startswith("rclone:") for repo in repositories):
        if any(key.startswith("RCLONE_CONFIG_") or key == "RCLONE_ALIAS_REMOTE" for key in os.environ):
            raise ValueError("Cannot verify repository paths with rclone configuration overrides")
        try:
            with rclone_config.open() as stream:
                parser.read_file(stream)
        except (OSError, configparser.Error, UnicodeError):
            raise ValueError("Cannot verify rclone repository paths") from None
        if parser.defaults():
            raise ValueError("Cannot verify rclone repository paths with inherited defaults")
    for repo in repositories:
        if not repo.startswith("rclone:"):
            result.append(_absolute(repo))
            continue
        _, remote, relative = repo.split(":", 2)
        if remote not in parser:
            raise ValueError("Cannot verify repository: configured rclone remote is missing")
        section = parser[remote]
        kind = section.get("type", "").strip().lower()
        if kind in NETWORK_REMOTE_TYPES:
            continue
        if kind != "alias":
            raise ValueError("Cannot verify repository: unsupported rclone backend for automatic backup")
        root = section.get("remote", "")
        if not root.startswith("/") or relative.startswith("/") or ".." in relative.split("/"):
            raise ValueError("Cannot verify repository: rclone alias must use an absolute local path")
        result.append(_absolute(os.path.join(root, relative)))
    # Account for an existing symlink in the repository path as well.
    return sorted({p for path in result for p in (path, os.path.realpath(path))})


def _own_mappings(inventory: dict) -> list[tuple[str, str]]:
    mappings = []
    for item in inventory["mounts"]:
        if item["type"] not in ("bind", "volume") or not item["source"].startswith("/"):
            continue
        for consumer in item["consumers"]:
            if consumer["is_arkive"] and consumer["destination"].startswith("/"):
                mappings.append((_absolute(item["source"]), _absolute(consumer["destination"])))
    return sorted(set(mappings), key=lambda pair: (-len(pair[1]), pair))


def _host_path(path: str, mappings: list[tuple[str, str]]) -> str | None:
    for host, dest in mappings:
        if _under(path, dest):
            return _absolute(os.path.join(host, os.path.relpath(path, dest)))
    return None


def validate_manual_storage(
    paths: list[str], repository_paths: list[str], mappings: list[tuple[str, str]] | None = None
) -> None:
    mappings = mappings or []
    repositories = {_absolute(p) for p in repository_paths}
    repo_hosts = {host for p in repositories if (host := _host_path(p, mappings)) is not None}
    # Also guard a repository exposed at another mount point underneath a
    # manual source, even when the manual root itself maps somewhere else.
    for repo in repo_hosts:
        for host, dest in mappings:
            if _under(repo, host):
                alias = _absolute(os.path.join(dest, os.path.relpath(repo, host)))
                if _host_path(alias, mappings) == repo:
                    repositories.add(alias)
            elif _under(host, repo):
                repositories.add(dest)
    for raw in paths:
        path = _absolute(raw)
        resolved = os.path.realpath(path)
        host = _host_path(resolved, mappings)
        if any(_overlap(path, p) or _overlap(resolved, p) for p in repositories) or (
            host is not None and any(_overlap(host, p) for p in repo_hosts)
        ):
            raise ValueError("Automatic backup refused: a manual source overlaps a backup repository")


def _compile_global_filters(patterns: list[str]) -> list[tuple[bool, tuple[str, ...]]]:
    """Positive, component-based restic glob subset.

    Explicit restic sources can bypass --exclude. Rather than guessing at
    negations, escapes or character classes, require a review of those jobs.
    """
    if not isinstance(patterns, list):
        raise ValueError("Invalid global exclusion list")
    result = []
    for pattern in patterns:
        if (
            not isinstance(pattern, str)
            or not pattern
            or pattern != pattern.strip()
            or pattern.startswith(("!", "#"))
            or any(c in pattern for c in "\\[]")
            or any(ord(c) < 32 or ord(c) == 127 for c in pattern)
        ):
            raise ValueError("Automatic backup cannot safely interpret an existing job exclusion")
        parts = tuple(pattern.strip("/").split("/"))
        if any(p in ("", ".", "..") or ("**" in p and p != "**") for p in parts):
            raise ValueError("Automatic backup cannot safely interpret an existing job exclusion")
        result.append((pattern.startswith("/"), parts))
    return result


def _glob_excluded(path: str, patterns: list[tuple[bool, tuple[str, ...]]]) -> bool:
    parts = tuple(path.strip("/").split("/"))
    return any(
        _matches_prefix(pattern, parts[i:])
        for anchored, pattern in patterns
        for i in (range(1) if anchored else range(len(parts)))
    )


def _has_marker(path: str, marker: str) -> bool:
    # Restic's explicit targets can also bypass an ancestor's marker. Do not
    # add a source there.
    candidate = Path(path)
    return any(os.path.lexists(root / marker) for root in (candidate, *candidate.parents))


def select_sources(
    inventory: dict,
    manual_paths: list[str],
    watched_rules: list[tuple[str, list[str]]],
    disabled_paths: list[str],
    job_excludes: list[str],
    protected_paths: list[str],
    repository_paths: list[str],
    *,
    decisions: list[dict] | None = None,
    rewrite_path=None,
) -> tuple[list[str], list[str]]:
    """Return only additional sources and warnings, without changing manual sources.

    A missing/ambiguous mapping is never treated as proof of coverage. Do not
    add aliases that could bypass path-scoped filters or an excluded subtree.
    """

    def record(item, disposition, reason):
        if decisions is not None:
            decisions.append({**item, "disposition": disposition, "selection_reason": reason})

    if not inventory["mapping_verified"]:
        for item in inventory["mounts"]:
            record(item, "not_selected", "Arkive mapping not verified")
        validate_manual_storage(manual_paths, repository_paths)
        return [], ["Docker mount discovery incomplete: Arkive's own mount mapping could not be verified"]

    mappings = _own_mappings(inventory)
    manual = [_absolute(p) for p in manual_paths]
    disabled = [_absolute(p) for p in disabled_paths]
    protected = [_absolute(p) for p in protected_paths]
    protected_hosts = [host for p in protected if (host := _host_path(p, mappings)) is not None]

    def canonical(host):
        return _absolute(rewrite_path(host)) if host is not None and rewrite_path is not None else host

    def mapped_host(path):
        return canonical(_host_path(path, mappings))

    protected_hosts = list(dict.fromkeys(protected_hosts + [canonical(h) for h in protected_hosts]))
    validate_manual_storage(manual_paths, repository_paths, mappings)
    rule_paths = [_absolute(p) for p, patterns in watched_rules if patterns]
    alias_paths = list(dict.fromkeys(manual + rule_paths + [os.path.realpath(p) for p in manual + rule_paths]))
    disabled = list(dict.fromkeys(disabled + [os.path.realpath(p) for p in disabled]))

    filters = _compile_global_filters(job_excludes)
    warnings = []
    candidates = []
    excluded_sources = [
        _absolute(item["source"])
        for item in inventory["mounts"]
        if item["status"] == "excluded" and item["reason"] != USER_EXCLUDED_REASON and item["source"].startswith("/")
    ]
    # Stable ordering: select parents before children, independent of Docker
    # API order. Never remove an existing manual path or its filters.
    for item in sorted(inventory["mounts"], key=lambda item: (item["arkive_path"] or "", item["source"])):
        source = item["source"] or "unknown source"
        if item["status"] == "excluded":
            if item["reason"].startswith("Overlaps Arkive") and any(not c["is_arkive"] for c in item["consumers"]):
                warnings.append(f"Docker application mount overlaps Arkive storage: {source}")
            record(item, "excluded", item["reason"])
            continue
        if item["status"] != "accessible" or not item["arkive_path"]:
            warnings.append(f"Docker mount unavailable: {source} ({item['reason']})")
            record(item, "unavailable", item["reason"])
            continue
        path = _absolute(item["arkive_path"])
        original_host = _absolute(source)
        actual_host = _host_path(path, mappings)
        host = canonical(original_host)
        if actual_host not in (original_host, host):
            warnings.append(f"Docker mount mapping changed or is ambiguous: {source}")
            record(item, "not_selected", "Mount mapping changed or ambiguous")
            continue
        if any(_overlap(path, p) for p in protected) or any(_overlap(host, p) for p in protected_hosts):
            warnings.append(f"Docker mount overlaps Arkive storage: {source}")
            record(item, "not_selected", "Overlaps Arkive storage")
            continue
        if any(_under(canonical(p), host) for p in excluded_sources):
            warnings.append(f"Docker mount contains excluded storage: {source}")
            record(item, "not_selected", "Contains excluded storage")
            continue
        # Already covered by a manual path in the same namespace. The manual
        # filters must continue to control that path, not an explicit new root.
        if any(_under(path, p) for p in manual):
            record(item, "under_manual_root", "Under a selected manual root; filters still apply")
            continue
        if not filter_explicit_sources([path], watched_rules) or _glob_excluded(path, filters):
            record(item, "excluded", "Watched directory or job exclusion")
            continue
        if _has_marker(path, ".arkive-exclude") or any(
            other["status"] == "excluded"
            and other["reason"] == "Arkive exclusion marker present"
            and other["source"].startswith("/")
            and _under(host, canonical(_absolute(other["source"])))
            for other in inventory["mounts"]
        ):
            record(item, "excluded", "Arkive exclusion marker")
            continue
        if _has_marker(path, "CACHEDIR.TAG"):
            warnings.append(f"Docker mount is under a cache tag; review before adding it: {source}")
            record(item, "not_selected", "Cache tag present")
            continue
        # Disabled watched directories are not silently re-enabled. If an
        # automatic parent would cover one, defer that mount until reviewed.
        if any(
            _overlap(path, p) or ((other := mapped_host(p)) is not None and _overlap(host, other))
            for p in disabled
        ):
            warnings.append(f"Docker mount overlaps a disabled watched directory: {source}")
            record(item, "not_selected", "Overlaps disabled watched directory")
            continue
        if any(
            not _overlap(path, p) and (other := mapped_host(p)) is not None and _overlap(host, other)
            for p in alias_paths
        ) or any(os.path.realpath(p) != p and _overlap(path, os.path.realpath(p)) for p in manual + rule_paths):
            warnings.append(f"Docker mount aliases a manual source; review its exclusions: {source}")
            record(item, "not_selected", "Manual source alias needs review")
            continue
        if filters and any(
            _overlap(host, h)
            and (
                (_under(host, h) and _absolute(os.path.join(d, os.path.relpath(host, h))) != path)
                or (_under(h, host) and _absolute(os.path.join(path, os.path.relpath(h, host))) != d)
            )
            for h, d in mappings
        ):
            warnings.append(f"Docker mount has aliases; cannot safely apply existing job exclusions: {source}")
            record(item, "not_selected", "Aliases prevent safe job exclusions")
            continue
        if any(_under(path, p) for p, _ in candidates):
            record(item, "under_automatic_root", "Under another selected automatic root; filters still apply")
            continue
        if any(_overlap(host, other) for _, other in candidates):
            warnings.append(f"Docker mount has an overlapping source under another path: {source}")
            record(item, "not_selected", "Overlapping source under another path")
            continue
        candidates.append((path, host))
        record(item, "automatic_root", "Selected as additional Docker root")
    return [path for path, _ in candidates], warnings
