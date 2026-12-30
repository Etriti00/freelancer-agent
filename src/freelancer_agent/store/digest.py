"""What happened on the owner's day, for the daily message (spec section 9)."""

from __future__ import annotations

from datetime import date, datetime
from typing import Final

from freelancer_agent.domain.digest import DailyFigures
from freelancer_agent.domain.transitions import DraftStatus, Reason
from freelancer_agent.store.repository import Repository, require_aware

BIDS_PER_DAY: Final = "bids_per_day"
NO_BIDS_LEFT: Final = Reason.NO_BIDS_LEFT.value

_SQL: Final = """
SELECT
  (SELECT count(*) FROM runs WHERE kind = 'hourly'
    AND started_at >= %(since)s AND started_at < %(until)s),
  (SELECT count(*) FROM runs WHERE kind = 'hourly'
    AND started_at >= %(since)s AND started_at < %(until)s
    AND outcome IS DISTINCT FROM 'ok'),
  (SELECT count(*) FROM projects WHERE first_seen_at >= %(since)s AND first_seen_at < %(until)s),
  (SELECT coalesce(sum(projects_triaged), 0) FROM runs
    WHERE kind = 'hourly'
    AND started_at >= %(since)s AND started_at < %(until)s),
  (SELECT count(*) FROM drafts WHERE kind = 'bid' AND source = 'runner'
    AND created_at >= %(since)s AND created_at < %(until)s),
  (SELECT count(*) FROM drafts WHERE kind = 'bid' AND source <> 'runner'
    AND created_at >= %(since)s AND created_at < %(until)s),
  (SELECT coalesce(sum(cost_usd_micros), 0) FROM llm_calls
    WHERE created_at >= %(since)s AND created_at < %(until)s),
  (SELECT count(*) FROM approvals WHERE approved_at >= %(since)s AND approved_at < %(until)s),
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
    AND details ->> 'reason' = %(capped)s),
  count(*) FILTER (WHERE event = 'draft_moved' AND actor = 'runner'
    AND details ->> 'reason' = %(no_bids)s)
FROM audit_log WHERE at >= %(since)s AND at < %(until)s
"""


class DigestRepository(Repository):
    def day_figures(self, day: date, since: datetime, until: datetime) -> DailyFigures:
        """Everything the database knows about ``day``, from ``since`` until just before
        ``until``. Only ``waiting`` is about now. The remaining bids are not among it."""
        require_aware(since, "since")
        require_aware(until, "until")
        span = {"since": since, "until": until}
        counts = self._run(
            "count the day",
            lambda: self._db.execute(_SQL, span).fetchone(),
        )
        events = self._run(
            "count the events of the day",
            lambda: self._db.execute(
                _EVENTS_SQL,
                {
                    **span,
                    "submitted": DraftStatus.SUBMITTED.value,
                    "failed": DraftStatus.FAILED.value,
                    "capped": Reason.CAPS_REACHED.value,
                    "no_bids": NO_BIDS_LEFT,
                },
            ).fetchone(),
        )
        skipped = self._run(
            "count the skips of the day",
            lambda: self._db.execute(
                "SELECT skip_reason, count(*) FROM projects WHERE first_seen_at >= %(since)s"
                " AND first_seen_at < %(until)s"
                " AND disposition IN ('skipped_filter', 'skipped_low_fit')"
                " AND skip_reason IS NOT NULL GROUP BY skip_reason",
                span,
            ).fetchall(),
        )
        if counts is None or events is None:
            raise RuntimeError("the statement returned no row")
        runs, runs_failed, seen, triaged, drafts, laptop, cost, approved, waiting = counts
        rejected, submitted, failed, capped, no_bids = events
        limits = ((BIDS_PER_DAY, capped), (NO_BIDS_LEFT, no_bids))
        return DailyFigures(
            day=day,
            runs=runs,
            runs_failed=runs_failed,
            projects_seen=seen,
            projects_triaged=triaged,
            drafts_created=drafts,
            drafts_from_laptop=laptop,
            approved=approved,
            rejected=rejected,
            submitted=submitted,
            failed=failed,
            waiting=waiting,
            skipped=tuple((reason, count) for reason, count in skipped),
            limits_reached=tuple(name for name, times in limits if times),
            llm_cost_usd_micros=int(cost),
            bids_remaining=None,
        )
