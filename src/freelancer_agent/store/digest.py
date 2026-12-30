"""What happened on the owner's day, for the daily message (spec section 9)."""

from __future__ import annotations

from datetime import date, datetime
from typing import Final

from freelancer_agent.domain.digest import DailyFigures
from freelancer_agent.domain.transitions import DraftStatus, Reason
from freelancer_agent.store.repository import Repository, require_aware

BIDS_PER_DAY: Final = "bids_per_day"

_SQL: Final = """
SELECT
  (SELECT count(*) FROM runs WHERE kind = 'hourly' AND started_at >= %(since)s),
  (SELECT count(*) FROM runs WHERE kind = 'hourly' AND started_at >= %(since)s
    AND outcome IS DISTINCT FROM 'ok'),
  (SELECT count(*) FROM projects WHERE first_seen_at >= %(since)s),
  (SELECT coalesce(sum(projects_triaged), 0) FROM runs
    WHERE kind = 'hourly' AND started_at >= %(since)s),
  (SELECT count(*) FROM drafts WHERE kind = 'bid' AND created_at >= %(since)s),
  (SELECT count(*) FROM approvals WHERE approved_at >= %(since)s),
  (SELECT count(*) FROM drafts WHERE kind = 'bid' AND status = 'awaiting_approval')
"""
# Only what the runner or the owner did: the laptop may add rows, but the database sets
# the actor. A draft that failed twice counts once.
_EVENTS_SQL: Final = """
SELECT
  count(DISTINCT draft_id) FILTER (WHERE event = 'tap_rejected' AND actor = 'owner'),
  count(DISTINCT draft_id) FILTER (WHERE event = 'draft_moved' AND actor = 'runner'
    AND details ->> 'to' = %(submitted)s),
  count(DISTINCT draft_id) FILTER (WHERE event = 'draft_moved' AND actor = 'runner'
    AND details ->> 'to' = %(failed)s),
  count(*) FILTER (WHERE event = 'draft_moved' AND actor = 'runner'
    AND details ->> 'reason' = %(capped)s)
FROM audit_log WHERE at >= %(since)s
"""


class DigestRepository(Repository):
    def day_figures(self, day: date, since: datetime, *, minutes_included: int) -> DailyFigures:
        """Everything the database knows about ``day``, which began at ``since``.

        The remaining bids and the minutes used are not among it.
        """
        require_aware(since, "since")
        counts = self._run(
            "count the day",
            lambda: self._db.execute(_SQL, {"since": since}).fetchone(),
        )
        events = self._run(
            "count the events of the day",
            lambda: self._db.execute(
                _EVENTS_SQL,
                {
                    "since": since,
                    "submitted": DraftStatus.SUBMITTED.value,
                    "failed": DraftStatus.FAILED.value,
                    "capped": Reason.CAPS_REACHED.value,
                },
            ).fetchone(),
        )
        skipped = self._run(
            "count the skips of the day",
            lambda: self._db.execute(
                "SELECT skip_reason, count(*) FROM projects WHERE first_seen_at >= %s"
                " AND disposition IN ('skipped_filter', 'skipped_low_fit')"
                " AND skip_reason IS NOT NULL GROUP BY skip_reason",
                (since,),
            ).fetchall(),
        )
        if counts is None or events is None:
            raise RuntimeError("the statement returned no row")
        runs, runs_failed, seen, triaged, drafts, approved, waiting = counts
        rejected, submitted, failed, capped = events
        return DailyFigures(
            day=day,
            runs=runs,
            runs_failed=runs_failed,
            projects_seen=seen,
            projects_triaged=triaged,
            drafts_created=drafts,
            approved=approved,
            rejected=rejected,
            submitted=submitted,
            failed=failed,
            waiting=waiting,
            skipped=tuple((reason, count) for reason, count in skipped),
            limits_reached=(BIDS_PER_DAY,) if capped else (),
            llm_cost_usd_micros=self.llm_cost_since(since),
            bids_remaining=None,
            minutes_used=None,
            minutes_included=minutes_included,
        )
