import json
import os
import shutil
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.services import mount_discovery
from app.services.automatic_sources import USER_EXCLUDED_REASON, select_sources
from app.services.mount_policies import _remaining_patterns, apply_policies, parse_policies


def policy(source, excluded=True, patterns=(), volume=None):
    return {
        "type": "volume" if volume else "bind",
        "source": source,
        "volume_name": volume,
        "excluded": excluded,
        "exclude_patterns": list(patterns),
    }


def mount(source, destination, kind="bind", name=None):
    return {"Type": kind, "Source": str(source), "Destination": str(destination), "Name": name}


def container(name, mounts, status="running"):
    return SimpleNamespace(id=name, name=name, status=status, attrs={"Mounts": mounts})


def inventory(monkeypatch, own, others):
    monkeypatch.setattr(mount_discovery, "own_container_id", lambda: "arkive")
    docker = Mock()
    docker.containers.list.return_value = [container("arkive", own), *others]
    return mount_discovery.scan_mounts(docker, [])


def select(inv, paths):
    return select_sources(inv, paths, [], [], [], [], [])


@pytest.mark.parametrize("bad", [None, "{}", "null", "[null]", "invalid", '[{"type":"bind"}]'])
def test_invalid_policy_document(bad):
    with pytest.raises(ValueError):
        parse_policies(bad)


@pytest.mark.parametrize(
    "changes",
    [
        {"source": "/"},
        {"source": "relative"},
        {"source": "/a/../b"},
        {"source": "/a\n"},
        {"type": "tmpfs"},
        {"excluded": "false"},
        {"exclude_patterns": ["../escape"]},
        {"volume_name": "unexpected"},
        {"type": "volume", "volume_name": "bad/name"},
        {"type": "volume", "volume_name": None},
        {"exclude_patterns": "*.log"},
    ],
)
def test_invalid_policy_fields(changes):
    with pytest.raises(ValueError):
        parse_policies(json.dumps([{**policy("/apps/a"), **changes}]))


def test_normalization_duplicates_and_empty_rule():
    p = policy("/apps//a/", False, [" *.log ", "*.log"])
    assert parse_policies(json.dumps([p, policy("/b", False)])) == [policy("/apps/a", False, ["*.log"])]
    with pytest.raises(ValueError, match="Duplicate"):
        parse_policies(json.dumps([p, policy("/apps/a")]))
    with pytest.raises(ValueError, match="Duplicate"):
        parse_policies(json.dumps([policy("/old", volume="vol"), policy("/new", volume="vol")]))


@pytest.mark.parametrize(
    ("patterns", "relative", "expected"),
    [
        (["cache/"], ("app", "cache", "child"), (True, [])),
        (["./data/"], ("data",), (True, [])),
        (["./data/"], ("nested",), (False, [])),
        (["nested/*.log"], ("nested",), (False, ["./*.log"])),
        (["*.log"], ("nested",), (False, ["./**/*.log", "./*.log"])),
        (["nested/**/secret"], ("nested", "a"), (False, ["./**/secret", "./secret"])),
        (["nested/**/secret"], ("nested", "secret"), (True, [])),
    ],
)
def test_residual_patterns(patterns, relative, expected):
    assert _remaining_patterns(patterns, relative) == expected


def test_excluded_child_does_not_prevent_automatic_parent(monkeypatch, tmp_path):
    root = tmp_path / "root"
    (root / "app" / "cache").mkdir(parents=True)
    (root / "app" / "keep").mkdir()
    inv = inventory(
        monkeypatch,
        [mount("/host", root)],
        [
            container("app", [mount("/host/app", "/app"), mount("/host/app/cache", "/cache")]),
            container("shared", [mount("/host/app/cache", "/data")], "exited"),
        ],
    )
    adjusted, paths, filters = apply_policies(inv, [policy("/host/app/cache")], [], str(tmp_path / "dumps"))
    assert filters == [str(root / "app/cache")]
    assert select(adjusted, paths) == ([str(root / "app")], [])
    entry = next(m for m in adjusted["mounts"] if m["source"] == "/host/app/cache")
    assert entry["status"] == "excluded" and entry["reason"] == USER_EXCLUDED_REASON
    assert len(entry["consumers"]) == 2
    assert inv != adjusted


def test_parent_manual_and_explicit_alias_cannot_bypass_whole_exclusion(monkeypatch, tmp_path):
    root, alias = tmp_path / "root", tmp_path / "alias"
    (root / "app" / "secret").mkdir(parents=True)
    alias.mkdir()
    inv = inventory(
        monkeypatch,
        [mount("/host", root), mount("/host/app/secret", alias)],
        [container("app", [mount("/host/app/secret", "/data"), mount("/outside", "/outside")])],
    )
    adjusted, paths, filters = apply_policies(
        inv,
        [policy("/host/app/secret"), policy("/outside")],
        [str(root), str(root / "app/secret"), str(alias)],
        str(tmp_path / "dumps"),
    )
    assert paths == [str(root)]
    assert set(filters) == {str(root / "app/secret"), str(alias)}
    assert select(adjusted, paths) == ([], [])


def test_partial_nested_aliases_and_explicit_roots(monkeypatch, tmp_path):
    root, alias, excluded_alias = [tmp_path / name for name in ("root", "alias", "excluded")]
    (root / "app" / "nested" / "cache").mkdir(parents=True)
    alias.mkdir()
    excluded_alias.mkdir()
    inv = inventory(
        monkeypatch,
        [mount("/host", root), mount("/host/app/nested", alias), mount("/host/app/nested/cache", excluded_alias)],
        [
            container(
                "app",
                [
                    mount("/host/app", "/app"),
                    mount("/host/app/nested", "/nested"),
                    mount("/host/app/nested/cache", "/cache"),
                ],
            )
        ],
    )
    adjusted, paths, filters = apply_policies(
        inv,
        [policy("/host/app", False, ["nested/*.log", "cache/"])],
        [str(root), str(alias), str(alias / "debug.log"), str(excluded_alias)],
        str(tmp_path / "dumps"),
    )
    assert paths == [str(root), str(alias)]
    assert str(root / "app/nested/*.log") in filters
    assert str(alias / "*.log") in filters
    assert str(excluded_alias) in filters
    assert select(adjusted, paths) == ([], [])


def test_volume_identity_survives_new_source_and_container_id(monkeypatch, tmp_path):
    root = tmp_path / "root"
    (root / "new").mkdir(parents=True)
    inv = inventory(
        monkeypatch,
        [mount("/host", root)],
        [
            container("recreated", [mount("/host/new", "/data", "volume", "named")]),
            container("other", [mount("/host/new", "/alias")]),
        ],
    )
    adjusted, paths, filters = apply_policies(
        inv, [policy("/old-location", volume="named")], [], str(tmp_path / "dumps")
    )
    assert filters == [str(root / "new")]
    assert select(adjusted, paths) == ([], [])
    assert all(m["status"] == "excluded" for m in adjusted["mounts"])


def test_absent_policy_still_filters_exposed_parent(monkeypatch, tmp_path):
    root = tmp_path / "root"
    (root / "old").mkdir(parents=True)
    inv = inventory(monkeypatch, [mount("/host", root)], [])
    _, paths, filters = apply_policies(
        inv, [policy("/host/old", volume="removed")], [str(root), str(root / "old")], str(tmp_path / "dumps")
    )
    assert paths == [str(root)]
    assert filters == [str(root / "old")]


def test_mapping_outage_and_dump_guard(monkeypatch, tmp_path):
    with pytest.raises(ValueError, match="verified Arkive mappings"):
        apply_policies({"mapping_verified": False, "mounts": []}, [policy("/host")], [], "/config/dumps")
    with pytest.raises(ValueError, match="missing or ambiguous"):
        apply_policies({"mapping_verified": True, "mounts": []}, [policy("/host")], [], "/config/dumps")
    root = tmp_path / "root"
    (root / "dumps").mkdir(parents=True)
    inv = inventory(monkeypatch, [mount("/host", root)], [])
    with pytest.raises(ValueError, match="dump directory"):
        apply_policies(inv, [policy("/host")], [str(root / "dumps")], str(root / "dumps"))


def test_literal_glob_in_host_path(monkeypatch, tmp_path):
    root = tmp_path / "root"
    (root / "a[1]").mkdir(parents=True)
    inv = inventory(monkeypatch, [mount("/host", root)], [])
    _, paths, filters = apply_policies(
        inv, [policy("/host/a[1]")], [str(root), str(root / "a[1]")], str(tmp_path / "dumps")
    )
    assert paths == [str(root)]
    assert filters == [str(root) + r"/a\[1\]"]


@pytest.mark.skipif(shutil.which("restic") is None, reason="Restic executable not installed")
def test_real_restic_mount_policy_backup_and_restore(monkeypatch, tmp_path):
    root, alias = tmp_path / "root", tmp_path / "alias"
    files = [
        root / "app/keep.txt",
        root / "app/secret/file.txt",
        root / "app/nested/debug.log",
        root / "app/nested/keep.txt",
        alias / "debug.log",
        alias / "keep.txt",
    ]
    for path in files:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(str(path))
    inv = inventory(
        monkeypatch,
        [mount("/host", root), mount("/host/app/nested", alias)],
        [
            container(
                "app",
                [
                    mount("/host/app", "/app"),
                    mount("/host/app/secret", "/secret"),
                    mount("/host/app/nested", "/nested"),
                    mount("/outside", "/external"),
                ],
            )
        ],
    )
    adjusted, paths, filters = apply_policies(
        inv,
        [policy("/host/app/secret"), policy("/outside"), policy("/host/app", False, ["nested/*.log"])],
        [str(root), str(alias), str(alias / "debug.log"), str(root / "app/secret")],
        str(tmp_path / "dumps"),
    )
    extra, warnings = select(adjusted, paths)
    assert not warnings and not extra
    repo, restored = tmp_path / "repo", tmp_path / "restore"
    env = {**os.environ, "RESTIC_PASSWORD": "temporary-test-repository", "RESTIC_CACHE_DIR": str(tmp_path / "cache")}

    def restic(*args):
        return subprocess.run(
            ["restic", "-r", str(repo), *args], env=env, check=True, capture_output=True, text=True, timeout=60
        )

    restic("init")
    flags = [arg for pattern in filters for arg in ("--exclude", pattern)]
    restic("backup", *flags, "--", *paths, *extra)
    restic("check", "--read-data")
    restic("restore", "latest", "--target", str(restored))
    expected = {str(p.relative_to("/")) for p in (files[0], files[3], files[5])}
    actual = {str(p.relative_to(restored)) for p in restored.rglob("*") if p.is_file()}
    assert actual == expected
    for p in (files[0], files[3], files[5]):
        assert (restored / p.relative_to("/")).read_bytes() == p.read_bytes()


def test_unraid_alias_policy_projects_into_manual_parent(monkeypatch, tmp_path):
    share = tmp_path / "share"
    app = share / "appdata" / "sonarr"
    app.mkdir(parents=True)
    monkeypatch.setattr(mount_discovery, "own_container_id", lambda: "arkive")
    docker = Mock()
    docker.containers.list.return_value = [
        container("arkive", [mount("/mnt/user", share)]),
        container("sonarr", [mount("/mnt/cache/appdata/sonarr", "/config")]),
    ]

    def rewrite(path):
        return path.replace("/mnt/cache/", "/mnt/user/", 1) if path.startswith("/mnt/cache/") else path

    inv = mount_discovery.scan_mounts(docker, [], rewrite)
    selected, warnings = select_sources(inv, [], [], [], [], [], [], rewrite_path=rewrite)
    assert selected == [str(app)] and not warnings
    adjusted, paths, filters = apply_policies(
        inv, [policy("/mnt/cache/appdata/sonarr")], [str(share), str(app)], "/config/dumps", rewrite_path=rewrite
    )
    assert paths == [str(share)]
    assert str(app) in filters
    assert (
        next(item for item in adjusted["mounts"] if item["source"] == "/mnt/cache/appdata/sonarr")["reason"]
        == USER_EXCLUDED_REASON
    )
