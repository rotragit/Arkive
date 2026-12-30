"""Conservative Restic diagnostics. Never persist free-form subprocess output.

Exit codes are documented by Restic (075_scripting.html). Text matches are
heuristics, not proof of corruption, stale locks or safe retry eligibility.
"""

import logging
import re
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.utils.subprocess_runner import CommandResult

logger = logging.getLogger("arkive.restic")
MAX_DIAGNOSTICS = 32

_MESSAGES = {
    "repository_locked": "Restic could not acquire the repository lock",
    "lock_timeout": "Restic reported a lock acquisition timeout",
    "execution_timeout": "Restic exceeded the command runtime limit",
    "network_error": "Restic reported a network or transport error",
    "authentication_error": "Restic reported an authentication or access error",
    "repository_missing": "Restic reports that the repository does not exist",
    "integrity_error": "Restic reported an integrity problem; investigate before repair",
    "lock_cleanup_warning": "Restic reported a problem releasing a repository lock",
    "interrupted": "Restic execution was interrupted",
    "incomplete": "Restic reported an incomplete operation",
    "execution_error": "Restic could not be executed or monitored",
    "unknown_error": "Restic failed without a recognized cause",
}


@dataclass(frozen=True)
class ResticDiagnostic:
    stage: str
    category: str
    exit_code: int
    message: str
    severity: str

    def summary(self) -> str:
        return f"{self.message} ({self.stage}, rc={self.exit_code})"


# Only fixed categories/messages enter durable evidence. Backend text can
# contain arbitrary credentials, URLs, paths or control characters.
def diagnose(stage: str, result: "CommandResult") -> list[ResticDiagnostic]:
    rc = result.returncode
    stderr = result.stderr.lower() if isinstance(result.stderr, str) else ""
    termination = getattr(result, "termination", None)
    # check can write error diagnostics on stdout (JSON or text). Other
    # commands list filenames and snapshot paths there; do not classify them.
    text = stderr
    if stage in ("check", "check_full") and rc != 0 and isinstance(result.stdout, str):
        text += "\n" + result.stdout.lower()
    issues = []

    def add(category: str, severity: str = "error") -> None:
        issues.append(ResticDiagnostic(stage, category, rc, _MESSAGES[category], severity))

    if rc != 0:
        add(_failure_category(stage, rc, termination, stderr, text))
    if any(
        p in stderr
        for p in ("error while unlocking", "unable to remove lock", "failed to remove lock", "error removing lock")
    ):
        add("lock_cleanup_warning", "warning")
    return issues


_LOCK_ERRORS = (
    "repository is already locked",
    "unable to create lock in backend",
    "failed to acquire lock",
)
_ACCESS_ERRORS = (
    "wrong password",
    "invalid password",
    "no key found in repository",
    "authentication failed",
    "unable to authenticate",
    "accessdenied",
    "permission denied",
    "signaturedoesnotmatch",
    "401 unauthorized",
    "403 forbidden",
)
_NETWORK_ERRORS = (
    "connection refused",
    "connection reset",
    "network is unreachable",
    "no route to host",
    "i/o timeout",
    "temporary failure in name resolution",
    "no such host",
    "tls handshake timeout",
    "broken pipe",
)
_INTEGRITY_ERRORS = (
    "repository is damaged",
    "ciphertext verification failed",
    "hash does not match",
    "pack checksum mismatch",
)
_LOCK_TIMEOUT = re.compile(r"(?:timed out|timeout) (?:while )?(?:waiting for|acquiring) (?:the )?lock")


def _failure_category(stage: str, rc: int, termination: str | None, stderr: str, text: str) -> str:
    if termination == "timeout" or (rc == -1 and re.fullmatch(r"command timed out after \d+s", stderr)):
        return "execution_timeout"
    if termination == "cancelled" or rc == 130 or (rc == -2 and stderr == "command cancelled"):
        return "interrupted"
    if termination == "execution_error":
        return "execution_error"
    if rc < 0:
        return "interrupted"
    if rc == 10:
        return "repository_missing"
    if rc == 12:
        return "authentication_error"
    if rc == 3 and stage in ("backup", "forget"):
        return "incomplete"
    if rc == 11 or any(p in text for p in _LOCK_ERRORS) or _LOCK_TIMEOUT.search(text):
        # rc=11 alone does not establish that a timeout occurred or that
        # the lock is stale. Never use this classification to remove it.
        return "lock_timeout" if _LOCK_TIMEOUT.search(text) else "repository_locked"
    if any(p in text for p in _ACCESS_ERRORS):
        return "authentication_error"
    if any(p in text for p in _NETWORK_ERRORS):
        return "network_error"
    if stage in ("check", "check_full") and any(p in text for p in _INTEGRITY_ERRORS):
        return "integrity_error"
    return "unknown_error"


# Per-attempt scope, not shared mutable state on BackupEngine. This captures
# listing failures and successful restores with cleanup warnings too, while
# keeping public engine return contracts and existing mocks unchanged.
_active: ContextVar[list[ResticDiagnostic] | None] = ContextVar("restic_diagnostics", default=None)


@contextmanager
def capture_diagnostics():
    issues: list[ResticDiagnostic] = []
    token = _active.set(issues)
    try:
        yield issues
    finally:
        _active.reset(token)


def record_diagnostics(stage: str, target_id: str, result: "CommandResult") -> None:
    for issue in diagnose(stage, result):
        logger.warning(
            "Restic diagnostic: target=%s stage=%s category=%s severity=%s rc=%s",
            target_id,
            issue.stage,
            issue.category,
            issue.severity,
            issue.exit_code,
        )
        active = _active.get()
        if active is not None and len(active) < MAX_DIAGNOSTICS:
            active.append(issue)


def diagnostic_evidence(issues: list[ResticDiagnostic]) -> list[dict]:
    return [asdict(issue) for issue in issues]
