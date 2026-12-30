"""The figures of the owner's daily message (spec section 9). Pure."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date

_REASON_PATTERN = re.compile(r"^[a-z_]{1,64}$")


@dataclass(frozen=True, slots=True)
class DailyFigures:
    """What happened on one of the owner's days. ``None`` means that nobody could tell."""

    day: date
    runs: int
    # Runs that failed or never came to an end.
    runs_failed: int
    # Projects first seen on this day; the skip reasons are about the same projects.
    projects_seen: int
    projects_triaged: int
    drafts_created: int
    approved: int
    rejected: int
    submitted: int
    failed: int
    # Drafts that wait for the owner now, whenever they were made.
    waiting: int
    skipped: tuple[tuple[str, int], ...]
    # Daily limits that kept a draft or a bid from going on, by name.
    limits_reached: tuple[str, ...]
    llm_cost_usd_micros: int
    bids_remaining: int | None
    minutes_used: int | None
    minutes_included: int

    def __post_init__(self) -> None:
        counts = [
            self.runs,
            self.runs_failed,
            self.projects_seen,
            self.projects_triaged,
            self.drafts_created,
            self.approved,
            self.rejected,
            self.submitted,
            self.failed,
            self.waiting,
            self.llm_cost_usd_micros,
        ]
        for count in counts:
            if count < 0:
                raise ValueError("counts cannot be negative")
        if self.minutes_included <= 0:
            raise ValueError("minutes_included must be positive")
        if self.bids_remaining is not None and self.bids_remaining < 0:
            raise ValueError("bids_remaining cannot be negative")
        if self.minutes_used is not None and self.minutes_used < 0:
            raise ValueError("minutes_used cannot be negative")

        if not all(_REASON_PATTERN.fullmatch(name) for name in self.limits_reached):
            raise ValueError("a limit must be a short code")
        seen_reasons: set[str] = set()
        for reason, count in self.skipped:
            if count < 0:
                raise ValueError("skip counts cannot be negative")
            if not _REASON_PATTERN.fullmatch(reason):
                raise ValueError("a skip reason must be a short code")
            if reason in seen_reasons:
                raise ValueError(f"duplicate reason code: {reason}")
            seen_reasons.add(reason)
