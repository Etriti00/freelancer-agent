"""Bid allowance and discovery end to end: real client over HTTP, real database.

Covers spec 4.5 steps 3 to 5: what counts as a spent bid, which projects are
dropped before any model call and how that is stored, and when the watermark may
move (journeys 25 and 27).
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pydantic import SecretStr

from freelancer_agent.config import AppConfig
from freelancer_agent.domain.dispositions import Disposition
from freelancer_agent.freelancer.client import FreelancerApiError, FreelancerClient
from freelancer_agent.pipeline.discover import (
    AllowanceUnknownError,
    BidAllowance,
    Discovery,
    SystemicFaultError,
    bid_allowance,
    discover,
)
from freelancer_agent.store.repository import Repository, StoreError
from tests.fixtures.config_factory import make_config
from tests.fixtures.freelancer_stub import (
    Reply,
    StubFreelancer,
    bid_json,
    project_json,
    self_json,
)
from tests.fixtures.llm_service import Conn

SEARCH = "projects/0.1/projects/active/"
SELF = "users/0.1/self/"
BIDS = "projects/0.1/bids/"
NOW = datetime(2026, 11, 10, 12, 0, tzinfo=UTC)
CONFIG = make_config()
NO_BIDS: frozenset[int] = frozenset()


def ago(**delta: float) -> int:
    return int((NOW - timedelta(**delta)).timestamp())


def item(project_id: int, *, minutes: float = 10, **changes: Any) -> dict[str, Any]:
    return project_json(id=project_id, time_submitted=ago(minutes=minutes), **changes)


def page(*projects: dict[str, Any]) -> Reply:
    result = {"projects": list(projects), "total_count": len(projects)}
    return Reply(body={"status": "success", "result": result})


def bid(project_id: int, *, days: float, retracted: bool = False) -> dict[str, Any]:
    return bid_json(project_id, retracted=retracted) | {"time_submitted": ago(days=days)}


@pytest.fixture
def client(freelancer_stub: StubFreelancer) -> Iterator[FreelancerClient]:
    with FreelancerClient(
        freelancer_stub.base_url, SecretStr("test-token"), sleep=lambda _: None
    ) as reader:
        yield reader


def run(
    client: FreelancerClient,
    repo: Repository,
    config: AppConfig = CONFIG,
    already_bid: frozenset[int] = NO_BIDS,
) -> Discovery:
    return discover(client, repo, config, already_bid, NOW)


def ids(found: Discovery) -> list[int]:
    return [project.id for project in found.candidates]


def stored(db: Conn) -> dict[int, tuple[str, str | None]]:
    rows = db.execute("SELECT id, disposition, skip_reason FROM projects").fetchall()
    return {row[0]: (row[1], row[2]) for row in rows}


def offsets(stub: StubFreelancer) -> list[tuple[str, str]]:
    queries = [dict(request.query) for request in stub.requests if request.path == SEARCH]
    return [(query["offset"], query["limit"]) for query in queries]


class TestAllowance:
    def test_recent_bids_are_spent_even_when_retracted_and_old_ones_are_not(
        self, client: FreelancerClient, freelancer_stub: StubFreelancer
    ) -> None:
        freelancer_stub.success(SELF, self_json())
        bids = [bid(1, days=1), bid(2, days=31, retracted=True), bid(3, days=33)]
        freelancer_stub.success(BIDS, {"bids": bids})
        # A retracted bid frees the project, but may well have cost a bid.
        expected = BidAllowance(remaining=4, already_bid=frozenset({1, 3}))
        assert bid_allowance(client, CONFIG, NOW) == expected

    def test_the_lower_of_the_live_and_the_configured_limit_wins(
        self, client: FreelancerClient, freelancer_stub: StubFreelancer
    ) -> None:
        freelancer_stub.success(SELF, self_json())  # live limit 6
        freelancer_stub.success(BIDS, {"bids": []})
        low = make_config(caps={"bid_allowance": 3, "max_drafts_per_day": 2})
        high = make_config(caps={"bid_allowance": 50})
        assert bid_allowance(client, low, NOW).remaining == 3
        assert bid_allowance(client, high, NOW).remaining == 6

    def test_more_bids_than_the_limit_leave_none(
        self, client: FreelancerClient, freelancer_stub: StubFreelancer
    ) -> None:
        freelancer_stub.success(SELF, self_json())
        freelancer_stub.success(BIDS, {"bids": [bid(n, days=2) for n in range(1, 9)]})
        assert bid_allowance(client, CONFIG, NOW).remaining == 0

    def test_an_unknown_limit_or_a_failed_read_fails_closed(
        self, client: FreelancerClient, freelancer_stub: StubFreelancer
    ) -> None:
        freelancer_stub.success(SELF, self_json() | {"membership_package": None})
        with pytest.raises(AllowanceUnknownError):
            bid_allowance(client, CONFIG, NOW)
        freelancer_stub.success(SELF, self_json())
        freelancer_stub.reply(BIDS, Reply(status=500))
        with pytest.raises(FreelancerApiError):
            bid_allowance(client, CONFIG, NOW)


class TestFiltering:
    def test_a_matching_project_is_stored_and_kept_for_triage(
        self, client: FreelancerClient, freelancer_stub: StubFreelancer, repo: Repository, db: Conn
    ) -> None:
        freelancer_stub.reply(SEARCH, page(item(1)))
        found = run(client, repo)
        assert (ids(found), found.seen, dict(found.skipped)) == ([1], 1, {})
        assert stored(db) == {1: ("new", None)}
        query = freelancer_stub.requests[0].query
        assert [value for name, value in query if name == "jobs[]"] == ["13", "9", "500"]

    def test_a_post_that_asks_to_leave_the_platform_is_skipped(
        self, client: FreelancerClient, freelancer_stub: StubFreelancer, repo: Repository, db: Conn
    ) -> None:
        freelancer_stub.reply(
            SEARCH,
            page(
                item(1, description="Good rate, we pay outside of Freelancer."),
                item(2, title="Long job, let us continue off Freelancer"),
                item(3, description="Telegram bot. Message me on Telegram: @acme_dev1"),
                item(4, description="Send Slack alerts and email to ops@example.com"),
            ),
        )
        found = run(client, repo)
        assert ids(found) == [3, 4]
        assert dict(found.skipped) == {"off_platform": 2}
        assert stored(db)[1] == stored(db)[2] == ("skipped_filter", "off_platform")

    def test_filtered_projects_are_stored_with_their_reason(
        self, client: FreelancerClient, freelancer_stub: StubFreelancer, repo: Repository, db: Conn
    ) -> None:
        jpy = {"code": "JPY", "exchange_rate": 0.0067}
        freelancer_stub.reply(
            SEARCH,
            page(
                item(1, language="de"),
                item(2, currency=jpy),
                item(3, bid_stats={"bid_count": 41}),
                item(4, jobs=[{"id": 77, "name": "Logo Design"}]),
                item(5, budget={"minimum": 1, "maximum": 100}),
                item(6),
            ),
        )
        found = run(client, repo, already_bid=frozenset({6}))
        assert ids(found) == []
        assert stored(db) == {
            1: ("skipped_filter", "language"),
            2: ("skipped_filter", "unsupported_currency"),
            3: ("skipped_filter", "too_many_bids"),
            4: ("skipped_filter", "no_skill_overlap"),
            5: ("skipped_filter", "budget_below_min"),
            6: ("bid_exists", None),
        }
        assert sum(found.skipped.values()) == found.seen == 6
        assert found.skipped["already_bid"] == 1

    def test_a_decided_project_is_not_considered_again_and_an_undecided_one_is(
        self, client: FreelancerClient, freelancer_stub: StubFreelancer, repo: Repository, db: Conn
    ) -> None:
        freelancer_stub.reply(SEARCH, page(item(1), item(2), item(3)))
        assert ids(run(client, repo)) == [1, 2, 3]
        repo.set_disposition(1, Disposition.REJECTED)
        repo.set_disposition(2, Disposition.DRAFTED)
        again = run(client, repo)
        assert (ids(again), again.seen, dict(again.skipped)) == ([3], 3, {})
        assert stored(db)[1] == ("rejected", None)

    @pytest.mark.parametrize(
        "broken",
        [
            {"budget": {"minimum": 100}},
            {"budget": {"minimum": 900, "maximum": 100}},
            {"currency": {"code": "USD", "exchange_rate": 5000}},
            {"bid_stats": {"bid_count": 3, "bid_avg": 1e30}},
            {"jobs": [{"id": 13, "name": "Python"}, {"id": 2**40, "name": "x"}]},
        ],
        ids=[
            "no maximum",
            "inverted budget",
            "absurd rate",
            "absurd average",
            "huge skill id",
        ],
    )
    def test_one_unusable_project_does_not_stop_the_others(
        self,
        client: FreelancerClient,
        freelancer_stub: StubFreelancer,
        repo: Repository,
        db: Conn,
        broken: dict[str, Any],
    ) -> None:
        freelancer_stub.reply(SEARCH, page(item(1, **broken), item(2)))
        found = run(client, repo)
        assert (ids(found), dict(found.skipped)) == ([2], {"unusable": 1})
        assert stored(db) == {2: ("new", None)}

    def test_an_entry_the_schema_refuses_is_counted_apart_and_hides_no_other(
        self, client: FreelancerClient, freelancer_stub: StubFreelancer, repo: Repository, db: Conn
    ) -> None:
        odd = [item(1, type="contest"), item(2, budget={"maximum": 100})]
        freelancer_stub.reply(SEARCH, page(*odd, item(3), item(4)))
        found = run(client, repo)
        assert (ids(found), found.seen, found.rejected) == ([3, 4], 2, 2)
        assert dict(found.skipped) == {}
        assert stored(db) == {3: ("new", None), 4: ("new", None)}

    def test_a_row_the_database_refuses_leaves_its_code(
        self, client: FreelancerClient, freelancer_stub: StubFreelancer, repo: Repository
    ) -> None:
        huge = [{"id": 13, "name": "Python"}, {"id": 2**40, "name": "x"}]
        freelancer_stub.reply(SEARCH, page(item(1, jobs=huge), item(2)))
        found = run(client, repo)
        assert [code.split(":")[0] for code in found.faults] == ["22003"]

    def test_a_schema_that_refuses_most_projects_fails_the_run(
        self, client: FreelancerClient, freelancer_stub: StubFreelancer, repo: Repository, db: Conn
    ) -> None:
        freelancer_stub.reply(SEARCH, page(item(1), item(2), item(3)))
        db.execute("RESET ROLE")
        db.execute("ALTER TABLE projects ADD CONSTRAINT projects_no CHECK (status = 'x')")
        db.execute("SET LOCAL ROLE fa_drafter")
        with pytest.raises(SystemicFaultError, match="23514:projects_no"):
            run(client, repo)

    def test_an_api_change_that_breaks_most_projects_fails_the_run(
        self, client: FreelancerClient, freelancer_stub: StubFreelancer, repo: Repository
    ) -> None:
        odd = [item(n, type="contest") for n in (1, 2, 3)]
        freelancer_stub.reply(SEARCH, page(*odd, item(4)))
        with pytest.raises(SystemicFaultError, match="schema"):
            run(client, repo)

    def test_api_and_database_refusals_count_together(
        self, client: FreelancerClient, freelancer_stub: StubFreelancer, repo: Repository
    ) -> None:
        huge = [{"id": 2**40, "name": "x"}]
        odd = [item(1, type="contest"), item(2, type="contest"), item(3, jobs=huge)]
        freelancer_stub.reply(SEARCH, page(*odd, item(4), item(5)))
        with pytest.raises(
            SystemicFaultError, match=r"3 projects refused, 2 usable \(22003.*schema"
        ):
            run(client, repo)

    @pytest.mark.parametrize(("usable", "fails"), [(2, True), (3, False)])
    def test_projects_older_than_the_window_do_not_hide_database_refusals(
        self,
        client: FreelancerClient,
        freelancer_stub: StubFreelancer,
        repo: Repository,
        usable: int,
        fails: bool,
    ) -> None:
        huge = [{"id": 2**40, "name": "x"}]
        refused = [item(n, jobs=huge) for n in (1, 2, 3)]
        good = [item(n) for n in range(4, 4 + usable)]
        older = [item(n, minutes=2000) for n in range(10, 30)]
        freelancer_stub.reply(SEARCH, page(*refused, *good, *older))
        if fails:
            with pytest.raises(SystemicFaultError, match="3 projects refused, 2 usable"):
                run(client, repo)
        else:
            assert len(ids(run(client, repo))) == usable

    def test_a_few_odd_entries_do_not_fail_a_quiet_window(
        self, client: FreelancerClient, freelancer_stub: StubFreelancer, repo: Repository
    ) -> None:
        odd = [item(n, type="contest") for n in (1, 2, 3)]
        older = [item(n, minutes=2000) for n in range(10, 30)]
        freelancer_stub.reply(SEARCH, page(*odd, item(4), *older))
        found = run(client, repo)
        assert (ids(found), found.rejected) == ([4], 3)

    def test_projects_decided_before_count_as_usable(
        self, client: FreelancerClient, freelancer_stub: StubFreelancer, repo: Repository
    ) -> None:
        decided = [item(n) for n in (1, 2, 3)]
        freelancer_stub.reply(SEARCH, page(*decided))
        run(client, repo)
        for project_id in (1, 2, 3):
            repo.set_disposition(project_id, Disposition.REJECTED)
        huge = [{"id": 2**40, "name": "x"}]
        refused = [item(n, jobs=huge) for n in (4, 5, 6)]
        freelancer_stub.reply(SEARCH, page(*decided, *refused, item(7)))
        found = run(client, repo)
        assert (ids(found), sum(found.faults.values())) == ([7], 3)

    def test_a_database_fault_is_not_mistaken_for_a_bad_project(
        self, client: FreelancerClient, freelancer_stub: StubFreelancer, repo: Repository, db: Conn
    ) -> None:
        freelancer_stub.reply(SEARCH, page(item(1)))
        db.execute("RESET ROLE")
        db.execute("REVOKE INSERT ON projects FROM fa_drafter")
        db.execute("SET LOCAL ROLE fa_drafter")
        with pytest.raises(StoreError, match="42501"):
            run(client, repo)


class TestWindow:
    def test_the_first_run_looks_back_a_day_and_later_ones_overlap_the_watermark(
        self, client: FreelancerClient, freelancer_stub: StubFreelancer, repo: Repository
    ) -> None:
        listing = [item(n, minutes=minutes) for n, minutes in enumerate((5, 70, 80, 1430, 1450), 1)]
        freelancer_stub.reply(SEARCH, page(*listing))
        assert ids(run(client, repo)) == [1, 2, 3, 4]
        repo.advance_watermark(NOW - timedelta(minutes=60))
        assert ids(run(client, repo)) == [1, 2]  # 60 minutes plus the 15 minute overlap

    def test_the_watermark_is_the_newest_project_but_never_in_the_future(
        self, client: FreelancerClient, freelancer_stub: StubFreelancer, repo: Repository
    ) -> None:
        freelancer_stub.reply(SEARCH, page(item(1, minutes=7), item(2, minutes=9)))
        assert run(client, repo).watermark == NOW - timedelta(minutes=7)
        freelancer_stub.reply(SEARCH, page(item(3, minutes=-600)))
        assert run(client, repo).watermark == NOW
        freelancer_stub.reply(SEARCH, page())
        assert run(client, repo).watermark is None

    def test_newest_first_results_are_read_only_to_the_start_of_the_window(
        self, client: FreelancerClient, freelancer_stub: StubFreelancer, repo: Repository
    ) -> None:
        first = [item(n, minutes=n) for n in range(1, 101)]
        # A project posted meanwhile shifts the pages: 99 and 100 come again.
        second = [*first[-2:], *(item(n, minutes=n * 20) for n in range(101, 199))]
        freelancer_stub.reply(SEARCH, page(*first), page(*second), page(item(999)))
        found = run(client, repo)
        assert offsets(freelancer_stub) == [("0", "100"), ("95", "100")]
        assert (found.seen, found.capped) == (100, False)

    def test_a_newest_first_fetch_cut_by_the_cap_still_moves_the_watermark(
        self, client: FreelancerClient, freelancer_stub: StubFreelancer, repo: Repository
    ) -> None:
        config = make_config(discovery={"max_projects_fetched": 100})
        freelancer_stub.reply(SEARCH, page(*(item(n, minutes=n) for n in range(1, 101))))
        first = run(client, repo, config)
        assert (first.capped, first.watermark) == (True, NOW - timedelta(minutes=1))
        assert first.watermark is not None
        repo.advance_watermark(first.watermark)
        again = run(client, repo, config)  # the window now starts 16 minutes ago
        assert (again.seen, again.capped) == (16, False)

    def test_a_project_leaving_the_listing_between_pages_hides_no_other(
        self, client: FreelancerClient, freelancer_stub: StubFreelancer, repo: Repository
    ) -> None:
        listing = [item(n, minutes=n) for n in range(1, 151)]
        after = listing[1:]  # the first one was awarded after page one was read
        freelancer_stub.reply(SEARCH, page(*listing[:100]), page(*after[95:195]))
        assert ids(run(client, repo)) == list(range(1, 151))

    def test_a_gap_between_pages_holds_the_watermark(
        self, client: FreelancerClient, freelancer_stub: StubFreelancer, repo: Repository
    ) -> None:
        listing = [item(n, minutes=n) for n in range(1, 151)]
        after = listing[6:]  # more left than the pages overlap, so 101 is never seen
        freelancer_stub.reply(SEARCH, page(*listing[:100]), page(*after[95:195]))
        found = run(client, repo)
        assert offsets(freelancer_stub) == [("0", "100"), ("95", "100")]
        assert (found.capped, found.watermark) == (False, None)

    def test_a_capped_fetch_within_the_overlap_is_capped_again(
        self, client: FreelancerClient, freelancer_stub: StubFreelancer, repo: Repository
    ) -> None:
        config = make_config(discovery={"max_projects_fetched": 10})
        freelancer_stub.reply(SEARCH, page(*(item(n, minutes=n) for n in range(1, 11))))
        first = run(client, repo, config)
        assert first.watermark is not None
        repo.advance_watermark(first.watermark)
        again = run(client, repo, config)
        assert (again.capped, again.watermark) == (True, first.watermark)

    def test_the_watermark_never_rests_on_an_unusable_project(
        self, client: FreelancerClient, freelancer_stub: StubFreelancer, repo: Repository
    ) -> None:
        huge = [{"id": 2**40, "name": "x"}]
        freelancer_stub.reply(SEARCH, page(item(1, minutes=1, jobs=huge), item(2, minutes=30)))
        assert run(client, repo).watermark == NOW - timedelta(minutes=30)

    def test_unordered_results_are_read_to_the_cap_and_hold_the_watermark(
        self, client: FreelancerClient, freelancer_stub: StubFreelancer, repo: Repository
    ) -> None:
        old = [item(n, minutes=3000 - n) for n in range(1, 101)]
        fresh = [item(n, minutes=5) for n in range(101, 151)]
        freelancer_stub.reply(SEARCH, page(*old), page(*old[95:], *fresh))
        config = make_config(discovery={"max_projects_fetched": 150})
        found = run(client, repo, config)
        assert offsets(freelancer_stub) == [("0", "100"), ("95", "55")]
        assert (found.seen, found.capped, found.watermark) == (50, True, None)

    def test_a_failed_page_fails_discovery(
        self, client: FreelancerClient, freelancer_stub: StubFreelancer, repo: Repository, db: Conn
    ) -> None:
        full = page(*(item(n, minutes=1) for n in range(1, 101)))
        freelancer_stub.reply(SEARCH, full, Reply(status=503))
        with pytest.raises(FreelancerApiError):
            run(client, repo)
        assert stored(db) == {}
