"""What the runner decided about a project (spec section 5, ``projects.disposition``). Pure."""

from __future__ import annotations

from enum import StrEnum


class Disposition(StrEnum):
    NEW = "new"
    DRAFTED = "drafted"
    SKIPPED_FILTER = "skipped_filter"
    SKIPPED_LOW_FIT = "skipped_low_fit"
    REJECTED = "rejected"
    EXPIRED = "expired"
    BID_SUBMITTED = "bid_submitted"
    BID_EXISTS = "bid_exists"
    CLOSED = "closed"


# The runner never drafts a project again once it reached one of these; only the
# owner can ask for a fresh draft, through MCP.
TERMINAL_DISPOSITIONS = frozenset(Disposition) - {Disposition.NEW, Disposition.DRAFTED}


def runner_may_draft(disposition: Disposition | None) -> bool:
    """True for an unseen project (None) or one seen but not yet drafted.

    ``drafted`` is not terminal (the draft's outcome sets the final disposition),
    but it already has a live draft, so the runner does not draft it again.
    """
    return disposition is None or disposition is Disposition.NEW
