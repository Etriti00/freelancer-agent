"""The repository against the real schema, acting as the runner's role (fa_drafter).

Running as fa_drafter means a missing grant or a guard the repository trips over
fails here, not in the hourly job.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, LiteralString

import psycopg
import pytest

from freelancer_agent.domain.content_hash import ApprovedContent
from freelancer_agent.domain.dispositions import Disposition
from freelancer_agent.domain.money import from_minor
from freelancer_agent.domain.pricing_policy import ProjectType, apply_policy
from freelancer_agent.freelancer.mapping import pricing_context
from freelancer_agent.freelancer.schemas import Project
from freelancer_agent.store.repository import (
    AnalysisRecord,
    ClientRecord,
    DraftConflictError,
    NewBidDraft,
    Repository,
    RunKind,
    RunSummary,
)
from tests.fixtures.config_factory import make_config
from tests.fixtures.freelancer_stub import project_json
from tests.fixtures.postgres import as_role, reset_role

D = Decimal
Conn = psycopg.Connection[Any]
PRICING = make_config().pricing  # 25 USD per hour, 30 USD fixed, ratio 1.5


@pytest.fixture
def repo(db: Conn) -> Repository:
    as_role(db, "fa_drafter")
    return Repository(db)


def project(**changes: Any) -> Project:
    return Project.model_validate(project_json(**changes))


def analysis() -> AnalysisRecord:
    return AnalysisRecord(
        fit_score=82,
        skill_overlap=D("0.667"),
        est_hours_low=D(2),
        est_hours_high=D(4),
        complexity="low",
        worth_low_minor=600000,
        worth_high_minor=900000,
        budget_realism="realistic",
        competition_summary="3 bids, avg 1050 INR",
        red_flags=("vague scope",),
        prompt_versions="triage@1,value@1",
    )


def bid_draft(stored: Project, text: str = "I can build this scraper.") -> NewBidDraft:
    ctx = pricing_context(stored)
    return NewBidDraft(
        project_id=stored.id,
        project_type=ctx.project_type,
        analysis=analysis(),
        policy=apply_policy(D(9000), ctx, PRICING, D(2)),
        period_days=5,
        text=text,
        injection_flag=False,
        ttl=timedelta(hours=12),
        trace_id="trace-1",
    )


def one(db: Conn, query: LiteralString, params: tuple[object, ...] = ()) -> tuple[Any, ...]:
    row = db.execute(query, params).fetchone()
    assert row is not None
    return row


class TestDiscovery:
    def test_a_new_project_is_stored_with_amounts_in_minor_units(
        self, repo: Repository, db: Conn
    ) -> None:
        repo.upsert_project(project())
        assert repo.dispositions([40810453]) == {40810453: Disposition.NEW}
        assert one(
            db,
            "SELECT budget_min_minor, budget_max_minor, bid_avg_minor, skill_ids,"
            " submitted_at, currency, exchange_rate FROM projects WHERE id = 40810453",
        ) == (
            150000,
            1250000,
            105000,
            [13, 95],
            datetime.fromtimestamp(1794254798, UTC),
            "INR",
            D("0.010684"),
        )

    def test_a_refresh_updates_api_facts_but_keeps_the_runner_decision(
        self, repo: Repository, db: Conn
    ) -> None:
        repo.upsert_project(project())
        repo.set_disposition(40810453, Disposition.SKIPPED_FILTER, "too_many_bids")
        (first_seen,) = one(db, "SELECT first_seen_at FROM projects WHERE id = 40810453")
        repo.upsert_project(project(bid_stats={"bid_count": 41, "bid_avg": 990.0}))
        assert one(
            db,
            "SELECT bid_count, disposition, skip_reason, first_seen_at FROM projects"
            " WHERE id = 40810453",
        ) == (41, "skipped_filter", "too_many_bids", first_seen)

    def test_a_project_links_its_client_and_keeps_it_on_refresh(
        self, repo: Repository, db: Conn
    ) -> None:
        repo.upsert_client(ClientRecord(77, "acme", "DE", D("4.90"), 23, True))
        repo.upsert_project(project(), client_id=77)
        repo.upsert_project(project())
        assert one(db, "SELECT client_id FROM projects WHERE id = 40810453") == (77,)
        repo.upsert_client(ClientRecord(77, "acme", "DE", D("4.95"), 24, True))
        assert one(db, "SELECT rating, review_count FROM clients WHERE id = 77") == (
            D("4.95"),
            24,
        )

    def test_a_refresh_never_restores_purged_text_or_client(
        self, repo: Repository, db: Conn
    ) -> None:
        repo.upsert_client(ClientRecord(77, "acme", "DE", None, None, None))
        repo.upsert_project(project(), client_id=77)
        db.execute(
            "UPDATE projects SET title = NULL, description = NULL, client_id = NULL,"
            " purged_at = now() WHERE id = 40810453"
        )
        repo.upsert_project(project(), client_id=77)
        assert one(
            db, "SELECT title, description, client_id FROM projects WHERE id = 40810453"
        ) == (None, None, None)

    def test_only_known_projects_have_a_disposition(self, repo: Repository) -> None:
        repo.upsert_project(project())
        assert repo.dispositions([40810453, 1]) == {40810453: Disposition.NEW}
        assert repo.dispositions([]) == {}

    def test_an_unknown_project_cannot_get_a_disposition(self, repo: Repository) -> None:
        with pytest.raises(LookupError):
            repo.set_disposition(1, Disposition.CLOSED)


class TestBidDraft:
    def test_a_draft_is_stored_with_its_price_snapshot_and_audit(
        self, repo: Repository, db: Conn
    ) -> None:
        stored = project()
        repo.upsert_project(stored)
        created = repo.create_bid_draft(bid_draft(stored))

        assert one(
            db, "SELECT status, source, current_rev FROM drafts WHERE id = %s", (created.draft_id,)
        ) == ("awaiting_approval", "runner", 1)
        revision = one(
            db,
            "SELECT amount_minor, currency, period_days, text, content_hash, author,"
            " floor_minor, ceiling_minor, exchange_rate, hours_low_clamped,"
            " policy_adjustments FROM draft_revisions WHERE draft_id = %s AND rev = 1",
            (created.draft_id,),
        )
        # Floor: 2 h at 25 USD = 50 USD / 0.010684 = 4679.895 INR, rounded up to
        # 4679.90; ceiling 12500 * 1.5.
        assert revision == (
            900000,
            "INR",
            5,
            "I can build this scraper.",
            created.content_hash,
            "llm",
            467990,
            1875000,
            D("0.010684"),
            D(2),
            [],
        )
        recomputed = ApprovedContent(
            kind="bid",
            target_id=stored.id,
            draft_id=created.draft_id,
            rev=1,
            amount=from_minor(revision[0]),
            currency=revision[1],
            period_days=revision[2],
            text=revision[3],
        ).content_hash()
        assert recomputed == created.content_hash
        assert repo.dispositions([stored.id]) == {stored.id: Disposition.DRAFTED}
        assert one(
            db,
            "SELECT fit_score, trace_id FROM project_analyses WHERE id = %s",
            (created.analysis_id,),
        ) == (82, "trace-1")
        actor, details = one(
            db,
            "SELECT actor, details FROM audit_log WHERE draft_id = %s AND event = 'draft_created'",
            (created.draft_id,),
        )
        assert actor == "runner"
        assert details["content_hash"] == created.content_hash
        assert details["amount_minor"] == 900000

    def test_text_is_stored_normalized(self, repo: Repository, db: Conn) -> None:
        stored = project()
        repo.upsert_project(stored)
        created = repo.create_bid_draft(bid_draft(stored, text="Line one\r\nLine two"))
        assert one(
            db, "SELECT text FROM draft_revisions WHERE draft_id = %s", (created.draft_id,)
        ) == ("Line one\nLine two",)

    def test_an_hourly_draft_stores_no_hours(self, repo: Repository, db: Conn) -> None:
        stored = project(type="hourly", budget={"minimum": 2000.0, "maximum": 4000.0})
        repo.upsert_project(stored)
        new = bid_draft(stored)
        assert new.project_type is ProjectType.HOURLY
        created = repo.create_bid_draft(new)
        assert one(
            db,
            "SELECT hours_low_clamped, floor_minor FROM draft_revisions WHERE draft_id = %s",
            (created.draft_id,),
        ) == (None, 233995)  # 25 USD / 0.010684 = 2339.94... INR, rounded up

    def test_a_second_live_draft_is_refused_and_writes_nothing(
        self, repo: Repository, db: Conn
    ) -> None:
        stored = project()
        repo.upsert_project(stored)
        repo.create_bid_draft(bid_draft(stored))
        with pytest.raises(DraftConflictError):
            repo.create_bid_draft(bid_draft(stored))
        assert one(db, "SELECT count(*) FROM project_analyses") == (1,)
        assert one(db, "SELECT count(*) FROM drafts") == (1,)
        assert one(db, "SELECT count(*) FROM audit_log WHERE event = 'draft_created'") == (1,)

    def test_pending_drafts_count_only_those_that_may_spend_a_bid(
        self, repo: Repository, db: Conn
    ) -> None:
        waiting = project()
        finished = project(id=40810454)
        for stored in (waiting, finished):
            repo.upsert_project(stored)
        repo.create_bid_draft(bid_draft(waiting))
        rejected = repo.create_bid_draft(bid_draft(finished))
        assert repo.drafts_pending() == 2
        reset_role(db)
        db.execute("UPDATE drafts SET status = 'rejected' WHERE id = %s", (rejected.draft_id,))
        as_role(db, "fa_drafter")
        assert repo.drafts_pending() == 1

    def test_the_daily_count_includes_drafts_from_the_given_moment(
        self, repo: Repository, db: Conn
    ) -> None:
        stored = project()
        repo.upsert_project(stored)
        repo.create_bid_draft(bid_draft(stored))
        (now,) = one(db, "SELECT now()")
        assert repo.drafts_created_since(now) == 1
        assert repo.drafts_created_since(now + timedelta(microseconds=1)) == 0


class TestRuntimeStateAndRuns:
    def test_a_fresh_database_is_running_with_no_watermark(self, repo: Repository) -> None:
        state = repo.runtime_state()
        assert (state.paused, state.pause_reason, state.last_discovery_watermark) == (
            False,
            None,
            None,
        )

    def test_the_watermark_only_moves_forward(self, repo: Repository) -> None:
        later = datetime(2026, 11, 10, 12, tzinfo=UTC)
        repo.advance_watermark(later)
        repo.advance_watermark(later - timedelta(hours=1))
        assert repo.runtime_state().last_discovery_watermark == later
        repo.advance_watermark(later + timedelta(minutes=5))
        assert repo.runtime_state().last_discovery_watermark == later + timedelta(minutes=5)

    def test_a_naive_watermark_is_refused(self, repo: Repository) -> None:
        with pytest.raises(ValueError, match="timezone"):
            repo.advance_watermark(datetime(2026, 11, 10, 12))

    def test_a_run_is_recorded_once(self, repo: Repository, db: Conn) -> None:
        run_id = repo.start_run(RunKind.HOURLY, 42)
        summary = RunSummary("ok", False, 20, 8, 1, 1500, None)
        repo.finish_run(run_id, summary)
        assert one(
            db,
            "SELECT kind, github_run_id, outcome, projects_seen, drafts_created,"
            " finished_at IS NOT NULL FROM runs WHERE id = %s",
            (run_id,),
        ) == ("hourly", 42, "ok", 20, 1, True)
        with pytest.raises(LookupError):
            repo.finish_run(run_id, summary)
