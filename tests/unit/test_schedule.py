"""The owner's active hours and day start, by wall clock in Belgrade (UTC+1, +2 in summer)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from freelancer_agent.config import AppConfig, parse_config
from freelancer_agent.domain.schedule import budget_day_start, local_day_start, within_active_hours
from tests.fixtures.config_factory import BASE, make_config

CONFIG = make_config()  # Europe/Belgrade, 07:00 to 23:00


def windows(*pairs: tuple[str, str]) -> AppConfig:
    hours: list[dict[str, Any]] = [{"start": start, "end": end} for start, end in pairs]
    return parse_config({**BASE, "active_hours": hours})


@pytest.mark.parametrize(
    ("wall", "active"),
    [
        ((6, 59, 59, 999_999), False),
        ((7, 0, 0, 0), True),
        ((22, 59, 59, 999_999), True),
        ((23, 0, 0, 0), False),
        ((0, 0, 0, 0), False),
    ],
)
def test_the_start_of_a_window_is_active_and_its_end_is_not(
    wall: tuple[int, int, int, int], active: bool
) -> None:
    hour, minute, second, micro = wall
    now = datetime(2026, 6, 15, hour, minute, second, micro, tzinfo=ZoneInfo("Europe/Belgrade"))
    assert within_active_hours(now, CONFIG) is active
    assert within_active_hours(now.astimezone(UTC), CONFIG) is active


@pytest.mark.parametrize(
    ("hour", "minute", "active"),
    [(9, 59, True), (10, 0, False), (11, 59, False), (12, 0, True)],
)
def test_the_gap_between_two_windows_is_not_active(hour: int, minute: int, active: bool) -> None:
    config = windows(("07:00", "12:00"), ("14:00", "22:00"))
    assert within_active_hours(datetime(2026, 6, 15, hour, minute, tzinfo=UTC), config) is active


def test_the_window_follows_the_wall_clock_through_the_seasons() -> None:
    assert within_active_hours(datetime(2026, 6, 15, 5, 30, tzinfo=UTC), CONFIG)  # 07:30
    assert not within_active_hours(datetime(2026, 1, 15, 5, 30, tzinfo=UTC), CONFIG)  # 06:30


@pytest.mark.parametrize(
    ("now", "start"),
    [
        # Either side of the owner's midnight, which is 22:00 UTC in summer.
        (datetime(2026, 6, 15, 21, 59, 59, tzinfo=UTC), datetime(2026, 6, 14, 22, tzinfo=UTC)),
        (datetime(2026, 6, 15, 22, 0, 0, tzinfo=UTC), datetime(2026, 6, 15, 22, tzinfo=UTC)),
        # The clock goes forward at 01:00 UTC: midnight was still winter time.
        (datetime(2026, 3, 29, 12, tzinfo=UTC), datetime(2026, 3, 28, 23, tzinfo=UTC)),
        # The clock goes back at 01:00 UTC: midnight was still summer time, also
        # when asked during the repeated hour.
        (datetime(2026, 10, 25, 12, tzinfo=UTC), datetime(2026, 10, 24, 22, tzinfo=UTC)),
        (datetime(2026, 10, 25, 1, 30, tzinfo=UTC), datetime(2026, 10, 24, 22, tzinfo=UTC)),
    ],
)
def test_the_day_starts_at_the_owners_midnight(now: datetime, start: datetime) -> None:
    assert local_day_start(now, CONFIG) == start


def test_the_budget_starts_anew_at_midnight_utc_wherever_the_owner_is() -> None:
    evening = datetime(2026, 12, 23, 19, 30, tzinfo=ZoneInfo("America/New_York"))
    assert budget_day_start(evening) == datetime(2026, 12, 24, tzinfo=UTC)
    before = evening.replace(hour=18)
    assert budget_day_start(before) == datetime(2026, 12, 23, tzinfo=UTC)


def test_a_naive_time_is_refused() -> None:
    naive = datetime(2026, 6, 15, 12)
    with pytest.raises(ValueError, match="timezone aware"):
        within_active_hours(naive, CONFIG)
    with pytest.raises(ValueError, match="timezone aware"):
        local_day_start(naive, CONFIG)
    with pytest.raises(ValueError, match="timezone aware"):
        budget_day_start(naive)
