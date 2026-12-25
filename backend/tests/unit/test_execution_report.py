"""Correlate only unambiguous snapshots; never claim coverage from metadata."""

import pytest

from app.services.execution_report import snapshot_evidence


FULL = "a" * 64


def snapshot(**extra):
    return {"id": FULL, "tags": ["job:j", "run:r"], "paths": ["/data"], "excludes": ["*.log"], **extra}


def test_exact_metadata_and_allowlist():
    result = snapshot_evidence([snapshot(config={"password": "never persist"})], FULL, "j", "r")
    assert result == {"snapshot_id": FULL, "tree": None, "paths": ["/data"], "excludes": ["*.log"]}


@pytest.mark.parametrize("snapshot_id", [FULL[:8], FULL])
def test_unambiguous_short_or_full_id(snapshot_id):
    assert snapshot_evidence([snapshot()], snapshot_id, "j", "r")["snapshot_id"] == FULL


def test_ambiguous_short_id_rejected_even_with_run_tags():
    other = snapshot(id="a" * 8 + "b" * 56, tags=["job:j", "run:other"])
    assert snapshot_evidence([snapshot(), other], FULL[:8], "j", "r") is None


@pytest.mark.parametrize("tags", [[], ["job:j"], ["run:r"], ["job:j", "run:other"]])
def test_wrong_run_never_attributed(tags):
    assert snapshot_evidence([snapshot(tags=tags)], FULL, "j", "r") is None


def test_missing_fields_are_unknown_not_empty():
    evidence = snapshot_evidence([snapshot(excludes=None, paths=None)], FULL, "j", "r")
    assert evidence["excludes"] is None and evidence["paths"] is None


def test_no_evidence_if_listing_failed_or_snapshot_missing():
    assert snapshot_evidence([], FULL, "j", "r") is None
    assert snapshot_evidence([snapshot()], None, "j", "r") is None
    assert snapshot_evidence([snapshot()], "b" * 64, "j", "r") is None
