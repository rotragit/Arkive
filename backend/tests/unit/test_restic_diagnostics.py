"""Restic diagnostics use bounded, allowlisted evidence and never raw output."""

import asyncio
import json
import sys

import pytest

from app.services.restic_diagnostics import (
    MAX_DIAGNOSTICS,
    capture_diagnostics,
    diagnose,
    diagnostic_evidence,
    record_diagnostics,
)
from app.utils.subprocess_runner import CommandResult, run_command


def result(rc, stderr="", stdout="", termination=None):
    return CommandResult(rc, stdout, stderr, 1.0, "restic --secret=private", termination=termination)


@pytest.mark.parametrize(
    "stage,rc,stderr,stdout,termination,expected",
    [
        (
            "check",
            11,
            '{"message":"unable to create lock in backend: repository is already locked by PID 636"}',
            "",
            None,
            "repository_locked",
        ),
        ("check", 11, "", "", None, "repository_locked"),
        ("check", 1, "timed out waiting for the lock", "", None, "lock_timeout"),
        ("check", -1, "Command timed out after 3600s", "", "timeout", "execution_timeout"),
        ("check", -1, "Command timed out after 3600s", "", None, "execution_timeout"),
        ("check", -1, "missing executable", "", "execution_error", "execution_error"),
        ("restore", -9, "", "", None, "interrupted"),
        ("restore", -2, "Command cancelled", "", "cancelled", "interrupted"),
        ("check", 130, "", "", None, "interrupted"),
        ("snapshots", 10, "permission denied", "", None, "repository_missing"),
        ("restore", 12, "", "", None, "authentication_error"),
        ("ls", 1, "connection refused", "", None, "network_error"),
        ("check", 1, "permission denied", "", None, "authentication_error"),
        ("check_full", 1, "", '{"message":"repository is damaged"}', None, "integrity_error"),
        ("check", 1, "timeout", "", None, "unknown_error"),
        ("check", 97, "", "", None, "unknown_error"),
        ("backup", 3, "permission denied", "", None, "incomplete"),
        ("forget", 3, "permission denied", "", None, "incomplete"),
        ("ls", 1, "other error", "/data/repository is damaged", None, "unknown_error"),
    ],
)
def test_failure_categories(stage, rc, stderr, stdout, termination, expected):
    issues = diagnose(stage, result(rc, stderr, stdout, termination))
    assert [(d.category, d.severity, d.exit_code) for d in issues] == [(expected, "error", rc)]


def test_cleanup_warning_on_success_is_not_corruption():
    assert diagnose("restore", result(0, stdout="/data/error while unlocking")) == []
    issues = diagnose("restore", result(0, "error while unlocking: permission denied"))
    assert [(d.category, d.severity, d.exit_code) for d in issues] == [("lock_cleanup_warning", "warning", 0)]
    issues = diagnose("check", result(11, "error while unlocking: private"))
    assert [d.category for d in issues] == ["repository_locked", "lock_cleanup_warning"]


def test_capture_is_bounded_and_contains_no_raw_output(caplog):
    secret = "https://user:super-private@example.invalid/?token=another-secret"
    with capture_diagnostics() as captured:
        for _ in range(MAX_DIAGNOSTICS + 4):
            record_diagnostics("check", "test-target", result(11, secret))
    assert len(captured) == MAX_DIAGNOSTICS
    evidence = json.dumps(diagnostic_evidence(captured))
    assert "repository_locked" in evidence
    for value in ("super-private", "another-secret", "example.invalid", "--secret"):
        assert value not in evidence
        assert value not in caplog.text
    record_diagnostics("check", "test-target", result(12))
    assert len(captured) == MAX_DIAGNOSTICS


@pytest.mark.asyncio
async def test_capture_isolated_between_tasks_and_nested_scopes():
    async def worker(rc):
        with capture_diagnostics() as captured:
            await asyncio.sleep(0)
            record_diagnostics("check", "target", result(rc))
            with capture_diagnostics() as nested:
                record_diagnostics("restore", "target", result(0, "error while unlocking"))
            await asyncio.sleep(0)
        return captured, nested

    first, second = await asyncio.gather(worker(11), worker(12))
    assert [d.category for d in first[0]] == ["repository_locked"]
    assert [d.category for d in second[0]] == ["authentication_error"]
    assert [d.category for d in first[1]] == ["lock_cleanup_warning"]


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_runner_reports_termination_without_changing_return_codes(cancel):
    command = [sys.executable, "-c", "import time; time.sleep(20)"]
    outcome = await run_command(command, timeout=1, cancel_check=(lambda: True) if cancel else None)
    assert outcome.returncode == (-2 if cancel else -1)
    assert outcome.termination == ("cancelled" if cancel else "timeout")
    assert diagnose("check", outcome)[0].category == ("interrupted" if cancel else "execution_timeout")


@pytest.mark.asyncio
async def test_missing_executable_is_not_a_timeout(tmp_path):
    outcome = await run_command([str(tmp_path / "not-present")])
    assert outcome.termination == "execution_error"
    assert diagnose("check", outcome)[0].category == "execution_error"
