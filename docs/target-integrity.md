# Per-target integrity verification

A successful write is not a successful restore. Arkive records four distinct types of integrity evidence:

- **Snapshot metadata**: after each successful/partial write, resolve the exact snapshot ID, check Arkive job/run tags, and compare the reported paths and excludes with the frozen plan. Missing fields are unknown. This does not read file contents.
- **Sample restore**: select up to the configured count of regular files from that exact snapshot, within the per-file and aggregate byte limits. Each is restored to a private temporary directory under Arkive's restore directory, size-checked and SHA-256 hashed. Hashes describe the recovered bytes; they are not comparisons with live data. Files with ambiguous glob names are excluded from sampling. No eligible files is incomplete, not passed.
- **Repository structure**: `restic check`, without reading every data pack.
- **Full repository data read**: `restic check --read-data`. This may be expensive, and is not an application disaster-recovery exercise.

## Configure a target

Open Settings → Backup Targets → Integrity verification policy. Each of the last three checks has its own frequency: Every backup, Daily (24 hours), Weekly (7 days), Monthly (30 days), Manual only. Time calculations use UTC elapsed time, not calendar boundaries. The browser displays local time.

New and existing targets default to Manual only for these three optional checks; mandatory snapshot metadata remains automatic. This intentionally avoids unrequested cloud reads on upgrade. Configure each target explicitly, regardless of provider. For example, a local target can use sample every backup, structure daily, full weekly; a pCloud target can use sample weekly, structure weekly, full monthly. Maximum samples defaults to 3, and both the single-file and aggregate limits default to 256 MiB. Maximum count is 20. The legacy global weekly automatic verification jobs are replaced by one 15-minute policy poll. The dashboard's original explicit trust-score verification remains available; policy checks do not recalculate that legacy score.

For time-based policies, the first check is due immediately, and only a successful attempt advances the deadline. Failed/incomplete attempts remain due. The scheduler retries at the next poll if the repository is idle. A busy poll is deferred, not completed; an idle poll with nothing due is also distinct. The SSE `verification:status` event carries `deferred_busy` or `nothing_due`; actual periodic results use `verification:completed` or `verification:failed` with explicit status. The backend logs registration, per-check start/completion and periodic outcomes without storing raw Restic output. Every backup applies to newly written snapshots during that backup, not to the scheduler poll. Successful full reads also satisfy structural checks. Periodic sampling selects the most recent recorded Arkive snapshot for that target, not Restic `latest`. A manual sample of the most recent recorded snapshot advances the time-based schedule only if it passes. Its eligibility is recorded when the check runs; subsequent backups do not invalidate that scheduling success. A manual sample of an older snapshot never advances the deadline. Pre-Fix 2 manual evidence lacks recorded eligibility and is conservatively excluded from the deadline calculation; it remains visible and unchanged in history. Consequently a first additional periodic sample may be necessary after upgrade.

## Run details

The job stays active in Verifying before the terminal report and notifications. Verification failures/incomplete results cause Partial if data were written, and do not delete the snapshot. The individual target write status remains separate. Optional checks not due or disabled do not downgrade a successful write. The report stores the policy frozen at planning time, and append-only attempts record the actual policy, time, status and evidence. New automatic skipped checks store the evaluation timestamp, prior eligible success (type, origin, timestamp, duration, snapshot/run and attempt ID where applicable) and next deadline. `Not due` and `Satisfied by full check` are distinct; neither is evidence of a new restore. A skipped sample does not claim that the current snapshot was sampled. The stored decision does not change with later checks or policy changes. Old skipped checks lacking decision evidence explicitly display that it is unavailable. New checks carry a session ID; old checks are counted separately without guessing session boundaries. No new schema migration is necessary. Size inputs default to MiB with an optional exact-byte mode. Existing reports lacking metadata/policies remain unknown.

Verify integrity checks the recorded snapshots for the run. Verify snapshot selects a single target and snapshot. Neither reads all repository data or rewrites the original backup result. Deleted/disabled targets or absent snapshots are recorded as unavailable. Historical untagged snapshots require an unambiguous recorded ID; tag or plan evidence may still be incomplete. Settings offers separate explicit structural and full repository checks; full reads require an additional confirmation.

## Operational notes

Backup, manual and periodic verification share Arkive's backup/restore lock; integrated verification reuses the already held lock. Verification subprocesses have the existing Restic timeouts (up to one hour for restore/check). Full reads of very large repositories may require future configurable timeouts. New tables are created idempotently at database initialization; policy configuration participates in existing settings export/import. The new attempts are independent of legacy trust-score evidence; historical run-linked attempts follow the run's deletion cascade, and repository-only evidence is removed with a deleted target. A restart marks interrupted attempts incomplete. No raw subprocess errors or repository credentials are stored in the new evidence; error messages deliberately identify the failed stage rather than raw potentially sensitive output.

## Restic diagnostics

Verification attempts record recognized Restic failures and lock cleanup warnings in
`evidence.restic_diagnostics`. Each entry contains the command stage, category,
exit code, severity and a fixed diagnostic message. The report's reason displays
recognized failures and successful verification with a cleanup warning. Logs
correlate these diagnostics with target, attempt, run (when applicable) and session.
No free-form command output, repository URL or credentials are copied into these
new evidence fields. Existing legacy command logs and API responses are unchanged.

Exit code 11 indicates inability to acquire a repository lock, not proof of a
stale lock or repository corruption. A cleanup warning with exit code 0 does not
invalidate a successful verification. Network, access and integrity text matches
are conservative hints; unrecognized errors remain unclassified failures. This
change does not alter retry, unlock, retention or scheduling behavior and requires
no database migration. Historical evidence is not rewritten.

For the reproduced upstream lock-cleanup behavior, operational precautions and
standalone reproduction procedure, see [Restic known limitations](restic-known-limitations.md).
