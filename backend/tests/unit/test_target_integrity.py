"""Integration of policy, persistence, real locking and mocked Restic."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.core.database import init_db, run_migrations
from app.core.dependencies import connect_db
from app.services.integrity_policy import IntegrityPolicy, next_due
from app.services.target_integrity import TargetIntegrity, get_policy, last_success

SNAP = "a" * 64
PLAN = {"paths": ["/data"], "excludes": []}


@pytest.fixture
async def context(tmp_path):
    config = SimpleNamespace(db_path=tmp_path / "db.sqlite", config_dir=tmp_path, restore_dir=tmp_path / "restore")
    await init_db(config.db_path)
    await run_migrations(config.db_path)
    async with connect_db(config.db_path) as db:
        await db.execute("INSERT INTO backup_jobs(id,name,schedule) VALUES('j','job','0 0 * * *')")
        await db.execute("INSERT INTO job_runs(id,job_id,status) VALUES('r','j','success')")
        for target in ("local", "cloud"):
            await db.execute("INSERT INTO storage_targets(id,name,type) VALUES(?,?,'local')", (target, target))
            await db.execute(
                "INSERT INTO job_run_targets(run_id,target_id,status,snapshot_id) VALUES('r',?,'success',?)",
                (target, SNAP[:8]),
            )
        await db.execute(
            "INSERT INTO backup_execution_reports(run_id,plan_json) VALUES('r',?)", (json.dumps({"selection": PLAN}),)
        )
        await db.commit()
    engine = AsyncMock()
    engine.list_snapshots.return_value = [{"id": SNAP, "tags": ["job:j", "run:r"], **PLAN}]
    engine.sample_files.return_value = [{"path": "/data/file", "size": 3}]
    engine.check.return_value = {"status": "success"}

    async def restore(target, snapshot_id, paths, restore_to):
        from pathlib import Path

        path = Path(restore_to) / "data" / "file"
        path.parent.mkdir()
        path.write_bytes(b"abc")
        return {"status": "success"}

    engine.restore.side_effect = restore
    return config, engine, TargetIntegrity(config, engine)


async def test_two_targets_and_full_supersedes_structure(context):
    config, engine, service = context
    async with connect_db(config.db_path) as db:
        rows = await service.rows(db, run_id="r")
    policy = IntegrityPolicy(sample="every_backup", structural="daily", full="weekly")
    assert service.lock.acquire_backup_lock("test")
    try:
        local = next(r for r in rows if r["target_id"] == "local")
        cloud = next(r for r in rows if r["target_id"] == "cloud")
        states = await service.run_target({"id": "local"}, local, PLAN, policy, "automatic")
        assert states == {"metadata": "passed", "sample": "passed", "full": "passed", "structural": "satisfied_by_full"}
        states = await service.run_target({"id": "cloud"}, cloud, PLAN, IntegrityPolicy(), "automatic")
        assert states["sample"] == "disabled"
        engine.check.assert_awaited_once_with({"id": "local"}, read_data=True)
        assert engine.restore.await_args.args[1] == SNAP
    finally:
        service.lock.release_backup_lock()
    async with connect_db(config.db_path) as db:
        assert await last_success(db, "local", "structural") == await last_success(db, "local", "full")
        assert await last_success(db, "cloud", "full") is None
        skipped = await (
            await db.execute("SELECT evidence_json FROM integrity_attempts WHERE status='satisfied_by_full'")
        ).fetchone()
        full = await (
            await db.execute("SELECT id,evidence_json FROM integrity_attempts WHERE kind='full' AND status='passed'")
        ).fetchone()
        evidence = json.loads(skipped[0])
        assert evidence["decision"]["previous_success"]["id"] == full["id"]
        assert evidence["decision"]["previous_success"]["kind"] == "full"
        assert evidence["session_id"] == json.loads(full["evidence_json"])["session_id"]
    assert not list(config.restore_dir.iterdir())


async def test_manual_preserves_backup_and_attempts(context):
    config, engine, service = context
    async with connect_db(config.db_path) as db:
        row = (await service.rows(db, run_id="r", target_id="local"))[0]
    assert service.lock.acquire_backup_lock("manual")
    try:
        await service.run_target({"id": "local"}, row, PLAN, IntegrityPolicy(), "manual")
        engine.sample_files.return_value = []
        states = await service.run_target({"id": "local"}, row, PLAN, IntegrityPolicy(), "manual")
        assert states["sample"] == "incomplete"
    finally:
        service.lock.release_backup_lock()
    async with connect_db(config.db_path) as db:
        assert (await (await db.execute("SELECT status FROM job_runs WHERE id='r'")).fetchone())[0] == "success"
        assert (await (await db.execute("SELECT COUNT(*) FROM integrity_attempts")).fetchone())[0] == 4
        assert await last_success(db, "local", "sample") is not None
    engine.check.assert_not_awaited()


async def test_policy_persistence_and_periodic_retry(context):
    config, engine, service = context
    async with connect_db(config.db_path) as db:
        await db.execute(
            "INSERT INTO target_integrity_policies VALUES(?,?)",
            ("local", IntegrityPolicy(structural="daily").model_dump_json()),
        )
        await db.commit()
        assert (await get_policy(db, "local")).structural == "daily"
        assert (await get_policy(db, "cloud")).structural == "manual"
    engine.check.return_value = {"status": "failed"}
    assert (await service.periodic()).status == "failed"
    engine.check.return_value = {"status": "success"}
    assert (await service.periodic()).status == "completed"
    assert (await service.periodic()).status == "nothing_due"
    assert engine.check.await_count == 2
    assert not service.lock.is_backup_running()


async def test_periodic_skips_active_backup(context):
    _, engine, service = context
    assert service.lock.acquire_backup_lock("backup")
    try:
        assert (await service.periodic()).status == "deferred_busy"
        assert service.lock.is_backup_running()
        engine.check.assert_not_awaited()
    finally:
        service.lock.release_backup_lock()


async def test_manual_eligibility_and_frozen_skip_evidence(context):
    config, engine, service = context
    async with connect_db(config.db_path) as db:
        await db.execute("UPDATE job_runs SET started_at='2020-01-01T00:00:00Z' WHERE id='r'")
        await db.commit()
        first = (await service.rows(db, run_id="r", target_id="local"))[0]
    policy = IntegrityPolicy(sample="weekly")
    assert service.lock.acquire_backup_lock("test")
    try:
        states = await service.run_target({"id": "local"}, first, PLAN, policy, "manual")
        assert states["sample"] == "passed"
        async with connect_db(config.db_path) as db:
            original = await last_success(db, "local", "sample")
            assert original is not None
            await db.execute("INSERT INTO job_runs(id,job_id,status) VALUES('new','j','success')")
            await db.execute(
                "INSERT INTO job_run_targets(run_id,target_id,status,snapshot_id) VALUES('new','local','success',?)",
                ("b" * 64,),
            )
            await db.commit()
            new = (await service.rows(db, run_id="new", target_id="local"))[0]
            assert await last_success(db, "local", "sample") == original
        states = await service.run_target(
            {"id": "local"},
            new,
            PLAN,
            policy,
            "automatic",
            snapshots=[{"id": "b" * 64, "tags": ["job:j", "run:new"], **PLAN}],
        )
        assert states["metadata"] == "passed"
        assert states["sample"] == "not_due"
        engine.restore.assert_awaited_once()
        async with connect_db(config.db_path) as db:
            skipped = await (
                await db.execute(
                    "SELECT * FROM integrity_attempts WHERE run_target_id=? AND kind='sample'", (new["id"],)
                )
            ).fetchone()
            assert skipped["snapshot_id"] is None
            frozen = json.loads(skipped["evidence_json"])["decision"]
            assert frozen["previous_success"]["snapshot_id"] == SNAP
            assert frozen["previous_success"]["completed_at"] == original
            assert frozen["previous_success"]["origin"] == "manual"
            assert frozen["previous_success"]["run_id"] == "r"
            assert frozen["frequency"] == "weekly"
            assert frozen["next_due"] == next_due("weekly", original)
        # A fresh manual verification of the now-historical snapshot must not
        # supersede the success that was eligible when it was performed.
        assert (await service.run_target({"id": "local"}, first, PLAN, policy, "manual"))["sample"] == "passed"
        async with connect_db(config.db_path) as db:
            assert await last_success(db, "local", "sample") == original
            latest = await (
                await db.execute(
                    "SELECT evidence_json FROM integrity_attempts WHERE kind='sample' AND origin='manual' "
                    "ORDER BY started_at DESC LIMIT 1"
                )
            ).fetchone()
            assert json.loads(latest[0])["schedule_eligible"] is False
            saved = await (
                await db.execute("SELECT evidence_json FROM integrity_attempts WHERE id=?", (skipped["id"],))
            ).fetchone()
            assert json.loads(saved[0])["decision"] == frozen
    finally:
        service.lock.release_backup_lock()


async def test_legacy_manual_eligibility_is_not_guessed(context):
    config, _, service = context
    async with connect_db(config.db_path) as db:
        row = (await service.rows(db, run_id="r", target_id="local"))[0]
        await db.execute(
            "INSERT INTO integrity_attempts(id,run_target_id,target_id,snapshot_id,kind,origin,policy_json,"
            "started_at,completed_at,status,evidence_json) VALUES('legacy',?, 'local',?, 'sample','manual',"
            "'{}','2026-01-01T00:00:00+00:00','2026-01-01T00:00:01+00:00','passed','{}')",
            (row["id"], SNAP),
        )
        await db.commit()
        assert await last_success(db, "local", "sample") is None
        saved = await (await db.execute("SELECT evidence_json FROM integrity_attempts WHERE id='legacy'")).fetchone()
        assert saved[0] == "{}"


async def test_lock_diagnostic_identifies_repository_check(context):
    _, _, service = context
    assert service.lock.acquire_backup_lock("integrity-repository:33fb3c9d")
    try:
        message = service.lock.verification_conflict_message()
        assert "Manual repository verification (target 33fb3c9d) since " in message
        assert (await service.periodic()).status == "deferred_busy"
    finally:
        service.lock.release_backup_lock()


async def test_restic_diagnostics_persist_failure_and_success_warning(context, monkeypatch):
    from app.services.backup_engine import BackupEngine
    from app.utils.subprocess_runner import CommandResult

    config, _, service = context
    engine = BackupEngine(config)
    monkeypatch.setattr(engine, "_get_password", AsyncMock(return_value="secret"))
    service.engine = engine
    target = {"id": "local", "type": "local", "config": {"path": "/unused"}}
    policy = IntegrityPolicy(structural="daily")
    secret = "https://user:private-password@example.invalid/?token=private-token"
    outcomes = [
        CommandResult(0, "", "", 1, "restic check"),
        CommandResult(11, "", f"repository is already locked: {secret}", 1, "restic check"),
        CommandResult(0, "", f"error while unlocking: {secret}", 1, "restic check"),
    ]
    run = AsyncMock(side_effect=outcomes)
    monkeypatch.setattr("app.services.backup_engine.run_command", run)
    assert service.lock.acquire_backup_lock("diagnostics-test")
    try:

        async def verify():
            return await service.attempt(
                target, None, "structural", "periodic", policy, lambda: service.repository(target, "structural")
            )

        assert await verify() == "passed"
        async with connect_db(config.db_path) as db:
            first_success = await last_success(db, "local", "structural")
        assert await verify() == "failed"
        async with connect_db(config.db_path) as db:
            assert await last_success(db, "local", "structural") == first_success
        assert await verify() == "passed"
    finally:
        service.lock.release_backup_lock()
    async with connect_db(config.db_path) as db:
        rows = await (
            await db.execute("SELECT status,reason,evidence_json FROM integrity_attempts ORDER BY started_at,id")
        ).fetchall()
        assert await last_success(db, "local", "structural") != first_success
    assert [row["status"] for row in rows] == ["passed", "failed", "passed"]
    assert "restic_diagnostics" not in json.loads(rows[0]["evidence_json"])
    for row, category, code in zip(rows[1:], ["repository_locked", "lock_cleanup_warning"], [11, 0], strict=True):
        diagnostics = json.loads(row["evidence_json"])["restic_diagnostics"]
        assert diagnostics[0]["category"] == category
        assert diagnostics[0]["exit_code"] == code
        assert diagnostics[0]["stage"] == "check"
        assert f"rc={code}" in row["reason"]
        assert "private-password" not in row["evidence_json"] + row["reason"]
        assert "private-token" not in row["evidence_json"] + row["reason"]
    assert run.await_count == 3


async def test_snapshot_listing_failure_diagnostics_survive_legacy_api(context, monkeypatch):
    from app.services.backup_engine import BackupEngine
    from app.utils.subprocess_runner import CommandResult

    config, _, service = context
    engine = BackupEngine(config)
    monkeypatch.setattr(engine, "_get_password", AsyncMock(return_value="secret"))
    service.engine = engine
    target = {"id": "local", "type": "local", "config": {"path": "/unused"}}
    async with connect_db(config.db_path) as db:
        row = (await service.rows(db, run_id="r", target_id="local"))[0]
    run = AsyncMock(return_value=CommandResult(11, "", "repository is already locked", 1, "restic ls"))
    monkeypatch.setattr("app.services.backup_engine.run_command", run)
    assert service.lock.acquire_backup_lock("diagnostics-test")
    try:
        states = await service.run_target(target, row, PLAN, IntegrityPolicy(), "manual")
    finally:
        service.lock.release_backup_lock()
    assert states == {"metadata": "failed", "sample": "snapshot_unavailable"}
    async with connect_db(config.db_path) as db:
        metadata = await (
            await db.execute("SELECT reason,evidence_json FROM integrity_attempts WHERE kind='metadata'")
        ).fetchone()
    assert "rc=11" in metadata["reason"]
    assert json.loads(metadata["evidence_json"])["restic_diagnostics"][0]["stage"] == "snapshots"


async def test_prefetched_snapshot_failure_preserves_diagnostics(context):
    from app.services.restic_diagnostics import diagnose
    from app.utils.subprocess_runner import CommandResult

    config, engine, service = context
    async with connect_db(config.db_path) as db:
        row = (await service.rows(db, run_id="r", target_id="local"))[0]
    diagnostics = diagnose("snapshots", CommandResult(11, "", "locked", 1, "restic snapshots"))
    assert service.lock.acquire_backup_lock("diagnostics-test")
    try:
        states = await service.run_target(
            {"id": "local"}, row, PLAN, IntegrityPolicy(), "automatic", snapshots=[], snapshot_diagnostics=diagnostics
        )
    finally:
        service.lock.release_backup_lock()
    assert states["metadata"] == "snapshot_unavailable"
    engine.list_snapshots.assert_not_awaited()
    async with connect_db(config.db_path) as db:
        metadata = await (
            await db.execute("SELECT reason,evidence_json FROM integrity_attempts WHERE kind='metadata'")
        ).fetchone()
    assert "rc=11" in metadata["reason"]
    assert json.loads(metadata["evidence_json"])["restic_diagnostics"][0]["category"] == "repository_locked"


async def test_sample_restore_warning_keeps_hash_and_passed_status(context, monkeypatch):
    from pathlib import Path

    from app.services.backup_engine import BackupEngine
    from app.utils.subprocess_runner import CommandResult

    config, _, service = context
    engine = BackupEngine(config)
    service.engine = engine
    monkeypatch.setattr(engine, "_get_password", AsyncMock(return_value="secret"))
    async with connect_db(config.db_path) as db:
        row = (await service.rows(db, run_id="r", target_id="local"))[0]
    row["full_id"] = SNAP

    async def run(cmd, **kwargs):
        if cmd[1] == "ls":
            return CommandResult(0, json.dumps({"type": "file", "path": "/data/file", "size": 3}), "", 1, "ls")
        assert cmd[1] == "restore"
        root = Path(next(arg.split("=", 1)[1] for arg in cmd if arg.startswith("--target=")))
        file = root / "data/file"
        file.parent.mkdir()
        file.write_bytes(b"abc")
        return CommandResult(0, "", "error while unlocking: private-backend", 1, "restore")

    monkeypatch.setattr("app.services.backup_engine.run_command", run)
    target = {"id": "local", "type": "local", "config": {"path": "/unused"}}
    policy = IntegrityPolicy()
    assert service.lock.acquire_backup_lock("diagnostics-test")
    try:
        assert (
            await service.attempt(target, row, "sample", "manual", policy, lambda: service.sample(target, row, policy))
            == "passed"
        )
    finally:
        service.lock.release_backup_lock()
    async with connect_db(config.db_path) as db:
        attempt = await (await db.execute("SELECT reason,evidence_json FROM integrity_attempts")).fetchone()
    evidence = json.loads(attempt["evidence_json"])
    assert evidence["samples"][0]["sha256"] == "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
    assert evidence["restic_diagnostics"][0]["category"] == "lock_cleanup_warning"
    assert "rc=0" in attempt["reason"]
    assert "private-backend" not in attempt["evidence_json"]
    assert not list(config.restore_dir.iterdir())
