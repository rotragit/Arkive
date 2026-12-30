"""Per-target integrity policy and UTC elapsed-time scheduling."""

from datetime import UTC, datetime, timedelta
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

Frequency = Literal["every_backup", "daily", "weekly", "monthly", "manual"]
KINDS = ("sample", "structural", "full")
INTERVALS = {"daily": timedelta(days=1), "weekly": timedelta(days=7), "monthly": timedelta(days=30)}
MAX_SAMPLE_BYTES = 256 * 1024 * 1024


class IntegrityPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sample: Frequency = "manual"
    structural: Frequency = "manual"
    full: Frequency = "manual"
    max_files: int = Field(default=3, ge=1, le=20, strict=True)
    max_file_bytes: int = Field(default=MAX_SAMPLE_BYTES, ge=1, le=MAX_SAMPLE_BYTES, strict=True)
    max_total_bytes: int = Field(default=MAX_SAMPLE_BYTES, ge=1, le=MAX_SAMPLE_BYTES, strict=True)


def now_utc() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds")


def next_due(frequency: Frequency, last: str | None) -> str | None:
    if frequency not in INTERVALS or not last:
        return None
    return (datetime.fromisoformat(last) + INTERVALS[frequency]).isoformat()


def decision(frequency: Frequency, last: str | None, *, backup: bool, now: str) -> str:
    if frequency == "manual":
        return "disabled"
    if frequency == "every_backup":
        return "due" if backup else "not_due"
    deadline = next_due(frequency, last)
    return "due" if deadline is None or datetime.fromisoformat(now) >= datetime.fromisoformat(deadline) else "not_due"
