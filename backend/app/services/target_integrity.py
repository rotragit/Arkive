"""Snapshot-scoped evidence and independent repository checks.

Callers hold the Arkive backup lock for the entire operation. No credentials
or subprocess output are persisted here. Repository checks never certify a
particular snapshot; sample hashes describe recovered bytes only.
"""

import asyncio
import json
import logging
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from app.core.dependencies import connect_db
from app.core.security import decrypt_config
from app.services.integrity_evidence import choose_files, compare, hash_sample, resolve_snapshot
from app.services.integrity_policy import KINDS, IntegrityPolicy, decision, next_due, now_utc
from app.services.lock_manager import BackupLockManager
from app.services.restic_diagnostics import MAX_DIAGNOSTICS, capture_diagnostics, diagnostic_evidence

logger = logging.getLogger("arkive.target_integrity")
BAD = {"failed", "incomplete", "snapshot_unavailable"}


async def get_policy(db, target_id: str) -> IntegrityPolicy:
    row = await (
        await db.execute("SELECT policy_json FROM target_integrity_policies WHERE target_id = ?", (target_id,))
    ).fetchone()
    return IntegrityPolicy.model_validate_json(row[0]) if row else IntegrityPolicy()


async def last_success_record(db, target_id: str, kind: str) -> dict | None:
    # Manual sample eligibility is frozen at execution time. Legacy manual
    # attempts have no such evidence: conservatively do not use them to
    # postpone a periodic sample, rather than infer eligibility from mutable history.
    row = await (
        await db.execute(
            """SELECT a.id, a.kind, a.origin, a.snapshot_id, a.completed_at,
                      a.duration_seconds, jrt.run_id
               FROM integrity_attempts a
               LEFT JOIN job_run_targets jrt ON jrt.id = a.run_target_id
               WHERE a.target_id = ? AND a.status = 'passed'
                 AND a.completed_at IS NOT NULL
                 AND (a.kind = ? OR (? = 'structural' AND a.kind = 'full'))
                 AND (a.kind != 'sample' OR a.origin != 'manual' OR
                     COALESCE(json_extract(a.evidence_json, '$.schedule_eligible'), 0) = 1)
               ORDER BY a.completed_at DESC, a.id DESC LIMIT 1""",
            (target_id, kind, kind),
        )
    ).fetchone()
    return dict(row) if row else None


async def last_success(db, target_id: str, kind: str) -> str | None:
    record = await last_success_record(db, target_id, kind)
    return record["completed_at"] if record else None


@dataclass
class PeriodicResult:
    status: str
    failures: list[str] = field(default_factory=list)
    targets_checked: int = 0


async def policy_state(db, target_id: str) -> dict:
    policy = await get_policy(db, target_id)
    checks = {}
    for kind in KINDS:
        last = await last_success(db, target_id, kind)
        frequency = getattr(policy, kind)
        checks[kind] = {
            "last_success": last,
            "next_due": next_due(frequency, last),
            "state": decision(frequency, last, backup=False, now=now_utc()),
        }
        attempt = await (
            await db.execute(
                "SELECT status, reason, completed_at, kind, origin, "
                "json_extract(evidence_json, '$.schedule_eligible') AS schedule_eligible "
                "FROM integrity_attempts WHERE target_id=? "
                "AND (kind=? OR (?='structural' AND kind='full' AND status='passed')) "
                "AND status NOT IN ('disabled','not_due','satisfied_by_full') ORDER BY started_at DESC, id DESC LIMIT 1",
                (target_id, kind, kind),
            )
        ).fetchone()
        checks[kind]["last_attempt"] = dict(attempt) if attempt else None
    return {"policy": policy.model_dump(), "checks": checks}


class TargetIntegrity:
    def __init__(self, config, engine):
        self.config = config
        self.engine = engine
        self.lock = BackupLockManager(config.config_dir)

    async def attempt(
        self,
        target,
        row,
        kind,
        origin,
        policy,
        operation=None,
        *,
        status="running",
        reason=None,
        context=None,
        session_id=None,
        initial_diagnostics=(),
    ):
        attempt_id = uuid.uuid4().hex
        started = now_utc()
        clock = time.monotonic()
        evidence = dict(context or {})
        evidence["session_id"] = session_id or uuid.uuid4().hex
        has_snapshot = (
            row and kind in ("metadata", "sample") and status not in ("disabled", "not_due", "satisfied_by_full")
        )
        snapshot_id = row.get("full_id") if has_snapshot else None
        async with connect_db(self.config.db_path) as db:
            await db.execute(
                """INSERT INTO integrity_attempts
                   (id,run_target_id,target_id,snapshot_id,kind,origin,policy_json,started_at,status,evidence_json)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (
                    attempt_id,
                    row["id"] if row else None,
                    target["id"],
                    snapshot_id,
                    kind,
                    origin,
                    policy.model_dump_json(),
                    started,
                    status,
                    json.dumps(evidence),
                ),
            )
            await db.commit()
        run_id = row.get("run_id") if row else None
        logger.info(
            "Integrity %s started: target=%s origin=%s attempt=%s run=%s session=%s",
            kind,
            target["id"],
            origin,
            attempt_id,
            run_id or "-",
            evidence["session_id"],
        )
        diagnostics = []
        try:
            with capture_diagnostics() as diagnostics:
                if operation:
                    status, reason, result_evidence = await operation()
                    evidence.update(result_evidence)
        except asyncio.CancelledError:
            status, reason = "incomplete", "Verification cancelled"
            raise
        except Exception as exc:
            logger.warning("Integrity %s failed for target %s (%s)", kind, target["id"], type(exc).__name__)
            status, reason = "failed", f"{kind} operation failed ({type(exc).__name__})"
        finally:
            diagnostics = [*initial_diagnostics, *diagnostics][:MAX_DIAGNOSTICS]
            if diagnostics:
                evidence["restic_diagnostics"] = diagnostic_evidence(diagnostics)
                errors = [d for d in diagnostics if d.severity == "error"]
                warnings = [d for d in diagnostics if d.severity == "warning"]
                if status in ("failed", "snapshot_unavailable") and errors:
                    reason = errors[-1].summary()
                elif status == "passed" and warnings:
                    # Successful data verification remains successful. The
                    # cleanup warning is not evidence of corrupted data.
                    reason = warnings[-1].summary()
                for issue in diagnostics:
                    logger.warning(
                        "Integrity diagnostic: target=%s origin=%s attempt=%s run=%s session=%s stage=%s category=%s rc=%s",
                        target["id"],
                        origin,
                        attempt_id,
                        run_id or "-",
                        evidence["session_id"],
                        issue.stage,
                        issue.category,
                        issue.exit_code,
                    )
            async with connect_db(self.config.db_path) as db:
                await db.execute(
                    """UPDATE integrity_attempts SET snapshot_id=?, completed_at=?, duration_seconds=?,
                       status=?, reason=?, evidence_json=? WHERE id=?""",
                    (
                        row.get("full_id") if has_snapshot else None,
                        now_utc(),
                        round(time.monotonic() - clock, 3),
                        status,
                        reason,
                        json.dumps(evidence),
                        attempt_id,
                    ),
                )
                await db.commit()
            logger.info(
                "Integrity %s completed: target=%s origin=%s attempt=%s status=%s duration=%.3fs reason=%s run=%s session=%s",
                kind,
                target["id"],
                origin,
                attempt_id,
                status,
                time.monotonic() - clock,
                reason or "-",
                run_id or "-",
                evidence["session_id"],
            )
        return status

    async def metadata(self, target, row, plan, *, historical=False, snapshots=None):
        row.pop("full_id", None)
        if snapshots is None:
            snapshots = await self.engine.list_snapshots(target)
        recorded_id = row.get("snapshot_id")
        evidence_id = row.get("evidence_id")
        if evidence_id and recorded_id and evidence_id.startswith(recorded_id):
            recorded_id = evidence_id
        observed = resolve_snapshot(snapshots, recorded_id, row["job_id"], row["run_id"], historical=historical)
        if not observed:
            return "snapshot_unavailable", "Snapshot missing, ambiguous or run tags do not match", {}
        row["full_id"] = observed["snapshot_id"]
        evidence = {
            "observed": observed,
            "paths": compare(plan.get("paths"), observed.get("paths")),
            "excludes": compare(plan.get("excludes"), observed.get("excludes")),
        }
        if "mismatch" in (evidence["paths"], evidence["excludes"]):
            return "failed", "Snapshot metadata differs from plan", evidence
        if "unknown" in (evidence["paths"], evidence["excludes"]) or observed.get("legacy_identity"):
            return "incomplete", "Some snapshot metadata or run tags unavailable", evidence
        return "passed", None, evidence

    async def sample(self, target, row, policy):
        if not row.get("full_id"):
            return "snapshot_unavailable", "Exact snapshot not resolved", {}
        files = choose_files(await self.engine.sample_files(target, row["full_id"]), policy)
        if not files:
            return "incomplete", "No eligible files within sampling limits", {"samples": []}
        root = Path(self.config.restore_dir)
        root.mkdir(parents=True, exist_ok=True)
        samples = []
        for path, size in files:
            with tempfile.TemporaryDirectory(prefix="arkive-verify-", dir=root) as temp:
                result = await self.engine.restore(target, row["full_id"], paths=[path], restore_to=temp)
                if result.get("status") != "success":
                    return "failed", "Sample restore failed", {"samples": samples}
                try:
                    worker = asyncio.create_task(asyncio.to_thread(hash_sample, Path(temp), path, size))
                    try:
                        digest = await asyncio.shield(worker)
                    except asyncio.CancelledError:
                        await asyncio.gather(worker, return_exceptions=True)
                        raise
                except (OSError, ValueError):
                    return "failed", "Restored sample missing or size mismatch", {"samples": samples}
                samples.append({"path": path, "size_bytes": size, "sha256": digest})
        return "passed", None, {"samples": samples}

    async def repository(self, target, kind):
        result = await self.engine.check(target, read_data=True) if kind == "full" else await self.engine.check(target)
        return (
            ("passed", None, {})
            if result.get("status") == "success"
            else ("failed", "Restic repository check failed or timed out", {})
        )

    async def run_target(
        self, target, row, plan, policy, origin, *, snapshots=None, session_id=None, snapshot_diagnostics=()
    ):
        """Run while lock held; return per-kind states. Manual is snapshot only."""
        states = {}
        session_id = session_id or uuid.uuid4().hex
        if row:
            states["metadata"] = await self.attempt(
                target,
                row,
                "metadata",
                origin,
                policy,
                lambda: self.metadata(target, row, plan, historical=origin != "automatic", snapshots=snapshots),
                session_id=session_id,
                initial_diagnostics=snapshot_diagnostics,
            )
        if origin == "manual":
            async with connect_db(self.config.db_path) as db:
                latest = await self.rows(db, target_id=target["id"], limit=1)
            eligible = bool(latest and row and latest[0]["id"] == row["id"])
            states["sample"] = await self.attempt(
                target,
                row,
                "sample",
                origin,
                policy,
                lambda: self.sample(target, row, policy),
                context={"schedule_eligible": eligible},
                session_id=session_id,
            )
            return states
        evaluated = now_utc()
        async with connect_db(self.config.db_path) as db:
            previous = {kind: await last_success_record(db, target["id"], kind) for kind in KINDS}
        due = {
            kind: decision(
                getattr(policy, kind),
                previous[kind]["completed_at"] if previous[kind] else None,
                backup=origin == "automatic",
                now=evaluated,
            )
            for kind in KINDS
        }
        for kind in ("sample", "full", "structural"):
            status = due[kind]
            prior = previous[kind]
            if kind == "structural" and status == "due" and states.get("full") == "passed":
                status = "satisfied_by_full"
                evaluated = now_utc()
                async with connect_db(self.config.db_path) as db:
                    prior = await last_success_record(db, target["id"], kind)
            if status != "due":
                if origin == "automatic":
                    reason = {
                        "disabled": "Manual only",
                        "not_due": "Previous successful verification is still within the configured interval",
                        "satisfied_by_full": "Satisfied by full check in this session",
                    }[status]
                    states[kind] = await self.attempt(
                        target,
                        row,
                        kind,
                        origin,
                        policy,
                        status=status,
                        reason=reason,
                        context={
                            "decision": {
                                "evaluated_at": evaluated,
                                "frequency": getattr(policy, kind),
                                "previous_success": prior,
                                "next_due": next_due(getattr(policy, kind), prior["completed_at"] if prior else None),
                            }
                        },
                        session_id=session_id,
                    )
                continue
            if kind == "sample" and not row:
                states[kind] = await self.attempt(
                    target,
                    None,
                    kind,
                    origin,
                    policy,
                    status="incomplete",
                    reason="No recorded snapshot available",
                    session_id=session_id,
                )
                continue
            operation = (
                (lambda: self.sample(target, row, policy))
                if kind == "sample"
                else (lambda: self.repository(target, kind))
            )
            states[kind] = await self.attempt(
                target,
                row if kind == "sample" or origin == "automatic" else None,
                kind,
                origin,
                policy,
                operation,
                session_id=session_id,
            )
        return states

    async def rows(self, db, run_id=None, target_id=None, limit=None):
        sql = """SELECT jrt.*, jr.job_id, br.plan_json, e.snapshot_id AS evidence_id
                 FROM job_run_targets jrt JOIN job_runs jr ON jr.id = jrt.run_id
                 LEFT JOIN backup_execution_reports br ON br.run_id = jr.id
                 LEFT JOIN backup_snapshot_evidence e ON e.run_target_id = jrt.id
                 WHERE jrt.status IN ('success','partial') AND COALESCE(jrt.snapshot_id,'') != ''"""
        params = []
        if run_id is not None:
            sql += " AND jrt.run_id = ?"
            params.append(run_id)
        if target_id is not None:
            sql += " AND jrt.target_id = ?"
            params.append(target_id)
        sql += " ORDER BY jr.started_at DESC, jrt.id DESC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        return [dict(r) for r in await (await db.execute(sql, params)).fetchall()]  # nosec B608

    async def load_target(self, db, target_id):
        row = await (await db.execute("SELECT * FROM storage_targets WHERE id = ?", (target_id,))).fetchone()
        if not row or not row["enabled"]:
            return None
        target = dict(row)
        target["config"] = decrypt_config(target["config"], str(self.config.config_dir))
        return target

    @staticmethod
    def plan(row):
        return json.loads(row["plan_json"] or "{}").get("selection", {}) if row else {}

    async def periodic(self):
        if not self.lock.acquire_backup_lock("target-integrity-periodic"):
            logger.info("Periodic integrity verification deferred: %s", self.lock.verification_conflict_message())
            return PeriodicResult("deferred_busy")
        failures = []
        targets_checked = 0
        try:
            async with connect_db(self.config.db_path) as db:
                ids = [
                    r[0] for r in await (await db.execute("SELECT id FROM storage_targets WHERE enabled=1")).fetchall()
                ]
            for target_id in ids:
                try:
                    async with connect_db(self.config.db_path) as db:
                        policy = await get_policy(db, target_id)
                        due = await policy_state(db, target_id)
                        if not any(c["state"] == "due" for c in due["checks"].values()):
                            continue
                        target = await self.load_target(db, target_id)
                        rows = await self.rows(db, target_id=target_id, limit=1)
                    if target:
                        targets_checked += 1
                        row = rows[0] if rows and due["checks"]["sample"]["state"] == "due" else None
                        states = await self.run_target(target, row, self.plan(row), policy, "periodic")
                        failures.extend(
                            f"{target.get('name', target_id)}: {k} {v}" for k, v in states.items() if v in BAD
                        )
                except Exception as exc:
                    logger.warning("Periodic verification failed for %s (%s)", target_id, type(exc).__name__)
                    failures.append(f"{target_id}: verification error")
        finally:
            self.lock.release_backup_lock()
        status = "failed" if failures else "completed" if targets_checked else "nothing_due"
        logger.info(
            "Periodic integrity verification: status=%s targets=%d failures=%d", status, targets_checked, len(failures)
        )
        return PeriodicResult(status, failures, targets_checked)
