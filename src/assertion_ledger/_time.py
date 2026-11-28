"""Time helpers. Every datetime inside the ledger is timezone-aware UTC.

Naive datetimes (no timezone) are treated as UTC, so "2026-09-01" means
midnight UTC on 1 September 2026.
"""

import re
from datetime import UTC, date, datetime, timedelta

_DURATION_RE = re.compile(r"^\s*(\d+)\s*([smhdw])\s*$")
_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}


def utc_now() -> datetime:
    return datetime.now(UTC)


def ensure_utc(dt: datetime) -> datetime:
    """Attach UTC to naive datetimes; convert aware ones to UTC."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def parse_datetime(value: str | date | datetime) -> datetime:
    """Parse '2026-09-01', '2026-09-01T10:00:00Z' or a date/datetime object into UTC."""
    if isinstance(value, datetime):
        return ensure_utc(value)
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=UTC)
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return ensure_utc(datetime.fromisoformat(text))
    except ValueError as exc:
        raise ValueError(f"not an ISO date or datetime: {value!r}") from exc


def parse_duration(value: str | int | float | timedelta) -> timedelta:
    """Parse '14d', '12h', '30m', '45s' or '2w'. Plain numbers are seconds."""
    if isinstance(value, timedelta):
        return value
    if isinstance(value, int | float):
        return timedelta(seconds=value)
    match = _DURATION_RE.match(value)
    if not match:
        raise ValueError(f"not a duration like '14d' or '12h': {value!r}")
    amount, unit = match.groups()
    return timedelta(seconds=int(amount) * _UNIT_SECONDS[unit])


def format_duration(td: timedelta) -> str:
    """Inverse of parse_duration for whole units: timedelta(days=14) -> '14d'."""
    seconds = int(td.total_seconds())
    for unit in ("w", "d", "h", "m"):
        size = _UNIT_SECONDS[unit]
        if seconds and seconds % size == 0:
            return f"{seconds // size}{unit}"
    return f"{seconds}s"


def fmt_day(dt: datetime | None) -> str:
    """Short date for traces: 2026-09-01, or '∞' for open-ended."""
    return dt.strftime("%Y-%m-%d") if dt else "∞"
