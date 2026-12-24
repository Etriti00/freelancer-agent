"""The repository against the real schema, acting as the runner's role (fa_drafter).

Running as fa_drafter means a missing grant or a guard the repository trips over
fails here, not in the hourly job.
"""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, LiteralString

import psycopg
import pytest

from freelancer_agent.domain.content_hash import ApprovedContent
from freelancer_agent.domain.dispositions import Disposition
from freelancer_agent.domain.money import from_minor
from freelancer_agent.domain.pricing_policy import ProjectType, apply_policy
from freelancer_agent.domain.selection import SkipReason
from freelancer_agent.domain.transitions import DraftStatus
from freelancer_agent.freelancer.mapping import pricing_context
from freelancer_agent.freelancer.schemas import Project
from freelancer_agent.store.repository import (
    AnalysisRecord,
    CardAnalysis,
    CardClient,
    CardSource,
    ClientRecord,
    DraftConflictError,
    DraftNotAwaitingError,
    NewBidDraft,
    ProjectNotDraftableError,
    Repository,
    RunKind,
    RunSummary,
    StoreError,
    UnstorableTextError,
)
from freelancer_agent.telegram.tokens import mint_token_set
from tests.e2e.test_store_guards import add_revision
from tests.fixtures.config_factory import make_config
from tests.fixtures.drafts import insert_open_draft
from tests.fixtures.freelancer_stub import project_json
from tests.fixtures.hourly_world import World, server, world
from tests.fixtures.postgres import as_role, insert_draft, reset_role

__all__ = ["server", "world"]

D = Decimal
Conn = psycopg.Connection[Any]
PRICING = make_config().pricing  # 25 USD per hour, 30 USD fixed, ratio 1.5
ACME = ClientRecord(77, "acme", "DE", D("4.90"), 23, True)
# Paths through the status machine, as in test_store_guards.
PATHS: dict[str, list[str]] = {
    "awaiting_approval": [],
    "approved": ["approved"],
    "submitting": ["approved", "submitting"],
    "submit_unknown": ["approved", "submitting", "submit_unknown"],
    "submitted": ["approved", "submitting", "submitted"],
    "failed": ["approved", "submitting", "failed"],
    "rejected": ["rejected"],
    "expired": ["expired"],
    "cancelled": ["cancelled"],
}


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
        prompt_versions="triage@2,value@1",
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


def wait_for_lock(admin: Conn) -> None:
    """Until the runner waits for something this transaction holds."""
    deadline = time.monotonic() + 15
    waiting = "SELECT 1 FROM pg_stat_activity WHERE usename = 'runner' AND wait_event_type = 'Lock'"
    while admin.execute(waiting).fetchone() is None:
        assert time.monotonic() < deadline, "the runner should wait"
        # The view is a snapshot, kept until the transaction ends or this.
        admin.execute("SELECT pg_stat_clear_snapshot()")
        time.sleep(0.02)


def written_rows(db: Conn) -> tuple[Any, ...]:
    return one(
        db,
        "SELECT (SELECT count(*) FROM project_analyses), (SELECT count(*) FROM drafts),"
        " (SELECT count(*) FROM draft_revisions),"
        " (SELECT count(*) FROM audit_log WHERE event = 'draft_created')",
    )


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

    def test_budgets_in_small_unit_currencies_are_stored(self, repo: Repository, db: Conn) -> None:
        # About 1600 USD in IDR: far above the bid price cap, still a valid project
        # that must be stored so it can be skipped and deduplicated.
        idr = project(
            currency={"code": "IDR", "exchange_rate": 0.000063},
            budget={"minimum": 15_000_000.0, "maximum": 25_000_000.0},
            bid_stats={"bid_count": 2, "bid_avg": 20_000_000.5},
        )
        repo.upsert_project(idr)
        assert one(
            db, "SELECT budget_max_minor, bid_avg_minor FROM projects WHERE id = 40810453"
        ) == (2_500_000_000, 2_000_000_050)

    def test_a_maximum_below_half_a_cent_is_stored_as_one_minor_unit(
        self, repo: Repository, db: Conn
    ) -> None:
        repo.upsert_project(project(budget={"minimum": 0.0, "maximum": 0.004}))
        assert one(db, "SELECT budget_max_minor FROM projects WHERE id = 40810453") == (1,)

    def test_a_refresh_updates_api_facts_but_keeps_the_runner_decision(
        self, repo: Repository, db: Conn
    ) -> None:
        repo.upsert_project(project())
        repo.set_disposition(40810453, Disposition.SKIPPED_FILTER, SkipReason.TOO_MANY_BIDS)
        (first_seen,) = one(db, "SELECT first_seen_at FROM projects WHERE id = 40810453")
        repo.upsert_project(project(bid_stats={"bid_count": 41, "bid_avg": 990.0}))
        assert one(
            db,
            "SELECT bid_count, disposition, skip_reason, first_seen_at FROM projects"
            " WHERE id = 40810453",
        ) == (41, "skipped_filter", "too_many_bids", first_seen)

    @pytest.mark.parametrize(
        "status", ["awaiting_approval", "approved", "submitting", "submit_unknown"]
    )
    def test_the_type_stays_what_an_open_draft_was_priced_for(
        self, repo: Repository, db: Conn, status: Any
    ) -> None:
        kind = "SELECT type FROM projects WHERE id = 7"
        hourly = project(id=7, type="hourly")
        insert_open_draft(db, 7, status)
        as_role(db, "fa_drafter")
        repo.upsert_project(hourly)
        assert one(db, kind) == ("fixed",)

    def test_the_type_is_refreshed_once_the_draft_is_done(self, repo: Repository, db: Conn) -> None:
        insert_open_draft(db, 7, "submitting")
        db.execute("UPDATE drafts SET status = 'submitted', submitted_remote_id = 1")
        as_role(db, "fa_drafter")
        repo.upsert_project(project(id=7, type="hourly"))
        assert one(db, "SELECT type FROM projects WHERE id = 7") == ("hourly",)

    def test_a_project_links_its_client_and_keeps_it_on_refresh(
        self, repo: Repository, db: Conn
    ) -> None:
        repo.upsert_project(project(), ACME)
        repo.upsert_project(project())
        assert one(db, "SELECT client_id FROM projects WHERE id = 40810453") == (77,)
        repo.upsert_project(project(), ClientRecord(77, "acme", "DE", D("4.95"), 24, True))
        assert one(db, "SELECT rating, review_count FROM clients WHERE id = 77") == (
            D("4.95"),
            24,
        )

    def test_a_refetch_never_undoes_a_purge_or_an_erasure(self, repo: Repository, db: Conn) -> None:
        repo.upsert_project(project(), ACME)
        reset_role(db)  # the retention job runs as fa_maintenance
        as_role(db, "fa_maintenance")
        db.execute(
            "UPDATE projects SET title = NULL, description = NULL, client_id = NULL,"
            " purged_at = now() WHERE id = 40810453"
        )
        db.execute("DELETE FROM clients WHERE id = 77")
        reset_role(db)
        as_role(db, "fa_drafter")
        repo.upsert_project(project(), ACME)
        assert one(
            db, "SELECT title, description, client_id FROM projects WHERE id = 40810453"
        ) == (None, None, None)
        assert one(db, "SELECT count(*) FROM clients") == (0,)

    def test_a_database_error_carries_no_client_text_and_spares_the_run(
        self, repo: Repository, db: Conn
    ) -> None:
        # A lower case country breaks the clients CHECK; psycopg's own message
        # would quote the whole row, including the client's name.
        with pytest.raises(StoreError) as caught:
            repo.upsert_project(project(), ClientRecord(77, "acme-private", "de", None, None, None))
        error = caught.value
        assert (error.error_class, error.sqlstate, error.constraint, error.table) == (
            "CheckViolation",
            "23514",
            "clients_country_check",
            "clients",
        )
        assert "acme" not in str(error)
        # Dropped, not only hidden: nothing reachable still quotes the row.
        assert error.__cause__ is None
        assert error.__context__ is None
        # The failed statement rolled back only its own savepoint.
        repo.upsert_project(project())
        assert repo.dispositions([40810453]) == {40810453: Disposition.NEW}

    def test_text_postgres_cannot_hold_is_cleaned_before_storing(
        self, repo: Repository, db: Conn
    ) -> None:
        nul = chr(0)
        lone_surrogate = chr(0xD800)
        repo.upsert_project(
            project(title=f"Scraper{nul} job", description=f"Needs {lone_surrogate} care"),
            ClientRecord(77, f"ac{nul}me", "DE", None, None, None),
        )
        assert one(
            db,
            "SELECT p.title, p.description, c.username FROM projects p"
            " JOIN clients c ON c.id = p.client_id WHERE p.id = 40810453",
        ) == ("Scraper job", f"Needs {chr(0xFFFD)} care", "acme")

    def test_a_budget_no_column_can_hold_is_a_store_error(self, repo: Repository) -> None:
        with pytest.raises(StoreError) as caught:
            repo.upsert_project(project(budget={"minimum": 1.0, "maximum": 1e20}))
        assert caught.value.error_class == "amount_out_of_range"
        assert repo.dispositions([40810453]) == {}

    def test_a_submit_time_no_datetime_can_hold_is_a_store_error(self, repo: Repository) -> None:
        with pytest.raises(StoreError) as caught:
            repo.upsert_project(project(time_submitted=10**15))
        assert caught.value.error_class == "time_out_of_range"
        assert caught.value.__context__ is None

    def test_a_dropped_connection_names_its_known_cause(self, migrated_database: Any) -> None:
        connection = psycopg.connect(migrated_database.superuser_url, autocommit=True)
        connection.close()
        with pytest.raises(StoreError) as caught:
            Repository(connection).runtime_state()
        assert caught.value.error_class == "OperationalError"
        assert caught.value.detail == "the connection is closed"
        assert caught.value.__context__ is None

    def test_a_skip_reason_needs_a_skipped_disposition(self, repo: Repository) -> None:
        repo.upsert_project(project())
        with pytest.raises(ValueError, match="skip reason"):
            repo.set_disposition(40810453, Disposition.CLOSED, SkipReason.LANGUAGE)
        repo.set_disposition(40810453, Disposition.SKIPPED_LOW_FIT)
        assert repo.dispositions([40810453]) == {40810453: Disposition.SKIPPED_LOW_FIT}

    def test_only_known_projects_have_a_disposition(self, repo: Repository) -> None:
        repo.upsert_project(project())
        assert repo.dispositions([40810453, 1]) == {40810453: Disposition.NEW}
        assert repo.dispositions([]) == {}

    def test_an_unknown_project_cannot_get_a_disposition(self, repo: Repository) -> None:
        with pytest.raises(LookupError, match="not stored"):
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

    def test_a_second_draft_for_a_drafted_project_writes_nothing(
        self, repo: Repository, db: Conn
    ) -> None:
        stored = project()
        repo.upsert_project(stored)
        repo.create_bid_draft(bid_draft(stored))
        with pytest.raises(ProjectNotDraftableError):
            repo.create_bid_draft(bid_draft(stored))
        assert written_rows(db) == (1, 1, 1, 1)

    def test_a_decision_made_since_selection_is_never_overwritten(
        self, repo: Repository, db: Conn
    ) -> None:
        stored = project()
        repo.upsert_project(stored)
        repo.set_disposition(stored.id, Disposition.BID_EXISTS)
        with pytest.raises(ProjectNotDraftableError):
            repo.create_bid_draft(bid_draft(stored))
        assert repo.dispositions([stored.id]) == {stored.id: Disposition.BID_EXISTS}
        assert written_rows(db) == (0, 0, 0, 0)

    def test_a_project_rejected_while_its_draft_was_written_gets_none(self, world: World) -> None:
        """The insert waits for the tap on a laptop draft, and must then see the outcome."""
        stored = project()
        with psycopg.connect(world.runner_url.get_secret_value(), autocommit=True) as db:
            repo = Repository(db)
            repo.upsert_project(stored)
            with world.admin.transaction():
                add_revision(world.admin, insert_draft(world.admin, stored.id, source="mcp"))
            with ThreadPoolExecutor(1) as pool:
                with world.admin.transaction():
                    world.admin.execute("UPDATE drafts SET status = 'rejected'")
                    created = pool.submit(repo.create_bid_draft, bid_draft(stored))
                    wait_for_lock(world.admin)
                with pytest.raises(ProjectNotDraftableError, match="rejected"):
                    created.result()
            assert world.admin.execute("SELECT status FROM drafts").fetchall() == [("rejected",)]
            assert repo.dispositions([stored.id]) == {stored.id: Disposition.NEW}

    def test_a_draft_in_another_currency_than_the_project_is_refused(
        self, repo: Repository, db: Conn
    ) -> None:
        stored = project()
        repo.upsert_project(stored)
        # The project was refreshed into USD after the INR price was computed.
        repo.upsert_project(project(currency={"code": "USD", "exchange_rate": 1}))
        with pytest.raises(ProjectNotDraftableError):
            repo.create_bid_draft(bid_draft(stored))
        assert repo.dispositions([stored.id]) == {stored.id: Disposition.NEW}
        assert written_rows(db) == (0, 0, 0, 0)

    @pytest.mark.parametrize("bad", [chr(0), chr(0xDC00)])
    def test_model_output_postgres_cannot_hold_is_refused_before_writing(
        self, repo: Repository, db: Conn, bad: str
    ) -> None:
        stored = project()
        repo.upsert_project(stored)
        with pytest.raises(UnstorableTextError, match="text contains"):
            repo.create_bid_draft(bid_draft(stored, text=f"Hello{bad} there"))
        flagged = replace(bid_draft(stored), analysis=replace(analysis(), red_flags=(f"odd{bad}",)))
        with pytest.raises(UnstorableTextError, match="red_flags contains"):
            repo.create_bid_draft(flagged)
        assert repo.dispositions([stored.id]) == {stored.id: Disposition.NEW}
        assert written_rows(db) == (0, 0, 0, 0)

    def test_a_purged_project_is_never_drafted(self, repo: Repository, db: Conn) -> None:
        stored = project()
        repo.upsert_project(stored)
        reset_role(db)
        as_role(db, "fa_maintenance")
        db.execute(
            "UPDATE projects SET title = NULL, purged_at = now() WHERE id = %s", (stored.id,)
        )
        reset_role(db)
        as_role(db, "fa_drafter")
        with pytest.raises(ProjectNotDraftableError):
            repo.create_bid_draft(bid_draft(stored))
        assert written_rows(db) == (0, 0, 0, 0)

    def test_a_live_draft_from_the_laptop_blocks_a_runner_draft(
        self, repo: Repository, db: Conn
    ) -> None:
        stored = project()
        repo.upsert_project(stored)
        reset_role(db)
        insert_draft(db, stored.id, source="mcp")  # MCP drafts leave the disposition new
        as_role(db, "fa_drafter")
        with pytest.raises(DraftConflictError) as caught:
            repo.create_bid_draft(bid_draft(stored))
        assert type(caught.value) is DraftConflictError
        assert repo.dispositions([stored.id]) == {stored.id: Disposition.NEW}
        assert one(db, "SELECT count(*) FROM project_analyses") == (0,)

    def test_a_draft_needs_a_positive_lifetime(self) -> None:
        stored = project()
        with pytest.raises(ValueError, match="ttl"):
            NewBidDraft(
                project_id=stored.id,
                project_type=ProjectType.FIXED,
                analysis=analysis(),
                policy=bid_draft(stored).policy,
                period_days=5,
                text="text",
                injection_flag=False,
                ttl=timedelta(0),
                trace_id="trace-1",
            )

    def test_pending_drafts_are_exactly_those_that_may_spend_a_bid(
        self, repo: Repository, db: Conn
    ) -> None:
        drafts: dict[str, str] = {}
        for offset, status in enumerate(PATHS):
            stored = project(id=40810453 + offset)
            repo.upsert_project(stored)
            drafts[status] = repo.create_bid_draft(bid_draft(stored)).draft_id
        reset_role(db)
        for status, draft_id in drafts.items():
            content_hash = one(
                db, "SELECT content_hash FROM draft_revisions WHERE draft_id = %s", (draft_id,)
            )[0]
            if PATHS[status][:1] == ["approved"]:
                db.execute(
                    "INSERT INTO approvals (draft_id, rev, content_hash, telegram_user_id,"
                    " telegram_update_id, github_run_id) VALUES (%s, 1, %s, 1, 1, 1)",
                    (draft_id, content_hash),
                )
            for step in PATHS[status]:
                db.execute("UPDATE drafts SET status = %s WHERE id = %s", (step, draft_id))
        as_role(db, "fa_drafter")
        # awaiting_approval, approved, submitting and submit_unknown; not submitted,
        # failed, rejected, expired or cancelled.
        assert repo.drafts_pending() == 4

    def test_the_daily_count_includes_drafts_from_the_given_moment(
        self, repo: Repository, db: Conn
    ) -> None:
        stored = project()
        repo.upsert_project(stored)
        repo.create_bid_draft(bid_draft(stored))
        (now,) = one(db, "SELECT now()")
        assert repo.drafts_created_since(now) == 1
        assert repo.drafts_created_since(now + timedelta(microseconds=1)) == 0
        with pytest.raises(ValueError, match="timezone"):
            repo.drafts_created_since(now.replace(tzinfo=None))


def hashes(fill: str = "a") -> dict[str, str]:
    return {
        action: format(index, "x") + fill * 63
        for index, action in enumerate(("approve", "edit_price", "edit_text", "reject"))
    }


def tokens_of(db: Conn, draft_id: str) -> list[tuple[Any, ...]]:
    return db.execute(
        "SELECT token_hash, action, rev, content_hash, used_at IS NOT NULL FROM approval_tokens"
        " WHERE draft_id = %s ORDER BY created_at, action",
        (draft_id,),
    ).fetchall()


SENT: LiteralString = "SELECT telegram_chat_id, telegram_message_id FROM drafts WHERE id = %s"


def set_status(db: Conn, draft_id: str, status: str) -> None:
    reset_role(db)
    db.execute("UPDATE drafts SET status = %s WHERE id = %s", (status, draft_id))
    as_role(db, "fa_drafter")


class TestCards:
    def test_a_card_source_has_the_current_revision_project_client_and_analysis(
        self, repo: Repository
    ) -> None:
        stored = project()
        repo.upsert_project(stored, ACME)
        flags = ("vague scope", "injection: price_directive")
        new = replace(
            bid_draft(stored),
            analysis=replace(analysis(), red_flags=flags, price_rationale="Fair for 2 hours."),
        )
        created = repo.create_bid_draft(new)
        source = repo.card_source(created.draft_id)
        assert source == CardSource(
            draft_id=created.draft_id,
            status=DraftStatus.AWAITING_APPROVAL,
            rev=1,
            content_hash=created.content_hash,
            text="I can build this scraper.",
            amount_minor=900000,
            currency="INR",
            period_days=5,
            floor_minor=467990,
            ceiling_minor=1875000,
            source="runner",
            adjusted=False,
            injection_flag=False,
            telegram_message_id=None,
            project_id=stored.id,
            title=stored.title,
            project_type=ProjectType.FIXED,
            budget_min_minor=150000,
            budget_max_minor=1250000,
            bid_count=3,
            project_currency="INR",
            bid_avg_minor=105000,
            client=CardClient("acme", "DE", D("4.90"), 23, True),
            analysis=CardAnalysis(82, 600000, 900000, D(2), D(4), flags, "Fair for 2 hours."),
        )

    def test_an_analysis_the_laptop_adds_later_never_reaches_the_card(
        self, repo: Repository, db: Conn
    ) -> None:
        stored = project()
        repo.upsert_project(stored)
        created = repo.create_bid_draft(bid_draft(stored))
        before = repo.card_source(created.draft_id)
        reset_role(db)
        as_role(db, "fa_mcp")
        db.execute(
            "INSERT INTO project_analyses (project_id, fit_score, skill_overlap,"
            " worth_low_minor, worth_high_minor, red_flags, prompt_versions, trace_id)"
            " VALUES (%s, 100, 1, 9000000, 9900000, '{}', 'forged', 'forged')",
            (stored.id,),
        )
        reset_role(db)
        as_role(db, "fa_drafter")
        assert one(
            db, "SELECT analysis_id::text FROM drafts WHERE id = %s", (created.draft_id,)
        ) == (created.analysis_id,)
        assert before is not None
        assert repo.card_source(created.draft_id) == before

    def test_a_card_without_client_or_analysis_still_reads(
        self, repo: Repository, db: Conn
    ) -> None:
        stored = project()
        repo.upsert_project(stored)
        reset_role(db)
        draft_id = insert_draft(db, stored.id, source="mcp")
        db.execute(
            "INSERT INTO draft_revisions (draft_id, rev, amount_minor, currency, period_days,"
            " text, content_hash, author, floor_minor, ceiling_minor, exchange_rate)"
            " VALUES (%s, 1, 900000, 'INR', 5, 'From the laptop.', %s, 'mcp', 280800,"
            " 1875000, 0.010684)",
            (draft_id, "c" * 64),
        )
        as_role(db, "fa_drafter")
        source = repo.card_source(draft_id)
        assert source is not None
        assert (source.text, source.client, source.analysis) == ("From the laptop.", None, None)

    def test_a_policy_adjusted_price_says_so(self, repo: Repository) -> None:
        stored = project()
        repo.upsert_project(stored)
        ctx = pricing_context(stored)
        low = replace(bid_draft(stored), policy=apply_policy(D(10), ctx, PRICING, D(2)))
        created = repo.create_bid_draft(low)
        source = repo.card_source(created.draft_id)
        assert source is not None
        assert (source.adjusted, source.amount_minor) == (True, 467990)

    def test_no_card_for_a_purged_project_or_an_unknown_draft(
        self, repo: Repository, db: Conn
    ) -> None:
        stored = project()
        repo.upsert_project(stored)
        created = repo.create_bid_draft(bid_draft(stored))
        assert repo.card_source("01900000-0000-7000-8000-000000000000") is None
        reset_role(db)
        as_role(db, "fa_maintenance")
        db.execute(
            "UPDATE projects SET title = NULL, purged_at = now() WHERE id = %s", (stored.id,)
        )
        reset_role(db)
        as_role(db, "fa_drafter")
        assert repo.card_source(created.draft_id) is None

    def test_a_token_set_is_stored_as_hashes_bound_to_the_revision(
        self, repo: Repository, db: Conn
    ) -> None:
        stored = project()
        repo.upsert_project(stored)
        created = repo.create_bid_draft(bid_draft(stored))
        expires = repo.replace_card_tokens(
            created.draft_id, 1, created.content_hash, hashes().items()
        )
        (draft_expiry,) = one(
            db, "SELECT expires_at FROM drafts WHERE id = %s", (created.draft_id,)
        )
        assert expires == draft_expiry
        rows = tokens_of(db, created.draft_id)
        assert sorted((row[1], row[0]) for row in rows) == sorted(
            (action, digest) for action, digest in hashes().items()
        )
        assert {(row[2], row[3], row[4]) for row in rows} == {(1, created.content_hash, False)}
        assert one(
            db,
            "SELECT details->'actions' FROM audit_log WHERE draft_id = %s"
            " AND event = 'card_tokens_minted'",
            (created.draft_id,),
        ) == (["approve", "edit_price", "edit_text", "reject"],)

    def test_a_fresh_set_invalidates_the_previous_one(self, repo: Repository, db: Conn) -> None:
        stored = project()
        repo.upsert_project(stored)
        created = repo.create_bid_draft(bid_draft(stored))
        repo.replace_card_tokens(created.draft_id, 1, created.content_hash, hashes("a").items())
        repo.replace_card_tokens(created.draft_id, 1, created.content_hash, hashes("b").items())
        usable = {row[0] for row in tokens_of(db, created.draft_id) if not row[4]}
        assert usable == set(hashes("b").values())

    @pytest.mark.parametrize("status", ["rejected", "expired", "cancelled"])
    def test_no_tokens_for_a_draft_that_stopped_waiting(
        self, repo: Repository, db: Conn, status: str
    ) -> None:
        stored = project()
        repo.upsert_project(stored)
        created = repo.create_bid_draft(bid_draft(stored))
        repo.replace_card_tokens(created.draft_id, 1, created.content_hash, hashes("a").items())
        set_status(db, created.draft_id, status)
        with pytest.raises(DraftNotAwaitingError):
            repo.replace_card_tokens(created.draft_id, 1, created.content_hash, hashes("b").items())
        # Nothing changed: the old set is untouched and no new one was written.
        assert [row[4] for row in tokens_of(db, created.draft_id)] == [False] * 4

    def test_no_tokens_for_a_stale_revision_or_a_past_expiry(
        self, repo: Repository, db: Conn
    ) -> None:
        stored = project()
        repo.upsert_project(stored)
        created = repo.create_bid_draft(bid_draft(stored))
        with pytest.raises(DraftNotAwaitingError):
            repo.replace_card_tokens(created.draft_id, 2, created.content_hash, hashes().items())
        reset_role(db)
        db.execute(
            "UPDATE drafts SET expires_at = now() - interval '1 second' WHERE id = %s",
            (created.draft_id,),
        )
        as_role(db, "fa_drafter")
        with pytest.raises(DraftNotAwaitingError):
            repo.replace_card_tokens(created.draft_id, 1, created.content_hash, hashes().items())
        assert tokens_of(db, created.draft_id) == []

    def test_tokens_for_content_the_revision_does_not_have_are_refused(
        self, repo: Repository, db: Conn
    ) -> None:
        stored = project()
        repo.upsert_project(stored)
        created = repo.create_bid_draft(bid_draft(stored))
        with pytest.raises(StoreError) as caught:
            repo.replace_card_tokens(created.draft_id, 1, "f" * 64, hashes().items())
        assert caught.value.sqlstate == "23503"  # the (draft, rev, hash) foreign key
        assert tokens_of(db, created.draft_id) == []

    def test_expiry_is_checked_on_the_wall_clock(self, repo: Repository, db: Conn) -> None:
        stored = project()
        repo.upsert_project(stored)
        created = repo.create_bid_draft(bid_draft(stored))
        reset_role(db)
        db.execute(
            "UPDATE drafts SET expires_at = clock_timestamp() + interval '200 milliseconds'"
            " WHERE id = %s",
            (created.draft_id,),
        )
        db.execute("SELECT pg_sleep(0.3)")  # same transaction: now() has not moved
        as_role(db, "fa_drafter")
        with pytest.raises(DraftNotAwaitingError):
            repo.replace_card_tokens(created.draft_id, 1, created.content_hash, hashes().items())
        assert repo.record_card_message(created.draft_id, 1, 424242, 9001, ()) is False

    def test_a_minted_set_is_what_the_store_takes(self, repo: Repository, db: Conn) -> None:
        stored = project()
        repo.upsert_project(stored)
        created = repo.create_bid_draft(bid_draft(stored))
        tokens = mint_token_set()
        repo.replace_card_tokens(created.draft_id, 1, created.content_hash, tokens.hashes.items())
        assert {row[0] for row in tokens_of(db, created.draft_id)} == set(tokens.hashes.values())

    def test_decide_reads_cards_and_mints_tokens_as_the_approver(
        self, repo: Repository, db: Conn
    ) -> None:
        stored = project()
        repo.upsert_project(stored, ACME)
        created = repo.create_bid_draft(bid_draft(stored))
        drafter_view = repo.card_source(created.draft_id)
        reset_role(db)
        as_role(db, "fa_approver")
        assert repo.card_source(created.draft_id) == drafter_view
        repo.replace_card_tokens(created.draft_id, 1, created.content_hash, hashes().items())
        assert len(tokens_of(db, created.draft_id)) == len(hashes())
        with pytest.raises(StoreError) as caught:
            repo.record_card_message(created.draft_id, 1, 424242, 9001, hashes().values())
        assert caught.value.sqlstate == "42501"  # the runner alone records new messages

    @pytest.mark.parametrize(
        ("bad", "reason"),
        [
            ([], "at least one action"),
            ([("approve", "A" * 64)], "SHA 256 hex"),
            ([("approve", "a" * 64), ("reject", "a" * 64)], "distinct"),
            ([("approve", "a" * 64), ("approve", "b" * 64)], "one token"),
            ([("pause", "a" * 64)], "actions are"),
            ([("x y", "a" * 64)], "actions are"),
        ],
    )
    def test_malformed_token_sets_are_refused_before_writing(
        self, repo: Repository, bad: list[tuple[str, str]], reason: str
    ) -> None:
        with pytest.raises(ValueError, match=reason):
            repo.replace_card_tokens("01900000-0000-7000-8000-000000000000", 1, "a" * 64, bad)

    def test_a_refused_card_cancels_only_a_draft_still_waiting_on_that_revision(
        self, repo: Repository, db: Conn
    ) -> None:
        stored = project()
        repo.upsert_project(stored)
        created = repo.create_bid_draft(bid_draft(stored))
        assert repo.refuse_card(created.draft_id, 2, "render") is False
        assert repo.refuse_card(created.draft_id, 1, "render") is True
        assert repo.refuse_card(created.draft_id, 1, "render") is False
        assert one(db, "SELECT status FROM drafts WHERE id = %s", (created.draft_id,)) == (
            "cancelled",
        )
        assert one(
            db,
            "SELECT count(*) FROM audit_log WHERE draft_id = %s AND event = 'card_refused'",
            (created.draft_id,),
        ) == (1,)
        with pytest.raises(ValueError, match="not free text"):
            repo.refuse_card(created.draft_id, 1, "not a code")

    def test_minting_forgets_the_shown_message_under_the_same_guard(
        self, repo: Repository, db: Conn
    ) -> None:
        stored = project()
        repo.upsert_project(stored)
        created = repo.create_bid_draft(bid_draft(stored))
        assert repo.record_card_message(created.draft_id, 1, 424242, 9001, ())
        repo.replace_card_tokens(created.draft_id, 1, created.content_hash, hashes("b").items())
        assert one(db, SENT, (created.draft_id,)) == (424242, None)
        set_status(db, created.draft_id, "rejected")
        with pytest.raises(DraftNotAwaitingError):
            repo.replace_card_tokens(created.draft_id, 1, created.content_hash, hashes("c").items())

    def test_the_sent_message_is_recorded_only_for_the_waiting_revision(
        self, repo: Repository, db: Conn
    ) -> None:
        stored = project()
        repo.upsert_project(stored)
        created = repo.create_bid_draft(bid_draft(stored))
        assert repo.record_card_message(created.draft_id, 2, 424242, 9001, ()) is False
        assert repo.record_card_message(created.draft_id, 1, 424242, 9001, ()) is True
        assert one(
            db,
            "SELECT telegram_chat_id, telegram_message_id FROM drafts WHERE id = %s",
            (created.draft_id,),
        ) == (424242, 9001)
        unknown = "01900000-0000-7000-8000-000000000000"
        assert repo.record_card_message(unknown, 1, 424242, 9003, ()) is False
        set_status(db, created.draft_id, "rejected")
        assert repo.record_card_message(created.draft_id, 1, 424242, 9002, ()) is False
        with pytest.raises(ValueError, match="positive"):
            repo.record_card_message(created.draft_id, 1, 424242, 0, ())


class TestAuditAndRuns:
    def test_only_the_runners_own_recent_events_about_no_draft_count(
        self, repo: Repository, db: Conn
    ) -> None:
        now = datetime.now(UTC)
        earlier, later = now - timedelta(hours=1), now + timedelta(hours=1)
        reset_role(db)
        as_role(db, "fa_mcp")  # The laptop must not be able to silence the runner.
        db.execute("INSERT INTO audit_log (event) VALUES ('told')")
        reset_role(db)
        as_role(db, "fa_drafter")
        stored = project()
        repo.upsert_project(stored)
        repo.record_audit("told", draft_id=repo.create_bid_draft(bid_draft(stored)).draft_id)
        assert not repo.recorded_since("told", earlier, {})
        repo.record_audit("told", details={"day": "2026-12-23", "n": 1})
        assert repo.recorded_since("told", earlier, {"day": "2026-12-23"})
        assert not repo.recorded_since("told", earlier, {"day": "2026-12-24"})
        assert not repo.recorded_since("told", later, {})
        assert not repo.recorded_since("other", earlier, {})
        with pytest.raises(ValueError, match="since"):
            repo.recorded_since("told", now.replace(tzinfo=None), {})

    def test_audit_details_refuse_free_text(self, repo: Repository, db: Conn) -> None:
        with pytest.raises(ValueError, match="free text"):
            repo.record_audit("note", details={"title": "Python scraper for product pages"})
        with pytest.raises(ValueError, match="dict"):
            repo.record_audit("note", details={"nested": {"a": 1}})
        with pytest.raises(ValueError, match="event"):
            repo.record_audit("client said hello")
        with pytest.raises(ValueError, match="trace_id"):
            repo.record_audit("note", trace_id="free text trace")
        repo.record_audit("note", details={"hash": "ab" * 32, "amounts": [1, 2], "ok": True})
        assert one(db, "SELECT count(*) FROM audit_log WHERE event = 'note'") == (1,)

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
        summary = RunSummary("ok", False, 20, 8, 1, 1500, "store:23514")
        repo.finish_run(run_id, summary)
        assert one(
            db,
            "SELECT kind, github_run_id, outcome, projects_seen, drafts_created, error,"
            " finished_at IS NOT NULL FROM runs WHERE id = %s",
            (run_id,),
        ) == ("hourly", 42, "ok", 20, 1, "store:23514", True)
        with pytest.raises(LookupError, match="already finished"):
            repo.finish_run(run_id, summary)

    @pytest.mark.parametrize("error", ["", "Failing row contains (acme)", "x" * 129])
    def test_a_run_error_must_be_a_code(self, error: str) -> None:
        with pytest.raises(ValueError, match="free text"):
            RunSummary("failed", False, 0, 0, 0, 0, error)
