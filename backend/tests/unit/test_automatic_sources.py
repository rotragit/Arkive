import os
import shutil
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.services import mount_discovery
from app.services.automatic_sources import local_repository_paths, select_sources
from app.utils.directory_excludes import scoped_directory_excludes


def _container(name, mounts, status="running"):
    return SimpleNamespace(id=name, name=name, status=status, attrs={"Mounts": mounts})


def _mount(source, destination, kind="bind", **kwargs):
    return {"Type": kind, "Source": str(source), "Destination": str(destination), **kwargs}


def _inventory(monkeypatch, own, others, protected=()):
    monkeypatch.setattr(mount_discovery, "own_container_id", lambda: "arkive")
    docker = Mock()
    docker.containers.list.return_value = [_container("arkive", own), *others]
    return mount_discovery.scan_mounts(docker, list(protected))


def _select(inventory, manual=(), watched=(), disabled=(), excludes=(), protected=(), repos=()):
    return select_sources(
        inventory, list(manual), list(watched), list(disabled), list(excludes), list(protected), list(repos)
    )


def test_selects_shared_stopped_file_and_named_volume_without_selecting_exposure_root(monkeypatch, tmp_path):
    (tmp_path / "app").mkdir()
    (tmp_path / "file").touch()
    (tmp_path / "vol").mkdir()
    (tmp_path / "vol" / "nested").mkdir()
    inv = _inventory(
        monkeypatch,
        [_mount("/host/apps", tmp_path)],
        [
            _container("one", [_mount("/host/apps/app", "/app"), _mount("/host/apps/file", "/file")], "exited"),
            _container("two", [_mount("/host/apps/app", "/data")]),
            _container("three", [_mount("/host/apps/vol", "/vol", "volume", Name="v")]),
            _container("four", [_mount("/host/apps/vol/nested", "/data")]),
        ],
    )
    paths, warnings = _select(inv)
    assert paths == [str(tmp_path / name) for name in ("app", "file", "vol")]
    assert not warnings


def test_manual_parent_and_watched_filters_are_not_bypassed(monkeypatch, tmp_path):
    app = tmp_path / "app"
    (app / "cache").mkdir(parents=True)
    (tmp_path / "other").mkdir()
    inv = _inventory(
        monkeypatch,
        [_mount("/host/apps", tmp_path)],
        [_container("one", [_mount("/host/apps/app/cache", "/cache"), _mount("/host/apps/other", "/data")])],
    )
    manual = [str(app)]
    paths, warnings = _select(inv, manual=manual, watched=[(str(app), ["cache/"])])
    assert paths == [str(tmp_path / "other")]
    assert manual == [str(app)]
    assert not warnings
    paths, warnings = _select(inv, watched=[(str(app), ["cache/"])])
    assert paths == [str(tmp_path / "other")]
    assert not warnings


@pytest.mark.parametrize("pattern", ["cache", "cache/", "app/**/cache", "**/cache", "ca?he", "ca*"])
def test_job_exclusions_filter_explicit_roots(monkeypatch, tmp_path, pattern):
    path = tmp_path / "app" / "cache"
    path.mkdir(parents=True)
    inv = _inventory(
        monkeypatch, [_mount("/host/apps", tmp_path)], [_container("one", [_mount("/host/apps/app/cache", "/data")])]
    )
    assert _select(inv, excludes=[pattern]) == ([], [])


def test_absolute_job_filter_and_unavailable_mount(monkeypatch, tmp_path):
    (tmp_path / "app").mkdir()
    inv = _inventory(
        monkeypatch,
        [_mount("/host/apps", tmp_path)],
        [_container("one", [_mount("/host/apps/app", "/data"), _mount("/outside", "/missing")])],
    )
    paths, warnings = _select(inv, excludes=[str(tmp_path / "app")])
    assert paths == []
    assert len(warnings) == 1 and "/outside" in warnings[0]


@pytest.mark.parametrize("pattern", ["!cache", "a[bc]", "foo**bar", "../cache", "a\\b"])
def test_unsupported_job_patterns_refuse_automatic_run(monkeypatch, tmp_path, pattern):
    inv = _inventory(monkeypatch, [_mount("/host/apps", tmp_path)], [])
    with pytest.raises(ValueError, match="job exclusion"):
        _select(inv, excludes=[pattern])


def test_missing_mapping_is_incomplete():
    paths, warnings = _select({"mapping_verified": False, "mounts": []})
    assert paths == []
    assert "mapping" in warnings[0]


def test_disabled_watched_subtree_blocks_new_parent(monkeypatch, tmp_path):
    (tmp_path / "app" / "disabled").mkdir(parents=True)
    inv = _inventory(
        monkeypatch, [_mount("/host/apps", tmp_path)], [_container("one", [_mount("/host/apps/app", "/data")])]
    )
    paths, warnings = _select(inv, disabled=[str(tmp_path / "app" / "disabled")])
    assert paths == []
    assert "disabled" in warnings[0]


def test_alias_cannot_bypass_manual_filters(monkeypatch, tmp_path):
    first, second = tmp_path / "a", tmp_path / "b"
    first.mkdir()
    second.mkdir()
    inv = _inventory(
        monkeypatch,
        [_mount("/host/app", first), _mount("/host/app", second)],
        [_container("one", [_mount("/host/app", "/data")])],
    )
    paths, warnings = _select(inv, manual=[str(second)], watched=[(str(second), ["*.log"])])
    assert paths == []
    assert "aliases" in warnings[0]
    paths, warnings = _select(inv, excludes=[str(second / "secret")])
    assert paths == []
    assert "aliases" in warnings[0]


def test_marker_ancestor_not_reintroduced(monkeypatch, tmp_path):
    app = tmp_path / "app"
    (app / "child").mkdir(parents=True)
    (app / ".arkive-exclude").touch()
    inv = _inventory(
        monkeypatch,
        [_mount("/host/apps", tmp_path)],
        [_container("one", [_mount("/host/apps/app/child", "/data")])],
    )
    assert _select(inv) == ([], [])


def test_parent_containing_own_storage_is_not_selected(monkeypatch, tmp_path):
    (tmp_path / "app" / "repository").mkdir(parents=True)
    inv = _inventory(
        monkeypatch,
        [_mount("/host/apps", tmp_path), _mount("/host/apps/app/repository", tmp_path / "repo-alias")],
        [_container("one", [_mount("/host/apps/app", "/data")])],
    )
    paths, warnings = _select(inv)
    assert paths == []
    assert "excluded storage" in warnings[0]


def test_repository_alias_protection(monkeypatch, tmp_path):
    app = tmp_path / "app"
    repo = tmp_path / "repo"
    (app / "repository").mkdir(parents=True)
    repo.mkdir()
    inv = _inventory(
        monkeypatch,
        [
            _mount("/host/apps/app", app),
            _mount("/host/repository", app / "repository"),
            _mount("/host/repository", repo),
        ],
        [],
    )
    with pytest.raises(ValueError, match="manual source overlaps"):
        _select(inv, manual=[str(app)], repos=[str(repo)])


def test_local_rclone_alias_and_pcloud(tmp_path, monkeypatch):
    for key in list(os.environ):
        if key.startswith("RCLONE_CONFIG_") or key == "RCLONE_ALIAS_REMOTE":
            monkeypatch.delenv(key)
    conf = tmp_path / "rclone.conf"
    conf.write_text("[local]\ntype = alias\nremote = /storage\n[cloud]\ntype = pcloud\ntoken = secret%value\n")
    assert local_repository_paths(
        ["/local/repo", "rclone:local:backup/arkive-backups", "rclone:cloud:backup/arkive-backups"], conf
    ) == ["/local/repo", "/storage/backup/arkive-backups"]
    with pytest.raises(ValueError, match="missing"):
        local_repository_paths(["rclone:missing:repo"], conf)
    conf.write_text("[wrapper]\ntype = crypt\nremote = secret:repo\n")
    with pytest.raises(ValueError, match="unsupported"):
        local_repository_paths(["rclone:wrapper:repo"], conf)
    monkeypatch.setenv("RCLONE_ALIAS_REMOTE", "/other")
    with pytest.raises(ValueError, match="overrides"):
        local_repository_paths(["rclone:wrapper:repo"], conf)


def test_cache_tag_is_not_silently_bypassed(monkeypatch, tmp_path):
    app = tmp_path / "app"
    app.mkdir()
    (app / "CACHEDIR.TAG").touch()
    inv = _inventory(
        monkeypatch, [_mount("/host/apps", tmp_path)], [_container("one", [_mount("/host/apps/app", "/data")])]
    )
    paths, warnings = _select(inv)
    assert paths == []
    assert "cache tag" in warnings[0]


def test_application_overlapping_protected_repo_is_reported(monkeypatch, tmp_path):
    app = tmp_path / "app"
    (app / "repo").mkdir(parents=True)
    protected = [str(app / "repo")]
    inv = _inventory(
        monkeypatch,
        [_mount("/host/apps", tmp_path)],
        [_container("one", [_mount("/host/apps/app", "/data")])],
        protected,
    )
    paths, warnings = _select(inv, protected=protected, repos=protected)
    assert paths == []
    assert "overlaps Arkive storage" in warnings[0]


@pytest.mark.skipif(shutil.which("restic") is None, reason="Restic executable not installed")
def test_real_restic_automatic_sources(monkeypatch, tmp_path):
    source = tmp_path / "source"
    files = {
        "manual/config.txt",
        "manual/cache/secret.txt",
        "auto/config.txt",
        "auto/debug.tmp",
        "vol/data.txt",
        "single.conf",
        "explicit.tmp",
    }
    for name in files:
        path = source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(name)
    inv = _inventory(
        monkeypatch,
        [_mount("/host/apps", source)],
        [
            _container(
                "app",
                [
                    _mount("/host/apps/manual/cache", "/cache"),
                    _mount("/host/apps/auto", "/app"),
                    _mount("/host/apps/vol", "/vol", "volume", Name="v"),
                    _mount("/host/apps/single.conf", "/file"),
                    _mount("/host/apps/explicit.tmp", "/tmp-file"),
                ],
            )
        ],
    )
    manual = [str(source / "manual")]
    rules = [(manual[0], ["cache/"])]
    extra, warnings = _select(inv, manual=manual, watched=rules, excludes=["*.tmp"])
    assert not warnings
    assert extra == [str(source / name) for name in ("auto", "single.conf", "vol")]
    repo = tmp_path / "repo"
    restored = tmp_path / "restored"
    env = {**os.environ, "RESTIC_PASSWORD": "temporary-test-repository", "RESTIC_CACHE_DIR": str(tmp_path / "cache")}

    def restic(*args):
        return subprocess.run(
            ["restic", "-r", str(repo), *args], env=env, check=True, capture_output=True, text=True, timeout=60
        )

    restic("init")
    patterns = ["*.tmp", *scoped_directory_excludes(*rules[0])]
    flags = [arg for pattern in patterns for arg in ("--exclude", pattern)]
    restic("backup", *flags, "--exclude-if-present", ".arkive-exclude", "--exclude-caches", "--", *manual, *extra)
    restic("check", "--read-data")
    restic("restore", "latest", "--target", str(restored))
    root = restored / source.relative_to("/")
    expected = {"manual/config.txt", "auto/config.txt", "vol/data.txt", "single.conf"}
    assert {str(p.relative_to(root)) for p in root.rglob("*") if p.is_file()} == expected
    for name in expected:
        assert (root / name).read_bytes() == (source / name).read_bytes()
