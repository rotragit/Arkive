"""Pure integrity-policy and evidence tests (no external services)."""

import hashlib

import pytest
from pydantic import ValidationError

from app.services.integrity_evidence import choose_files, compare, hash_sample, resolve_snapshot
from app.services.integrity_policy import IntegrityPolicy, decision, next_due

NOW = "2026-12-26T00:00:00+00:00"
ID = "a" * 64


@pytest.mark.parametrize(
    "frequency,backup,expected",
    [
        ("manual", True, "disabled"),
        ("every_backup", True, "due"),
        ("every_backup", False, "not_due"),
        ("daily", False, "due"),
        ("weekly", True, "due"),
        ("monthly", False, "due"),
    ],
)
def test_first_check(frequency, backup, expected):
    assert decision(frequency, None, backup=backup, now=NOW) == expected


@pytest.mark.parametrize(
    "frequency,last,expected",
    [
        ("daily", "2026-12-25T00:00:00+00:00", "due"),
        ("daily", "2026-12-25T00:00:01+00:00", "not_due"),
        ("weekly", "2026-12-19T00:00:00+00:00", "due"),
        ("monthly", "2026-11-27T00:00:00+00:00", "not_due"),
    ],
)
def test_elapsed_intervals(frequency, last, expected):
    assert decision(frequency, last, backup=True, now=NOW) == expected


def test_monthly_is_thirty_days():
    assert next_due("monthly", "2026-11-26T00:00:00+00:00") == NOW


@pytest.mark.parametrize(
    "data",
    [
        {"sample": "hourly"},
        {"max_files": 0},
        {"max_files": 21},
        {"max_file_bytes": 268435457},
        {"max_total_bytes": -1},
        {"max_files": True},
        {"password": "never"},
    ],
)
def test_invalid_policy(data):
    with pytest.raises(ValidationError):
        IntegrityPolicy.model_validate(data)


def test_policy_defaults_and_independence():
    local = IntegrityPolicy(sample="every_backup", structural="daily")
    cloud = IntegrityPolicy(sample="weekly")
    assert local.sample != cloud.sample
    assert local.full == cloud.full == "manual"
    assert IntegrityPolicy.model_validate_json(local.model_dump_json()) == local


def test_exact_snapshot_and_tags():
    snap = {"id": ID, "tags": ["job:j", "run:r"], "paths": ["/data"], "excludes": []}
    evidence = resolve_snapshot([snap], ID[:8], "j", "r")
    assert evidence["snapshot_id"] == ID
    assert evidence["run_tags"] == "match"
    assert resolve_snapshot([snap], "latest", "j", "r") is None
    assert resolve_snapshot([snap], ID, "j", "other") is None
    assert resolve_snapshot([snap, {**snap, "id": ID[:8] + "b" * 56}], ID[:8], "j", "r") is None


def test_legacy_missing_tags_never_claimed_match():
    snap = {"id": ID, "paths": ["/data"]}
    assert resolve_snapshot([snap], ID, "j", "r") is None
    assert resolve_snapshot([snap], ID, "j", "r", historical=True)["run_tags"] == "unknown"
    assert resolve_snapshot([{**snap, "tags": ["run:other"]}], ID, "j", "r", historical=True) is None


def test_missing_metadata_not_positive():
    assert compare([], None) == "unknown"
    assert compare(["a"], ["b"]) == "mismatch"
    assert compare(["b", "a"], ["a", "b"]) == "match"


def test_samples_bounded_and_glob_safe():
    entries = [
        {"path": p, "size": s}
        for p, s in [
            ("/a", 3),
            ("/b", 3),
            ("/c", 3),
            ("/oversize", 12),
            ("/a/../b", 1),
            ("/a*", 1),
            ("/unknown", None),
            ("/bad\tname", 1),
        ]
    ]
    chosen = choose_files(entries, IntegrityPolicy(max_files=3, max_file_bytes=5, max_total_bytes=6))
    assert len(chosen) == 2
    assert sum(size for _, size in chosen) <= 6
    assert {path for path, _ in chosen} <= {"/a", "/b", "/c"}
    assert choose_files([], IntegrityPolicy()) == []


def test_hash_requires_exact_file_and_size(tmp_path):
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "file").write_bytes(b"abc")
    assert hash_sample(tmp_path, "/data/file", 3) == hashlib.sha256(b"abc").hexdigest()
    with pytest.raises(ValueError):
        hash_sample(tmp_path, "/file", 3)
    with pytest.raises(ValueError):
        hash_sample(tmp_path, "/data/file", 4)
    (tmp_path / "link").symlink_to(tmp_path / "data" / "file")
    with pytest.raises(ValueError):
        hash_sample(tmp_path, "/link", 3)
