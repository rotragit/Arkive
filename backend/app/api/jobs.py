"""
Backup Jobs API endpoints.
CRUD operations for backup job configurations, trigger runs, and run history.
"""

import asyncio
import json
import logging
import os
import uuid
from datetime import UTC, datetime

import aiosqlite
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from app.core.dependencies import (
    connect_db,
    get_backup_engine,
    get_config,
    get_db,
    get_event_bus,
    get_orchestrator,
    get_scheduler,
    require_auth,
)
from app.models.jobs import BackupJobCreate, BackupJobUpdate
from app.services.lock_manager import BackupLockManager
from app.services.orchestrator import cleanup_stale_backup_lock
from app.services.target_integrity import TargetIntegrity, get_policy
from app.utils.cron import next_fire_times
from app.utils.cron_validation import validate_cron_expression
from app.utils.redact import redact_credentials

logger = logging.getLogger("arkive.api.jobs")
router = APIRouter(prefix="/jobs", tags=["jobs"], dependencies=[Depends(require_auth)])

# Strong references to background backup tasks (asyncio keeps only weak refs).
_background_tasks: set[asyncio.Task] = set()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _row_to_job(row: aiosqlite.Row) -> dict:
    """Convert a backup_jobs Row to a dict with parsed JSON fields."""
    d = dict(row)
    for field in ("targets", "directories", "exclude_patterns"):
        if field in d and isinstance(d[field], str):
            try:
                d[field] = json.loads(d[field])
            except (json.JSONDecodeError, TypeError):
                d[field] = []
    for field in ("enabled", "include_databases", "include_flash"):
        if field in d and isinstance(d[field], int):
            d[field] = bool(d[field])
    return d


async def _enrich_job(db: aiosqlite.Connection, job: dict) -> dict:
    """Add last_run and next_run to a job dict."""
    cursor = await db.execute(
        """SELECT id, started_at, completed_at, status, duration_seconds, error_message
           FROM job_runs WHERE job_id = ? ORDER BY started_at DESC, rowid DESC LIMIT 1""",
        (job["id"],),
    )
    last_run_row = await cursor.fetchone()
    job["last_run"] = dict(last_run_row) if last_run_row else None
    if job["last_run"] and job["last_run"]["error_message"]:
        job["last_run"]["error_message"] = redact_credentials(job["last_run"]["error_message"])

    next_run = None
    if job.get("schedule") and job.get("enabled"):
        try:
            # From the scheduler's own trigger, in its time zone: croniter
            # would read the expression as UTC.
            fires = next_fire_times(job["schedule"])
            if fires:
                next_run = fires[0].astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        except (ValueError, KeyError) as exc:
            logger.warning("Failed to compute next_run for job %s: %s", job["id"], exc)
    job["next_run"] = next_run
    return job


def _severity_to_level(severity: str) -> str:
    return {
        "debug": "DEBUG",
        "info": "INFO",
        "warning": "WARN",
        "warn": "WARN",
        "error": "ERROR",
        "critical": "ERROR",
        "success": "INFO",
    }.get((severity or "info").lower(), "INFO")


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@router.get("")
async def list_jobs(
    limit: int = Query(default=200, ge=1, le=1000),
    offset: int = Query(default=0, ge=0),
    db: aiosqlite.Connection = Depends(get_db),
    orchestrator=Depends(get_orchestrator),
):
    """List all backup jobs with computed last_run and next_run."""
    cursor = await db.execute("SELECT COUNT(*) FROM backup_jobs")
    total = (await cursor.fetchone())[0]

    cursor = await db.execute(
        "SELECT * FROM backup_jobs ORDER BY created_at DESC LIMIT ? OFFSET ?",
        (limit, offset),
    )
    rows = await cursor.fetchall()

    jobs = [_row_to_job(row) for row in rows]
    progress = getattr(orchestrator, "run_progress", None)
    for job in jobs:
        await _enrich_job(db, job)
        last_run = job.get("last_run")
        if last_run and last_run["status"] == "running" and isinstance(progress, dict):
            last_run["phase"] = progress.get(last_run["id"], {}).get("phase")

    return {
        "items": jobs,
        "jobs": jobs,
        "total": total,
        "limit": limit,
        "offset": offset,
        "has_more": offset + limit < total,
    }


@router.get("/runs")
async def list_all_runs(
    db: aiosqlite.Connection = Depends(get_db),
    limit: int = Query(default=20, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    status: str | None = None,
    days: int | None = None,
    sort_by: str = "started_at",
    sort_dir: str = "desc",
):
    """List all job runs across all jobs with pagination, filtering, and sorting.

    Query params:
        status: Filter by run status (success/partial/failed/running/cancelled)
        days: Filter to runs within the last N days
    """
    allowed_sort = {
        "id",
        "started_at",
        "status",
        "duration_seconds",
        "databases_dumped",
        "total_size_bytes",
        "job_name",
        "target_count",
    }
    if sort_by not in allowed_sort:
        sort_by = "started_at"
    if sort_dir.lower() not in ("asc", "desc"):
        sort_dir = "desc"

    # Build WHERE clause for filters
    conditions: list[str] = []
    params: list = []
    if status:
        conditions.append("r.status = ?")
        params.append(status)
    if days is not None and days > 0:
        # started_at is stored as YYYY-MM-DDTHH:MM:SSZ; compare in that format
        # (datetime('now') uses a space separator, which sorts differently).
        conditions.append("r.started_at >= strftime('%Y-%m-%dT%H:%M:%SZ', 'now', ?)")
        params.append(f"-{int(days)} days")

    where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""  # nosec B608

    cursor = await db.execute(
        f"SELECT COUNT(*) FROM job_runs r {where_clause}",  # nosec B608 - fixed clauses, values bound
        params,
    )
    total = (await cursor.fetchone())[0]

    col_map = {
        "job_name": "b.name",
        "target_count": "target_count",
    }
    sort_col = col_map.get(sort_by, f"r.{sort_by}")

    query = f"""
        SELECT r.*,
               b.name AS job_name,
               b.type AS job_type,
               COALESCE(t.target_count, 0) AS target_count
        FROM job_runs r
        LEFT JOIN backup_jobs b ON r.job_id = b.id
        LEFT JOIN (
            SELECT run_id, COUNT(*) AS target_count
            FROM job_run_targets
            GROUP BY run_id
        ) t ON r.id = t.run_id
        {where_clause}
        ORDER BY {sort_col} {sort_dir.upper()} NULLS LAST
        LIMIT ? OFFSET ?
    """  # nosec B608
    cursor = await db.execute(query, (*params, limit, offset))
    rows = await cursor.fetchall()

    paginated = [dict(row) for row in rows]
    return {
        "items": paginated,
        "runs": paginated,
        "total": total,
        "limit": limit,
        "offset": offset,
        "has_more": offset + limit < total,
    }


@router.get("/runs/{run_id}")
async def get_run(run_id: str, db: aiosqlite.Connection = Depends(get_db), orchestrator=Depends(get_orchestrator)):
    """Get a single job run with related databases, targets, and job info."""
    cursor = await db.execute(
        """SELECT r.*, b.name AS job_name, b.type AS job_type
           FROM job_runs r
           LEFT JOIN backup_jobs b ON r.job_id = b.id
           WHERE r.id = ?""",
        (run_id,),
    )
    row = await cursor.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Run not found")

    run = dict(row)
    cursor = await db.execute("SELECT plan_json FROM backup_execution_reports WHERE run_id = ?", (run_id,))
    report_row = await cursor.fetchone()
    run["execution_report"] = json.loads(report_row[0]) if report_row else None
    report = run["execution_report"]
    if report:
        run["job_name"] = report["job_name"]
        run["job_type"] = report["job_type"]

    cursor = await db.execute(
        """SELECT id, container_name, db_type, db_name, dump_size_bytes,
                  integrity_check, status, host_path, error
           FROM job_run_databases WHERE run_id = ?
           ORDER BY container_name""",
        (run_id,),
    )
    run["databases"] = [dict(r) for r in await cursor.fetchall()]

    cursor = await db.execute(
        """SELECT jrt.id, jrt.target_id, jrt.status, jrt.snapshot_id,
                  jrt.upload_bytes, jrt.duration_seconds, jrt.error, jrt.stats,
                  st.name AS target_name, st.type AS target_provider
           FROM job_run_targets jrt
           LEFT JOIN storage_targets st ON jrt.target_id = st.id
           WHERE jrt.run_id = ?
           ORDER BY jrt.id""",
        (run_id,),
    )
    run["targets"] = [dict(r) for r in await cursor.fetchall()]
    historical_targets = {t["id"]: t for t in report["targets"]} if report else {}
    for target in run["targets"]:
        target["stats"] = json.loads(target["stats"]) if target["stats"] else None
        if target["target_id"] in historical_targets:
            historical = historical_targets[target["target_id"]]
            target["target_name"] = historical.get("name") or target["target_id"]
            target["target_provider"] = historical.get("type")
        cursor = await db.execute(
            "SELECT metadata_json FROM backup_snapshot_evidence WHERE run_target_id = ?", (target["id"],)
        )
        evidence_row = await cursor.fetchone()
        target["snapshot_evidence"] = json.loads(evidence_row[0]) if evidence_row else None
        target["restore_sample"] = None
        full_id = (target["snapshot_evidence"] or {}).get("snapshot_id") or target["snapshot_id"]
        if full_id:
            cursor = await db.execute(
                """SELECT verification_id, checked_at, file_path, sha256 FROM backup_restore_samples
                   WHERE run_target_id = ? AND snapshot_id = ? ORDER BY checked_at DESC LIMIT 1""",
                (target["id"], full_id),
            )
            sample = await cursor.fetchone()
            if sample:
                target["restore_sample"] = dict(sample)
        cursor = await db.execute(
            "SELECT * FROM integrity_attempts WHERE run_target_id=? ORDER BY started_at DESC, id", (target["id"],)
        )
        target["integrity_attempts"] = []
        for attempt in await cursor.fetchall():
            item = dict(attempt)
            item["policy"] = json.loads(item.pop("policy_json"))
            item["evidence"] = json.loads(item.pop("evidence_json"))
            target["integrity_attempts"].append(item)
    lock = getattr(orchestrator, "lock_manager", None)
    run["integrity_busy"] = bool(
        isinstance(lock, BackupLockManager) and (lock.is_backup_running() or lock.is_restore_running())
    )
    run["integrity_busy_reason"] = lock.verification_conflict_message() if run["integrity_busy"] else None
    run["progress"] = orchestrator.run_progress.get(run_id) if orchestrator and run["status"] == "running" else None

    return run


class SnapshotVerificationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target_id: str | None = Field(default=None, min_length=1, max_length=128)
    snapshot_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{8,64}$")


@router.post("/runs/{run_id}/verify", status_code=202)
async def verify_run_snapshots(
    run_id: str,
    request: SnapshotVerificationRequest,
    db: aiosqlite.Connection = Depends(get_db),
    config=Depends(get_config),
    engine=Depends(get_backup_engine),
    event_bus=Depends(get_event_bus),
):
    if engine is None:
        raise HTTPException(503, "Backup engine unavailable")
    if (request.target_id is None) != (request.snapshot_id is None):
        raise HTTPException(422, "Provide both target_id and snapshot_id, or neither")
    run = await (await db.execute("SELECT status FROM job_runs WHERE id=?", (run_id,))).fetchone()
    if not run:
        raise HTTPException(404, "Run not found")
    if run["status"] == "running":
        raise HTTPException(409, "Backup is still running")
    integrity = TargetIntegrity(config, engine)
    rows = await integrity.rows(db, run_id=run_id, target_id=request.target_id)
    if request.target_id:
        rows = [r for r in rows if request.snapshot_id in (r["snapshot_id"], r["evidence_id"])]
        if len(rows) != 1:
            raise HTTPException(404, "Snapshot association missing or ambiguous")
    if not rows:
        raise HTTPException(404, "No recorded snapshots to verify")
    if not integrity.lock.acquire_backup_lock(f"integrity:{run_id}"):
        message = integrity.lock.verification_conflict_message()
        logger.info("Integrity verification request rejected (busy): %s", message)
        raise HTTPException(409, message)

    session_id = uuid.uuid4().hex

    async def work():
        try:
            for row in rows:
                try:
                    async with connect_db(config.db_path) as connection:
                        policy = await get_policy(connection, row["target_id"])
                        target = await integrity.load_target(connection, row["target_id"])
                    if target is None:
                        await integrity.attempt(
                            {"id": row["target_id"]},
                            row,
                            "metadata",
                            "manual",
                            policy,
                            status="snapshot_unavailable",
                            reason="Target deleted or disabled",
                            session_id=session_id,
                        )
                        continue
                    await integrity.run_target(
                        target, row, integrity.plan(row), policy, "manual", session_id=session_id
                    )
                except Exception as exc:
                    logger.warning("Snapshot verification failed (%s)", type(exc).__name__)
        finally:
            integrity.lock.release_backup_lock()
            if event_bus:
                await event_bus.publish("verification:completed", {"run_id": run_id, "origin": "manual"})

    task = asyncio.create_task(work())
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    return {"status": "started", "run_id": run_id, "snapshot_count": len(rows)}


@router.get("/runs/{run_id}/logs")
async def get_run_logs(
    run_id: str,
    db: aiosqlite.Connection = Depends(get_db),
    limit: int = Query(default=500, ge=1, le=2000),
):
    """Return activity-derived log entries for a specific run."""
    cursor = await db.execute("SELECT id FROM job_runs WHERE id = ?", (run_id,))
    if not await cursor.fetchone():
        raise HTTPException(status_code=404, detail="Run not found")

    # There is no dedicated run_logs table yet; filter activity entries whose
    # details carry this run_id in SQL (previously only the newest limit*4 rows
    # were scanned in Python, so older runs showed no logs at all). The CASE
    # guards json_extract against any malformed legacy details.
    cursor = await db.execute(
        """SELECT type, message, details, severity, timestamp FROM activity_log
           WHERE CASE WHEN json_valid(details) THEN json_extract(details, '$.run_id') END = ?
           ORDER BY timestamp DESC, id DESC
           LIMIT ?""",
        (run_id, limit),
    )
    rows = await cursor.fetchall()

    entries: list[dict] = []
    for row in rows:
        type_value = row["type"] if isinstance(row, aiosqlite.Row) else row[0]
        message_value = row["message"] if isinstance(row, aiosqlite.Row) else row[1]
        severity_value = row["severity"] if isinstance(row, aiosqlite.Row) else row[3]
        timestamp_value = row["timestamp"] if isinstance(row, aiosqlite.Row) else row[4]
        entries.append(
            {
                "timestamp": timestamp_value,
                "level": _severity_to_level(severity_value),
                "component": f"job.{type_value}",
                "message": message_value,
            }
        )
        if len(entries) >= limit:
            break

    entries.reverse()
    return {"items": entries, "total": len(entries), "run_id": run_id}


@router.get("/{job_id}")
async def get_job(job_id: str, db: aiosqlite.Connection = Depends(get_db)):
    """Get a single backup job by ID."""
    cursor = await db.execute("SELECT * FROM backup_jobs WHERE id = ?", (job_id,))
    row = await cursor.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Job not found")

    job = _row_to_job(row)
    await _enrich_job(db, job)
    return job


@router.post("", status_code=201)
async def create_job(
    body: BackupJobCreate,
    db: aiosqlite.Connection = Depends(get_db),
    scheduler=Depends(get_scheduler),
    event_bus=Depends(get_event_bus),
):
    """Create a new backup job."""
    valid_types = {"full", "db_dump", "flash"}
    if body.type not in valid_types:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid job type. Must be one of: {', '.join(valid_types)}",
        )

    # Validate directory paths — reject paths starting with '-' to prevent CLI injection
    for path in body.directories:
        if path.startswith("-"):
            raise HTTPException(422, "Invalid path: paths cannot start with '-'")

    # Validate cron expression
    body.schedule = validate_cron_expression(body.schedule)

    job_id = str(uuid.uuid4())[:8]
    now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    await db.execute(
        """INSERT INTO backup_jobs
           (id, name, type, schedule, enabled, targets, directories,
            exclude_patterns, include_databases, include_flash,
            created_at, updated_at)
           VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?)""",
        (
            job_id,
            body.name,
            body.type,
            body.schedule,
            json.dumps(body.targets),
            json.dumps(body.directories),
            json.dumps(body.exclude_patterns),
            1 if body.include_databases else 0,
            1 if body.include_flash else 0,
            now,
            now,
        ),
    )

    # Activity log
    await db.execute(
        """INSERT INTO activity_log (type, action, message, details, severity, timestamp)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (
            "job",
            "created",
            f"Backup job '{body.name}' created",
            json.dumps({"job_id": job_id, "job_name": body.name, "job_type": body.type}),
            "info",
            now,
        ),
    )
    await db.commit()

    # Register with scheduler
    if scheduler is not None:
        try:
            if callable(getattr(scheduler, "add_job", None)):
                await scheduler.add_job(
                    {
                        "id": job_id,
                        "name": body.name,
                        "schedule": body.schedule,
                        "enabled": True,
                        "type": body.type,
                    }
                )
            elif callable(getattr(scheduler, "reschedule_job", None)):
                # Current scheduler implementation supports reschedule/add semantics.
                await scheduler.reschedule_job(job_id, body.schedule)
        except Exception as exc:
            logger.warning("Scheduler registration failed for %s: %s", job_id, exc)

    # Publish event
    if event_bus is not None:
        await event_bus.publish("job.created", {"job_id": job_id, "name": body.name})

    logger.info("Created backup job: %s (%s)", body.name, body.type)

    return {
        "id": job_id,
        "name": body.name,
        "type": body.type,
        "schedule": body.schedule,
        "enabled": True,
        "targets": body.targets,
        "directories": body.directories,
        "exclude_patterns": body.exclude_patterns,
        "include_databases": body.include_databases,
        "include_flash": body.include_flash,
        "created_at": now,
        "updated_at": now,
    }


@router.put("/{job_id}")
async def update_job(
    job_id: str,
    body: BackupJobUpdate,
    db: aiosqlite.Connection = Depends(get_db),
    scheduler=Depends(get_scheduler),
    event_bus=Depends(get_event_bus),
):
    """Update a backup job."""
    cursor = await db.execute("SELECT * FROM backup_jobs WHERE id = ?", (job_id,))
    row = await cursor.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Job not found")

    # Validate directory paths — reject paths starting with '-' to prevent CLI injection
    if body.directories is not None:
        for path in body.directories:
            if path.startswith("-"):
                raise HTTPException(422, "Invalid path: paths cannot start with '-'")

    now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    updates: list[str] = []
    params: list = []

    if body.name is not None:
        updates.append("name = ?")
        params.append(body.name)
    if body.schedule is not None:
        body.schedule = validate_cron_expression(body.schedule)
        updates.append("schedule = ?")
        params.append(body.schedule)
    if body.enabled is not None:
        updates.append("enabled = ?")
        params.append(1 if body.enabled else 0)
    if body.targets is not None:
        updates.append("targets = ?")
        params.append(json.dumps(body.targets))
    if body.directories is not None:
        updates.append("directories = ?")
        params.append(json.dumps(body.directories))
    if body.exclude_patterns is not None:
        updates.append("exclude_patterns = ?")
        params.append(json.dumps(body.exclude_patterns))
    if body.include_databases is not None:
        updates.append("include_databases = ?")
        params.append(1 if body.include_databases else 0)
    if body.include_flash is not None:
        updates.append("include_flash = ?")
        params.append(1 if body.include_flash else 0)

    updates.append("updated_at = ?")
    params.append(now)
    params.append(job_id)

    await db.execute(
        f"UPDATE backup_jobs SET {', '.join(updates)} WHERE id = ?",  # nosec B608 - allowlisted columns
        params,
    )

    # Activity log
    changed = [u.split(" = ")[0] for u in updates if u != "updated_at = ?"]
    await db.execute(
        """INSERT INTO activity_log (type, action, message, details, severity, timestamp)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (
            "job",
            "updated",
            f"Backup job '{row['name']}' updated",
            json.dumps({"job_id": job_id, "changed_fields": changed}),
            "info",
            now,
        ),
    )
    await db.commit()

    # Re-read updated job
    updated = await get_job(job_id, db)

    # Update scheduler
    if scheduler is not None:
        try:
            if callable(getattr(scheduler, "update_job", None)):
                await scheduler.update_job(
                    job_id,
                    schedule=updated.get("schedule", row["schedule"]),
                    name=updated.get("name", row["name"]),
                    enabled=updated.get("enabled", True),
                )
            else:
                if body.schedule is not None and callable(getattr(scheduler, "reschedule_job", None)):
                    await scheduler.reschedule_job(job_id, body.schedule)
                if body.enabled is False and callable(getattr(scheduler, "pause_job", None)):
                    await scheduler.pause_job(job_id)
                elif body.enabled is True and callable(getattr(scheduler, "resume_job", None)):
                    await scheduler.resume_job(job_id)
        except Exception as exc:
            logger.warning("Scheduler update failed for %s: %s", job_id, exc)

    if event_bus is not None:
        await event_bus.publish("job.updated", {"job_id": job_id, "changed_fields": changed})

    return updated


@router.delete("/{job_id}")
async def delete_job(
    job_id: str,
    db: aiosqlite.Connection = Depends(get_db),
    scheduler=Depends(get_scheduler),
    event_bus=Depends(get_event_bus),
):
    """Delete a backup job. Cascades to job_runs via ON DELETE CASCADE."""
    cursor = await db.execute("SELECT * FROM backup_jobs WHERE id = ?", (job_id,))
    row = await cursor.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Job not found")

    job = _row_to_job(row)
    job_name = job.get("name", job_id)

    # Remove from scheduler
    if scheduler is not None:
        try:
            await scheduler.remove_job(job_id)
        except Exception as exc:
            logger.warning("Scheduler removal failed for %s: %s", job_id, exc)

    await db.execute("DELETE FROM backup_jobs WHERE id = ?", (job_id,))

    now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    await db.execute(
        """INSERT INTO activity_log (type, action, message, details, severity, timestamp)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (
            "job",
            "deleted",
            f"Backup job '{job_name}' deleted",
            json.dumps({"job_id": job_id, "job_name": job_name, "job_type": job.get("type", "unknown")}),
            "warning",
            now,
        ),
    )
    await db.commit()

    if event_bus is not None:
        await event_bus.publish("job.deleted", {"job_id": job_id, "name": job_name})

    logger.info("Deleted backup job: %s (%s)", job_id, job_name)
    return {"message": "Backup job deleted."}


@router.post("/{job_id}/run", status_code=202)
async def run_job(
    job_id: str,
    db: aiosqlite.Connection = Depends(get_db),
    config=Depends(get_config),
    orchestrator=Depends(get_orchestrator),
    event_bus=Depends(get_event_bus),
):
    """Trigger a manual backup run for a job. Returns 202 Accepted with run_id."""
    # Concurrency guard via lock file
    lock_file = os.path.join(str(config.config_dir), "backup.lock")
    cleanup_stale_backup_lock(config.config_dir)
    if os.path.exists(lock_file):
        try:
            with open(lock_file) as f:
                lock_info = json.loads(f.read())
            raise HTTPException(
                status_code=409,
                detail=f"Another backup is already running (run_id={lock_info.get('run_id', 'unknown')})",
            )
        except (json.JSONDecodeError, OSError):
            raise HTTPException(status_code=409, detail="Another backup is already running")

    cursor = await db.execute("SELECT * FROM backup_jobs WHERE id = ?", (job_id,))
    row = await cursor.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Job not found")

    job = _row_to_job(row)

    now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    run_id = str(uuid.uuid4())[:8]

    # Create the run row immediately so list/detail endpoints can return it
    # before the background pipeline advances.
    await db.execute(
        """INSERT INTO job_runs (id, job_id, status, trigger, started_at)
           VALUES (?, ?, 'running', 'manual', ?)""",
        (run_id, job_id, now),
    )

    await db.execute(
        """INSERT INTO activity_log (type, action, message, details, severity, timestamp)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (
            "backup",
            "run_started",
            f"Manual run started for job '{job['name']}'",
            json.dumps({"job_id": job_id, "run_id": run_id, "trigger": "manual"}),
            "info",
            now,
        ),
    )
    await db.commit()

    # Launch pipeline in background — orchestrator updates the run record
    if orchestrator is not None:

        async def _run_backup():
            try:
                await orchestrator.run_backup(
                    job_id=job_id,
                    trigger="manual",
                    run_id=run_id,
                )
            except Exception as exc:
                logger.error("Manual run %s for job %s crashed: %s", run_id, job_id, exc, exc_info=True)
                # Don't leave the pre-created row stuck in 'running'.
                try:
                    async with connect_db(config.db_path) as bg_db:
                        await bg_db.execute(
                            """UPDATE job_runs SET status = 'failed', completed_at = ?, error_message = ?
                               WHERE id = ? AND status = 'running'""",
                            (
                                datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                                f"Backup pipeline crashed: {exc}"[:1000],
                                run_id,
                            ),
                        )
                        await bg_db.commit()
                except Exception as db_exc:
                    logger.error("Failed to mark run %s failed: %s", run_id, db_exc)

        task = asyncio.create_task(_run_backup())
        _background_tasks.add(task)
        task.add_done_callback(_background_tasks.discard)

    if event_bus is not None:
        await event_bus.publish("job.run_started", {"job_id": job_id})

    logger.info("Manual run triggered for job %s", job_id)

    return {
        "job_id": job_id,
        "run_id": run_id,
        "status": "running",
        "trigger": "manual",
        "started_at": now,
        "message": f"Manual backup run started for '{job['name']}'",
    }


@router.delete("/{job_id}/run")
async def cancel_job_run(
    job_id: str,
    db: aiosqlite.Connection = Depends(get_db),
    orchestrator=Depends(get_orchestrator),
):
    """Cancel an in-progress backup run for a job."""
    cursor = await db.execute(
        "SELECT id FROM job_runs WHERE job_id = ? AND status = 'running' ORDER BY started_at DESC LIMIT 1",
        (job_id,),
    )
    row = await cursor.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="No running backup found for this job")

    run_id = row["id"]

    cancelled = False
    if orchestrator is not None:
        try:
            cancelled = orchestrator.cancel_run(run_id)
        except Exception as exc:
            logger.warning("Cancel failed for run %s: %s", run_id, exc)

    if cancelled:
        logger.info("Cancellation requested for run %s", run_id)
        return {"message": f"Cancellation requested for run {run_id}", "run_id": run_id}
    else:
        logger.warning("Run %s not found in active runs", run_id)
        return {"message": f"Run {run_id} may have already completed", "run_id": run_id}


@router.get("/{job_id}/runs")
@router.get("/{job_id}/history")
async def get_job_history(
    job_id: str,
    db: aiosqlite.Connection = Depends(get_db),
    limit: int = Query(default=20, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
):
    """Get run history for a specific job."""
    cursor = await db.execute("SELECT COUNT(*) FROM job_runs WHERE job_id = ?", (job_id,))
    total = (await cursor.fetchone())[0]

    cursor = await db.execute(
        "SELECT * FROM job_runs WHERE job_id = ? ORDER BY started_at DESC LIMIT ? OFFSET ?",
        (job_id, limit, offset),
    )
    rows = await cursor.fetchall()

    paginated = [dict(row) for row in rows]
    return {
        "items": paginated,
        "runs": paginated,
        "total": total,
        "limit": limit,
        "offset": offset,
        "has_more": offset + limit < total,
    }
