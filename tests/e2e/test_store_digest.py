"""The figures of the daily message, read as the runner from a real database."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import Any

import psycopg
import pytest

from freelancer_agent.domain.digest import DailyFigures
from freelancer_agent.store.digest import DigestRepository
from tests.fixtures.drafts import insert_open_draft
from tests.fixtures.postgres import as_role, insert_project, reset_role

Conn = psycopg.Connection[Any]
DAY = date(2026, 12, 30)
OLD = timedelta(hours=20)
NOTHING = DailyFigures(
    day=DAY,
    runs=0,
    runs_failed=0,
    projects_seen=0,
    projects_triaged=0,
    drafts_created=0,
    drafts_from_laptop=0,
    approved=0,
    rejected=0,
    submitted=0,
    failed=0,
    waiting=0,
    skipped=(),
    limits_reached=(),
    llm_cost_usd_micros=0,
    bids_remaining=None,
)


def figures(
    db: Conn, *, ago: timedelta = timedelta(hours=16), until: timedelta = timedelta(1)
) -> DailyFigures:
    as_role(db, "fa_drafter")
    now = datetime.now(UTC)
    return DigestRepository(db).day_figures(DAY, now - ago, now + until)


def event(
    db: Conn, draft: str, name: str, actor: str = "runner", *, ago: Any = None, **details: str
) -> None:
    db.execute("SET LOCAL session_replication_role = replica")  # The actor is set by a trigger.
    db.execute(
        "INSERT INTO audit_log (actor, event, draft_id, details, at)"
        " VALUES (%s, %s, %s, %s, now() - %s)",
        (actor, name, draft, json.dumps(details), ago or timedelta(0)),
    )
    db.execute("SET LOCAL session_replication_role = origin")


def test_a_day_without_anything(db: Conn) -> None:
    found = figures(db)
    assert found.day == DAY
    assert (found.runs, found.projects_seen, found.drafts_created, found.waiting) == (0, 0, 0, 0)
    assert (found.skipped, found.limits_reached, found.llm_cost_usd_micros) == ((), (), 0)
    # Nobody has asked for them yet, which is not the same as none.
    assert found.bids_remaining is None


def test_runs_count_with_those_that_never_ended(db: Conn) -> None:
    db.execute(
        "INSERT INTO runs (kind, started_at, outcome, projects_triaged) VALUES"
        " ('hourly', now(), 'ok', 3), ('hourly', now(), 'failed', 2), ('hourly', now(), NULL, 0),"
        " ('event', now(), 'failed', 9), ('hourly', now() - %s, 'failed', 9)",
        (OLD,),
    )
    found = figures(db)
    assert (found.runs, found.runs_failed, found.projects_triaged) == (3, 2, 5)


def test_projects_and_skips_are_those_first_seen_on_the_day(db: Conn) -> None:
    for number in range(1, 6):
        insert_project(db, number)
    db.execute(
        "UPDATE projects SET disposition = 'skipped_filter', skip_reason = 'language'"
        " WHERE id IN (1, 2, 5)"
    )
    db.execute(
        "UPDATE projects SET disposition = 'skipped_low_fit', skip_reason = 'proposal_rejected'"
        " WHERE id = 3"
    )
    db.execute("UPDATE projects SET first_seen_at = now() - %s WHERE id = 5", (OLD,))
    found = figures(db)
    assert found.projects_seen == 4
    assert dict(found.skipped) == {"language": 2, "proposal_rejected": 1}


def test_drafts_approvals_and_what_waits(db: Conn) -> None:
    insert_open_draft(db, 1, "awaiting_approval", source="mcp")
    insert_open_draft(db, 2, "approved")
    insert_open_draft(db, 3, "approved", approved_ago=OLD)
    old = insert_open_draft(db, 4, "awaiting_approval")
    db.execute("SET LOCAL session_replication_role = replica")
    db.execute("UPDATE drafts SET created_at = now() - %s WHERE id = %s", (OLD, old))
    db.execute("SET LOCAL session_replication_role = origin")
    found = figures(db)
    assert (found.drafts_created, found.drafts_from_laptop) == (2, 1)
    assert (found.approved, found.waiting) == (1, 2)


def test_events_count_once_and_only_from_who_may_cause_them(db: Conn) -> None:
    first = insert_open_draft(db, 1, "awaiting_approval")
    second = insert_open_draft(db, 2, "awaiting_approval")
    third = insert_open_draft(db, 3, "awaiting_approval")
    for draft in (first, second):
        event(db, draft, "tap_rejected", "owner")
    event(db, first, "draft_moved", to="submitted", reason="bid_placed")
    event(db, first, "draft_moved", to="failed", reason="api_rejected")
    event(db, first, "draft_moved", to="failed", reason="api_rejected")
    before = figures(db)
    assert (before.rejected, before.submitted, before.failed) == (2, 1, 1)
    reset_role(db)
    # A draft of its own, since one that counts already would hide them.
    event(db, third, "tap_rejected", "owner", ago=OLD)
    event(db, third, "draft_moved", ago=OLD, to="submitted")
    for name, status in (("tap_rejected", ""), ("draft_moved", "submitted")):
        event(db, third, name, "mcp", to=status, reason="caps_reached")
    assert figures(db) == before


@pytest.mark.parametrize(
    ("reason", "limits"),
    [("caps_reached", ("bids_per_day",)), ("no_bids_left", ("no_bids_left",)), ("paused", ())],
)
def test_a_bid_that_waited_for_the_daily_limit(
    db: Conn, reason: str, limits: tuple[str, ...]
) -> None:
    draft = insert_open_draft(db, 1, "approved")
    event(db, draft, "draft_moved", to="approved", reason=reason)
    assert figures(db).limits_reached == limits


def test_spend_of_the_day(db: Conn) -> None:
    db.execute(
        "INSERT INTO llm_calls (created_at, trace_id, role, provider, model, prompt_version,"
        " cost_usd_micros, outcome) SELECT now() - ago, 't', 'triage', 'p', 'm', 'v', cost, 'ok'"
        " FROM (VALUES (interval '0', 700), (interval '1 hour', 50), (%s, 9000)) AS c (ago, cost)",
        (OLD,),
    )
    assert figures(db).llm_cost_usd_micros == 750


def test_nothing_of_the_next_day_counts(db: Conn) -> None:
    """The summary comes after midnight; those rows belong to the next one."""
    draft = insert_open_draft(db, 1, "approved")
    insert_open_draft(db, 2, "awaiting_approval", source="mcp")
    db.execute("UPDATE projects SET disposition = 'skipped_filter', skip_reason = 'language'")
    db.execute("INSERT INTO runs (kind, outcome, projects_triaged) VALUES ('hourly', 'failed', 3)")
    db.execute(
        "INSERT INTO llm_calls (trace_id, role, provider, model, prompt_version,"
        " cost_usd_micros, outcome) VALUES ('t', 'triage', 'p', 'm', 'v', 700, 'ok')"
    )
    event(db, draft, "tap_rejected", "owner")
    for status, reason in (("submitted", "caps_reached"), ("failed", "no_bids_left")):
        event(db, draft, "draft_moved", to=status, reason=reason)
    today = figures(db)
    assert (today.runs, today.submitted, today.llm_cost_usd_micros) == (1, 1, 700)
    reset_role(db)
    found = figures(db, until=-timedelta(hours=1))
    # Only what waits is about now.
    assert found == replace(NOTHING, waiting=1)


@pytest.mark.parametrize("which", [0, 1])
def test_a_time_without_a_zone_is_refused(db: Conn, which: int) -> None:
    times = [datetime(2026, 12, 30, tzinfo=UTC), datetime(2026, 12, 31, tzinfo=UTC)]
    times[which] = times[which].replace(tzinfo=None)
    with pytest.raises(ValueError, match="timezone aware"):
        DigestRepository(db).day_figures(DAY, times[0], times[1])
