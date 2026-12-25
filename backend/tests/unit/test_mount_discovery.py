from types import SimpleNamespace
from unittest.mock import Mock

from app.services import mount_discovery as md


def mount(source, destination, kind="bind", **kwargs):
    return {"Type": kind, "Source": source, "Destination": destination, **kwargs}


def container(name, mounts, status="running", **attrs):
    return SimpleNamespace(id=name, name=name, status=status, attrs={"Mounts": mounts, **attrs})


def scan(monkeypatch, containers, protected=(), own="arkive"):
    monkeypatch.setattr(md, "own_container_id", lambda: own)
    docker = Mock()
    docker.containers.list.return_value = containers
    result = md.scan_mounts(docker, list(protected))
    docker.containers.list.assert_called_once_with(all=True, ignore_removed=False)
    return result


def test_shared_stopped_file_and_volume(monkeypatch, tmp_path):
    (tmp_path / "app").mkdir()
    (tmp_path / "file").touch()
    (tmp_path / "volume").mkdir()
    result = scan(
        monkeypatch,
        [
            container("arkive", [mount("/host/data", str(tmp_path))]),
            container("one", [mount("/host/data/app", "/app"), mount("/host/data/file", "/file")]),
            container(
                "two",
                [mount("/host/data/app", "/shared", RW=False), mount("/host/data/volume", "/db", "volume", Name="db")],
                "exited",
            ),
        ],
    )
    entries = {item["source"]: item for item in result["mounts"]}
    assert result["container_count"] == 3
    app = entries["/host/data/app"]
    assert app["arkive_path"] == str(tmp_path / "app")
    assert app["status"] == "accessible"
    assert len(app["consumers"]) == 2
    assert app["consumers"][1]["status"] == "exited"
    assert app["consumers"][1]["read_only"] is True
    assert entries["/host/data/file"]["path_kind"] == "file"
    assert entries["/host/data/volume"]["volume_name"] == "db"


def test_no_mapping_does_not_trust_same_named_file(monkeypatch, tmp_path):
    result = scan(monkeypatch, [container("app", [mount(str(tmp_path), "/data")])])
    assert not result["mapping_verified"]
    assert result["mounts"][0]["status"] == "unavailable"


def test_system_tmpfs_protected_and_missing(monkeypatch, tmp_path):
    (tmp_path / "config").mkdir()
    result = scan(
        monkeypatch,
        [
            container("arkive", [mount("/host/data", str(tmp_path))]),
            container(
                "app",
                [
                    mount("/var/run/docker.sock", "/socket"),
                    mount("/", "/host"),
                    mount("/host/data/config", "/config"),
                    mount("/host/data/missing", "/missing"),
                ],
                HostConfig={"Tmpfs": {"/tmp": "rw"}},
            ),
        ],
        [str(tmp_path / "config")],
    )
    entries = {item["source"]: item for item in result["mounts"]}
    for path in ("/var/run/docker.sock", "/", "/host/data/config", "/host/data", ""):
        assert entries[path]["status"] == "excluded"
    assert entries["/host/data/missing"]["status"] == "unavailable"
    assert entries[""]["type"] == "tmpfs"


def test_shadowed_mount_not_misidentified():
    mappings = [("/host", "/data"), ("/other", "/data/app")]
    assert md._translate("/host/app", mappings, []) is None
    assert md._translate("/host", mappings, []) is None
    assert md._translate("/other", mappings, []) == "/data/app"
    assert md._translate("/host/tmp", mappings, ["/data/tmp"]) is None


def test_symlink_and_marker(monkeypatch, tmp_path):
    (tmp_path / "repo").mkdir()
    (tmp_path / "repo" / ".arkive-exclude").touch()
    (tmp_path / "alias").symlink_to(tmp_path / "repo")
    result = scan(
        monkeypatch,
        [
            container("arkive", [mount("/host", str(tmp_path))]),
            container("app", [mount("/host/repo", "/repo"), mount("/host/alias", "/alias")]),
        ],
    )
    entries = {item["source"]: item for item in result["mounts"]}
    assert entries["/host/repo"]["status"] == "excluded"
    assert entries["/host/alias"]["status"] == "unavailable"


def test_arkive_only_storage_excluded(monkeypatch, tmp_path):
    (tmp_path / "repo").mkdir()
    result = scan(monkeypatch, [container("arkive", [mount("/host/repo", str(tmp_path / "repo"))])])
    assert result["mounts"][0]["status"] == "excluded"
    assert result["mounts"][0]["consumers"][0]["is_arkive"] is True


def test_unavailable_arkive_only_volume_is_excluded(monkeypatch, tmp_path):
    result = scan(
        monkeypatch,
        [
            container(
                "arkive",
                [
                    mount(
                        "/var/lib/docker/volumes/own/_data",
                        str(tmp_path / "missing"),
                        "volume",
                        Name="own",
                    )
                ],
            )
        ],
    )
    assert result["mounts"][0]["status"] == "excluded"
    assert result["mounts"][0]["consumers"][0]["is_arkive"] is True
