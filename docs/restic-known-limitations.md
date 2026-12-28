# Restic known limitations

## Successful restore with failed lock cleanup

Restic 0.20.0 can finish a restore successfully and return exit code `0` even
when the backend rejects deletion of its repository lock. In the tested case,
Restic writes a cleanup error to stderr, but that error does not change the
restore exit code. The upstream implementation logs the error in
[`internal/repository/lock.go` (v0.20.0)](https://github.com/restic/restic/blob/v0.20.0/internal/repository/lock.go).

A residual shared lock can block later exclusive operations, such as a
repository check or retention. A successful restore is not proof that its
lock has been released. Conversely, a lock acquisition failure is not proof
that the repository is corrupt or that the lock is stale.

## Evidence and scope

On 28 December 2026, the behavior was reproduced in a disposable, loopback-only
laboratory using Restic 0.20.0 (Go 1.26.12) and Rclone 1.76.1 from the Arkive
image on Linux amd64. Restic used its native REST backend, a selective HTTP
fault-injection proxy and an unmodified `rclone serve restic` server backed by
a temporary local filesystem. No Arkive application code or cloud account
was involved. These binaries were built by Arkive with its dependency updates;
reproduction with the official upstream Restic binary is still pending.

| Scenario | Observed result |
| --- | --- |
| Healthy restore | Exit 0, matching SHA256, no residual lock |
| One HTTP 500 on lock DELETE | Retry succeeded, exit 0, matching SHA256, no residual lock |
| HTTP 403 on lock DELETE (3 trials) | 3/3 exit 0, matching SHA256, cleanup error on stderr and exact injected lock left behind |
| Subsequent exclusive check (3 trials) | 3/3 exit 11 |
| Ordinary unlock after fault removal | 3/3 successful; no residual locks |
| Full read-data check after recovery | 3/3 successful; no integrity errors reported |

The 403 trials exercised both JSON and text output modes. The injected error
was restricted to lock deletion; it was not a failure to restore data. These
results establish the behavior under the tested conditions, not the frequency
of this problem in normal operation.

A separate Arkive development incident on pCloud involved a successful sample
verification followed by a residual lock that blocked retention and structural
checks. Restarting Arkive removed the residual lock and checks resumed. The
original cause of that incident is unknown: the laboratory's HTTP 403 is an
intentional fault and is not evidence that pCloud returned HTTP 403.

## What Arkive does today

Arkive's structured Restic diagnostics distinguish `repository_locked` (lock
acquisition failure, including exit code 11) from `lock_cleanup_warning` (a
recognized release failure, potentially with exit code 0). Verification evidence
can retain the warning even when the data verification passes. See
[Target integrity verification](target-integrity.md#restic-diagnostics).

This change does not add lock ownership tracking, post-command lock inspection,
new automatic unlocks, retries or backoff. Existing startup recovery behavior
is unchanged. An absence of a recognized warning is not evidence that a lock
was successfully deleted; a repository can also be unreachable during cleanup.

## Recovery precautions

Do not infer that a lock is stale from its age or exit code alone. Check whether
any other process, container or host is using the same repository. Restic's
stale-lock detection has a reported container PID namespace issue: containers
with the same hostname may not share the same process namespace. See
[Restic issue #5641](https://github.com/restic/restic/issues/5641).

An operator should first establish that the repository is quiescent and that
access and connectivity have been restored. Use normal Restic recovery only
after confirming that the locks are stale and that other repository users are
not affected. Ordinary `restic unlock` is not a targeted deletion of a particular
operation's lock. Never use `unlock --remove-all`, bypass locking for data
operations, or delete lock files directly as a routine response to contention.
After recovery, run the appropriate repository integrity check.

## Reproduce the upstream behavior

The standalone reproducer is stored in
`scripts/diagnostics/restic-unlock-reproducer.py` in the Arkive source tree.
It requires Python 3 (standard library only), Restic and Rclone on PATH. It
creates its own temporary repository, test password and restored files; it
does not import Arkive or need cloud credentials. Use only a disposable
laboratory. From the repository root, using an already-built Arkive image
with the tool versions under test:

```bash
docker run --rm -i --network none --entrypoint python \
  islamdiaa/arkive:dev-fix3a-1 - --repeat 3 \
  < scripts/diagnostics/restic-unlock-reproducer.py
```

Substitute the locally available image tag for future releases. The image is
used only to supply the binaries; the Arkive service is not started. No host
mounts, production repository or Docker socket are required. The script's
exit code 0 means the original behavior reproduced in all trials with controls
passing. Exit 2 means the original behavior did not reproduce in all trials;
inspect the actual output rather than treating a changed upstream behavior as
a regression. Other errors may indicate a laboratory failure.

## Upstream status and follow-up

The restore behavior is a reproduced upstream limitation, not yet a newly
accepted Restic bug report. A report should distinguish the successful data
operation from failed lock cleanup and ask how automated clients should be
informed. Related upstream discussion:
[Restic issue #3541](https://github.com/restic/restic/issues/3541) and
[Restic issue #5641](https://github.com/restic/restic/issues/5641) (separate
container lock-ownership problem). The latter is not evidence of the original
pCloud cause.

Before submitting a new report, repeat with the official Restic binary and
check for duplicates. In Arkive, persistent tracking of Restic operations,
verification of their lock lifecycle, safe recovery and bounded retry/backoff
are proposed follow-up work, not guarantees of the current implementation.
