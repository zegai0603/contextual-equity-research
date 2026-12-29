from __future__ import annotations

from datetime import UTC, datetime, timedelta

SEC_ERROR_RETRY_MINUTES = 15


def source_poll_interval_minutes(
    source_name: str,
    *,
    configured_interval_minutes: int,
    source_error: str | None,
    jitter_tolerance_minutes: int = 5,
) -> int:
    """Return the persisted polling interval used by both scheduling and health."""

    interval = max(1, configured_interval_minutes)
    if source_error:
        if source_name == "sec_edgar":
            return SEC_ERROR_RETRY_MINUTES
        return interval
    jitter = min(interval - 1, max(0, jitter_tolerance_minutes))
    return interval - jitter


def next_source_poll_at(
    source_name: str,
    last_polled_at: datetime,
    *,
    configured_interval_minutes: int,
    source_error: str | None,
    jitter_tolerance_minutes: int = 5,
) -> datetime:
    """Return the deterministic next permitted poll timestamp."""

    observed = (
        last_polled_at if last_polled_at.tzinfo is not None else last_polled_at.replace(tzinfo=UTC)
    )
    minutes = source_poll_interval_minutes(
        source_name,
        configured_interval_minutes=configured_interval_minutes,
        source_error=source_error,
        jitter_tolerance_minutes=jitter_tolerance_minutes,
    )
    return observed + timedelta(minutes=minutes)
