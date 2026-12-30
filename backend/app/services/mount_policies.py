"""Persistent opt-out rules for Docker file sources, including manual aliases.

Policies identify Docker host sources, not container IDs or container paths.
They apply only to full/custom backups with automatic Docker selection enabled.
"""

import json
import os
from copy import deepcopy
from fnmatch import fnmatchcase

from app.services.automatic_sources import USER_EXCLUDED_REASON, _absolute, _host_path, _overlap, _own_mappings, _under
from app.utils.directory_excludes import (
    _matches_prefix,
    _relative_parts,
    filter_explicit_sources,
    normalize_directory_patterns,
    scoped_directory_excludes,
)

SETTING = "docker_mount_exclusions"


def policy_identity(policy: dict) -> tuple[str, str]:
    return policy["type"], policy["source"] if policy["type"] == "bind" else policy["volume_name"]


def parse_policies(raw: str) -> list[dict]:
    """Strictly validate the stored/exported JSON on every read and write."""
    if not isinstance(raw, str) or len(raw) > 1024 * 1024:
        raise ValueError("Invalid Docker mount exclusion configuration")
    try:
        policies = json.loads(raw)
    except (ValueError, RecursionError):
        raise ValueError("Docker mount exclusions must be a JSON list") from None
    if not isinstance(policies, list) or len(policies) > 4096:
        raise ValueError("Docker mount exclusions must be a JSON list of at most 4096 entries")
    result = []
    identities = set()
    for policy in policies:
        if not isinstance(policy, dict) or set(policy) != {
            "type",
            "source",
            "volume_name",
            "excluded",
            "exclude_patterns",
        }:
            raise ValueError("Invalid Docker mount exclusion entry")
        kind = policy["type"]
        source = _absolute(policy["source"])
        name = policy["volume_name"]
        excluded = policy["excluded"]
        if source == "/" or kind not in ("bind", "volume") or not isinstance(excluded, bool):
            raise ValueError("Invalid Docker mount exclusion identity or state")
        if kind == "bind" and name is not None:
            raise ValueError("Bind mount policies cannot have a volume name")
        if kind == "volume" and (
            not isinstance(name, str)
            or not name
            or len(name) > 255
            or any(not (c.isascii() and (c.isalnum() or c in "_.-")) for c in name)
            or name in (".", "..")
        ):
            raise ValueError("Invalid Docker volume name")
        patterns = normalize_directory_patterns(policy["exclude_patterns"])
        entry = {
            "type": kind,
            "source": source,
            "volume_name": name,
            "excluded": excluded,
            "exclude_patterns": patterns,
        }
        key = policy_identity(entry)
        if key in identities:
            raise ValueError("Duplicate Docker mount exclusion identity")
        identities.add(key)
        if excluded or patterns:
            result.append(entry)
    return result


def _remaining_patterns(patterns: list[str], relative: tuple[str, ...]) -> tuple[bool, list[str]]:
    """Project a root's patterns onto a separately mounted descendant.

    Keep all possible glob states (including zero or more ** components).
    If any ancestor matches, the entire descendant must be excluded.
    """
    residual = set()
    for raw in patterns:
        parts = _relative_parts(raw)

        def closure(states):
            result = set(states)
            for i in range(len(parts)):
                if i in result and parts[i] == "**":
                    result.add(i + 1)
            return result

        states = closure({0})
        for component in relative:
            if len(parts) in states:
                return True, []
            following = set()
            for i in states:
                if i == len(parts):
                    continue
                if parts[i] == "**":
                    following.add(i)
                elif fnmatchcase(component, parts[i]):
                    following.add(i + 1)
            states = closure(following)
        if len(parts) in states:
            return True, []
        residual.update("./" + "/".join(parts[i:]) for i in states)
    return False, sorted(residual)


def _literal(path: str) -> str:
    return "".join("\\" + c if c in "\\[]*?" else c for c in path)


def apply_policies(
    inventory: dict, policies: list[dict], paths: list[str], dump_dir: str, *, rewrite_path=None
) -> tuple[dict, list[str], list[str]]:
    """Return a policy-aware inventory, filtered manual roots and restic filters.

    Project every exclusion into all known Arkive mount aliases, even for
    sources absent from the current application inventory. Filter explicit
    roots as well: restic can bypass traversal exclusions for explicit sources.
    Never mutate the discovery result or the saved policy list.
    """
    if not policies:
        return inventory, paths.copy(), []
    if not inventory["mapping_verified"]:
        raise ValueError("Cannot enforce Docker mount exclusions without verified Arkive mappings")
    mappings = _own_mappings(inventory)
    if not mappings or len({dest for _, dest in mappings}) != len(mappings):
        raise ValueError("Cannot enforce Docker mount exclusions: missing or ambiguous Arkive mappings")
    roots = []
    for policy in policies:
        root = policy["source"]
        if policy["type"] == "volume":
            sources = {
                _absolute(item["source"])
                for item in inventory["mounts"]
                if item["type"] == "volume" and item["volume_name"] == policy["volume_name"]
            }
            if len(sources) > 1:
                raise ValueError("Cannot enforce Docker mount exclusion: ambiguous volume source")
            if sources:
                root = sources.pop()
        if root == "/":
            raise ValueError("Cannot exclude the Docker host root")
        roots.append((root, policy["excluded"], policy["exclude_patterns"]))
        if policy["type"] == "bind" and rewrite_path is not None:
            rewritten = _absolute(rewrite_path(root))
            if rewritten == "/":
                raise ValueError("Cannot exclude the Docker host root")
            if rewritten != root:
                roots.append((rewritten, policy["excluded"], policy["exclude_patterns"]))

    whole = set()
    partial = []
    for root, excluded, patterns in roots:
        for host, dest in mappings:
            if _under(root, host):
                alias = _absolute(os.path.join(dest, os.path.relpath(root, host)))
                # A nested mapping may hide the projected root. Its own
                # mapping is considered independently below.
                if _host_path(alias, mappings) != root:
                    continue
                all_files, remaining = excluded, patterns
            elif _under(host, root):
                alias = dest
                if _host_path(alias, mappings) != host:
                    raise ValueError("Cannot enforce Docker mount exclusion: ambiguous nested mapping")
                if excluded:
                    all_files, remaining = True, []
                else:
                    relative = tuple(os.path.relpath(host, root).split("/"))
                    all_files, remaining = _remaining_patterns(patterns, relative)
            else:
                continue
            if not all_files and not remaining:
                continue
            if os.path.realpath(alias) != alias:
                raise ValueError("Cannot enforce Docker mount exclusion through a symbolic link")
            if _overlap(alias, _absolute(dump_dir)):
                raise ValueError("Docker mount exclusions overlap Arkive's own dump directory")
            if all_files:
                whole.add(alias)
            else:
                partial.append((alias, remaining))

    def path_excluded(path):
        return any(_under(path, root) for root in whole) or not filter_explicit_sources([path], partial)

    def host_excluded(host):
        for root, excluded, patterns in roots:
            if not _under(host, root):
                continue
            if excluded:
                return True
            if host != root:
                relative = tuple(os.path.relpath(host, root).split("/"))
                if any(_matches_prefix(_relative_parts(p), relative) for p in patterns):
                    return True
        return False

    manual = []
    for raw in paths:
        path = _absolute(raw)
        if os.path.realpath(path) != path:
            raise ValueError("Cannot enforce Docker mount exclusions on a symbolic-link backup source")
        host = _host_path(path, mappings)
        if not path_excluded(path) and not (host is not None and host_excluded(host)):
            manual.append(raw)
    if dump_dir in paths and dump_dir not in manual:
        raise ValueError("Docker mount exclusions cover Arkive's own dump directory")

    adjusted = deepcopy(inventory)
    for item in adjusted["mounts"]:
        if item["status"] == "excluded" or item["type"] not in ("bind", "volume"):
            continue
        source = item["source"]
        if source.startswith("/") and host_excluded(_absolute(source)):
            item["status"] = "excluded"
            item["reason"] = USER_EXCLUDED_REASON
        elif item["arkive_path"] and path_excluded(_absolute(item["arkive_path"])):
            # A different host source hidden behind an excluded container
            # path is not a deliberate user exclusion of that host source.
            item["status"] = "unavailable"
            item["reason"] = "Arkive path overlaps a user mount exclusion"

    filters = [_literal(p) for p in sorted(whole)]
    for alias, patterns in partial:
        filters.extend(scoped_directory_excludes(alias, patterns))
    return adjusted, manual, list(dict.fromkeys(filters))
