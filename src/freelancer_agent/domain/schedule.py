"""When the hourly run may work, and when the owner's day began (spec 4.5). Pure.

Both follow the owner's wall clock in the configured timezone, not UTC: active
hours keep cards from arriving at night, and the daily caps reset at the owner's
midnight, also on the days the clock changes. Only the LLM budget resets at midnight UTC.
"""

from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from freelancer_agent.config import AppConfig


def within_active_hours(now: datetime, config: AppConfig) -> bool:
    """Whether the owner's wall clock is in a window; the start counts, the end does not."""
    wall = _local(now, config).time()
    return any(window.start <= wall < window.end for window in config.active_hours)


def local_day_start(now: datetime, config: AppConfig) -> datetime:
    """The last midnight on the owner's wall clock, in UTC."""
    # Replacing the wall time picks the offset in force at midnight, which is not
    # the current one on a day the clock changes.
    midnight = _local(now, config).replace(hour=0, minute=0, second=0, microsecond=0, fold=0)
    return midnight.astimezone(UTC)


def budget_day_start(now: datetime) -> datetime:
    """The last midnight in UTC, when the daily LLM budget starts anew (spec 11.1)."""
    if now.tzinfo is None:
        raise ValueError("now must be timezone aware")
    return now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)


def _local(now: datetime, config: AppConfig) -> datetime:
    if now.tzinfo is None:
        raise ValueError("now must be timezone aware")
    return now.astimezone(ZoneInfo(config.timezone))
