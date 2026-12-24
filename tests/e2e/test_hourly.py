"""The whole hourly run in dry run mode: real clients over HTTP against stub servers,
and the runner's own login on a real PostgreSQL where every step is committed.

Shows that whatever fails, no project is lost and no bid can be placed twice.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import LiteralString

import pytest

from freelancer_agent.runner.hourly import gate_closed
from freelancer_agent.store.connection import connect
from freelancer_agent.store.repository import CardSource, Repository
from freelancer_agent.telegram.render import TEST_NOTICE
from tests.e2e.test_pipeline_propose import TRIAGE, path, rating
from tests.fixtures.config_factory import make_config
from tests.fixtures.drafts import insert_open_draft
from tests.fixtures.freelancer_stub import Reply, bid_json, project_json, self_json
from tests.fixtures.hourly_world import BIDS, DOWN, SEARCH, SELF, Killed, World, server, world
from tests.fixtures.llm_stub import api_error
from tests.fixtures.telegram_stub import TelegramReply

__all__ = ["server", "world"]


class TestDryRun:
    def test_a_normal_run_shows_the_best_projects_with_buttons_that_do_nothing(
        self, world: World
    ) -> None:
        world.post(1, 2, 3)
        report = world.run()
        assert (report.outcome, dict(report.faults)) == ("ok", {})
        assert world.projects() == {1: "drafted", 2: "drafted", 3: "new"}
        assert world.last_run() == ("ok", None, 3, 3, 2, True)
        assert world.costs_match()
        cards = world.cards()
        assert len(cards) == 2
        for card in cards:
            assert card["text"].startswith(TEST_NOTICE)
            buttons = [b for row in card["reply_markup"]["inline_keyboard"] for b in row]
            assert buttons
            assert {b["callback_data"] for b in buttons} == {"test"}
        assert world.nothing_was_submitted()
        assert world.rows("SELECT count(*) FROM approval_tokens") == [(0,)]

    def test_the_first_real_run_makes_the_same_messages_work(self, world: World) -> None:
        world.post(1)
        world.run()
        world.post()
        world.run(dry_run=False)
        assert len(world.cards()) == 1
        edited = world.edits()[-1]
        assert not edited["text"].startswith(TEST_NOTICE)
        buttons = [b for row in edited["reply_markup"]["inline_keyboard"] for b in row]
        assert all(b["callback_data"].startswith("t:") for b in buttons)
        assert world.rows("SELECT count(*) FROM approval_tokens WHERE used_at IS NULL") == [(4,)]

    def test_a_run_that_finds_nothing_is_a_quiet_success(self, world: World) -> None:
        world.post()
        report = world.run()
        assert (report.outcome, dict(report.faults)) == ("ok", {})
        assert world.last_run() == ("ok", None, 0, 0, 0, True)
        assert (world.cards(), world.claude.requests_for(TRIAGE)) == ([], [])

    def test_a_second_run_repeats_nothing(self, world: World) -> None:
        world.post(1, 2)
        world.run()
        asked, shown = len(world.claude.requests), len(world.cards())
        assert world.run().outcome == "ok"
        assert (len(world.claude.requests), len(world.cards())) == (asked, shown)
        # They are only edited in place, and still without a token.
        rows = [row for card in world.edits() for row in card["reply_markup"]["inline_keyboard"]]
        assert {button["callback_data"] for row in rows for button in row} == {"test"}
        assert world.rows("SELECT count(*) FROM approval_tokens") == [(0,)]
        assert world.drafts() == [(1, "awaiting_approval"), (2, "awaiting_approval")]


class TestOutages:
    def test_with_the_api_down_the_next_run_finds_every_project(self, world: World) -> None:
        world.api.reply(SEARCH, DOWN)
        report = world.run()
        assert report.outcome == "discover:freelancer:503"
        assert world.last_run()[:2] == ("failed", "discover:freelancer:503")
        assert world.projects() == {}
        world.post(1, 2)
        assert world.run().outcome == "ok"
        assert world.projects() == {1: "drafted", 2: "drafted"}

    def test_a_refused_token_stops_the_run_and_is_named(self, world: World) -> None:
        """Before anything is decided or started without an answer from Freelancer."""
        world.post(1)
        with world.admin.transaction():
            insert_open_draft(world.admin, 7, "submit_unknown", claimed_ago=timedelta(days=9))
        world.api.reply(SELF, Reply(status=401, body=""))
        report = world.run()
        assert (report.outcome, report.token_refused) == ("token:freelancer:401", True)
        assert [request.path for request in world.api.requests] == [SELF]
        assert (world.submits, world.drafts()) == ([], [(7, "submit_unknown")])

    @pytest.mark.parametrize("status", [401, 403])
    def test_a_token_refused_while_reconciling_decides_and_starts_nothing(
        self, world: World, status: int
    ) -> None:
        world.post(1)
        with world.admin.transaction():
            insert_open_draft(world.admin, 7, "submit_unknown", claimed_ago=timedelta(days=9))
            insert_open_draft(world.admin, 8, "approved", approved_ago=timedelta(minutes=6))
        world.api.success(path(8), project_json(id=8))
        world.api.reply(SELF, DOWN, DOWN, DOWN, Reply(status=status, body=""))
        report = world.run(dry_run=False)
        assert (report.outcome, report.token_refused) == (f"reconcile:freelancer:{status}", True)
        assert (world.submits, world.drafts()) == ([], [(7, "submit_unknown"), (8, "approved")])

    @pytest.mark.parametrize(
        ("status", "outcome"), [(401, "reconcile:freelancer:401"), (403, "ok")]
    )
    def test_only_a_401_about_one_project_is_about_the_token(
        self, world: World, status: int, outcome: str
    ) -> None:
        world.post()
        with world.admin.transaction():
            insert_open_draft(world.admin, 8, "approved", approved_ago=timedelta(minutes=6))
        world.api.reply(path(8), Reply(status=status, body=""))
        assert world.run(dry_run=False).outcome == outcome
        assert len(world.submits) == (status == 403)

    @pytest.mark.parametrize("reply", [DOWN, None])
    def test_an_unknown_allowance_drafts_nothing_and_keeps_the_projects(
        self, world: World, reply: Reply | None
    ) -> None:
        world.post(1)
        if reply is None:
            world.api.success(SELF, self_json() | {"membership_package": None})
        else:
            world.api.reply(SELF, reply)
        report = world.run()
        assert (report.outcome, report.allowance_unknown) == ("ok", True)
        assert dict(report.faults) == ({} if reply is None else {"allowance:503": 1})
        assert (world.projects(), world.claude.requests_for(TRIAGE)) == ({1: "new"}, [])
        world.api.success(SELF, self_json())
        world.run()
        assert world.projects() == {1: "drafted"}

    def test_with_the_models_down_the_projects_wait_for_the_next_run(self, world: World) -> None:
        world.post(1, 2)
        world.claude.reply(TRIAGE, api_error(401, "authentication_error"))
        report = world.run()
        assert (report.outcome, sum(report.faults.values())) == ("ok", 2)
        assert world.projects() == {1: "new", 2: "new"}
        world.claude.text(TRIAGE, rating())
        world.post()  # The search no longer returns them.
        world.run()
        assert world.projects() == {1: "drafted", 2: "drafted"}

    def test_a_used_up_budget_is_told_once_and_loses_nothing(self, world: World) -> None:
        world.post(1, 2)
        first = world.run(budget=1)
        assert (first.outcome, first.budget_reached) == ("ok", True)
        assert world.projects() == {1: "new", 2: "new"}
        assert not world.run(budget=1).budget_reached
        world.run()
        assert world.projects() == {1: "drafted", 2: "drafted"}

    def test_a_budget_that_earlier_runs_used_up_is_told_too(self, world: World) -> None:
        """This run cannot afford one call, so it spends nothing itself."""
        world.post(1)
        assert not world.run().budget_reached
        world.post(2)
        spent = world.rows("SELECT sum(cost_usd_micros)::bigint FROM llm_calls")[0][0]
        asked = len(world.claude.requests)
        assert [world.run(budget=spent).budget_reached for _ in range(2)] == [True, False]
        assert len(world.claude.requests) == asked

    def test_a_budget_alert_that_was_not_delivered_is_told_again(self, world: World) -> None:
        world.post(1)
        runs = [world.run(budget=1, told=told) for told in (False, True, True)]
        assert [run.budget_reached for run in runs] == [True, True, False]

    def test_two_days_without_a_draft_are_told_once_a_day(self, world: World) -> None:
        world.post()
        # The first runs ever prove nothing.
        assert [world.run().no_drafts for _ in range(2)] == [False, False]
        two_days_of_runs(world)
        assert [world.run(told=told).no_drafts for told in (False, True, True)] == [
            True,
            True,
            False,
        ]

    @pytest.mark.parametrize(
        ("change", "stalled"),
        [
            ("UPDATE drafts SET created_at = now() - interval '49 hours'", True),
            ("UPDATE drafts SET created_at = now() - interval '47 hours'", False),
            ("UPDATE drafts SET source = 'mcp'", True),
            ("UPDATE runs SET outcome = 'failed'", False),
            ("UPDATE runs SET kind = 'reconcile'", False),
            # After a pause, or when the agent was off for a long time.
            ("UPDATE runs SET started_at = now() - interval '49 hours'", False),
            (
                "UPDATE runs SET started_at = started_at + interval '10 hours'"
                " WHERE started_at > now() - interval '31 hours'",
                False,
            ),
            ("UPDATE runs SET started_at = started_at + interval '2 hours'", False),
            (
                "UPDATE runs SET started_at = started_at - interval '8 days'"
                " WHERE started_at < now() - interval '48 hours'",
                False,
            ),
        ],
    )
    def test_only_days_of_good_runs_without_an_own_draft_are_a_stall(
        self, world: World, change: LiteralString, stalled: bool
    ) -> None:
        world.post(1)
        assert not world.run().no_drafts
        two_days_of_runs(world)
        world.admin.execute("UPDATE drafts SET status = 'rejected'")
        if "UPDATE runs" in change:
            world.admin.execute("UPDATE drafts SET created_at = now() - interval '49 hours'")
        world.admin.execute(change)
        world.post()
        assert world.run().no_drafts == stalled

    def test_a_bid_that_was_just_freed_is_no_stall(self, world: World) -> None:
        world.post()
        world.run()
        two_days_of_runs(world)
        fresh = {"time_submitted": int(datetime.now(UTC).timestamp())}
        # Five of six spent, and the last one is the reserve.
        world.api.success(BIDS, {"bids": [bid_json(100 + n) | fresh for n in range(5)]})
        assert not world.run().no_drafts
        world.api.success(BIDS, {"bids": []})
        assert not world.run().no_drafts
        # Until it was allowed to draft for all of the 48 hours.
        assert not world.run(now=datetime.now(UTC) + timedelta(hours=30)).no_drafts
        later = datetime.now(UTC) + timedelta(hours=49)
        world.admin.execute(
            "INSERT INTO runs (kind, outcome, started_at) VALUES ('hourly', 'ok', %s)",
            (later - timedelta(hours=30),),
        )
        assert world.run(now=later).no_drafts

    def test_a_failed_run_without_a_free_bid_is_remembered(self, world: World) -> None:
        world.post()
        world.run()
        two_days_of_runs(world)
        fresh = {"time_submitted": int(datetime.now(UTC).timestamp())}
        world.api.success(BIDS, {"bids": [bid_json(100 + n) | fresh for n in range(5)]})
        world.api.reply(SEARCH, DOWN)
        assert world.run().outcome.startswith("discover:")
        world.api.success(BIDS, {"bids": []})
        world.post()
        assert not world.run().no_drafts

    def test_a_new_card_does_not_wait_for_the_look_back(self, world: World) -> None:
        world.admin.execute(
            "REVOKE SELECT ON runs FROM fa_drafter;"
            " GRANT SELECT (id, finished_at) ON runs TO fa_drafter"
        )
        world.post(1)
        assert world.run().outcome == "look_back:store:42501"
        assert len(world.cards()) == 1

    def test_a_stall_and_a_used_up_budget_are_each_told_once(self, world: World) -> None:
        world.post(1)
        assert world.run(budget=1).budget_reached
        two_days_of_runs(world)
        runs = [world.run(budget=1) for _ in range(2)]
        assert [(run.budget_reached, run.no_drafts) for run in runs] == [
            (False, True),
            (False, False),
        ]

    def test_both_alerts_of_one_run_are_remembered(self, world: World) -> None:
        world.post(1)
        world.run(budget=1, told=False)
        two_days_of_runs(world)
        runs = [world.run(budget=1) for _ in range(2)]
        assert [(run.budget_reached, run.no_drafts) for run in runs] == [
            (True, True),
            (False, False),
        ]

    def test_the_budget_alert_follows_the_day_of_the_budget(self, world: World) -> None:
        """The first is for a run before midnight UTC and only written down after it; in
        New York both runs are on the same day."""
        midnight = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
        config = make_config().model_copy(update={"timezone": "America/New_York"})
        world.post(1)
        told = [
            world.run(budget=1, config=config, now=midnight + timedelta(hours=n)).budget_reached
            for n in (-1, 2, 3)
        ]
        assert told == [True, True, False]

    def test_a_card_telegram_did_not_take_is_shown_by_the_next_run(self, world: World) -> None:
        world.post(1)
        refused = TelegramReply(status=400, body={"ok": False, "error_code": 400})
        world.telegram.queue("sendMessage", refused)
        assert dict(world.run().faults) == {"card:send_failed:api_400": 1}
        world.post()
        assert dict(world.run().faults) == {}
        assert len(world.cards()) == 2
        assert world.drafts() == [(1, "awaiting_approval")]


class TestCrash:
    @pytest.mark.parametrize(("dies_at", "drafted"), [(1, [1, 2]), (2, [1, 2, 3])])
    def test_a_run_killed_halfway_is_finished_by_the_next(
        self, world: World, dies_at: int, drafted: list[int]
    ) -> None:
        """Killed at 2, the first run had stored a draft; the next has two slots again."""
        world.post(1, 2, 3)

        def die(project_id: int) -> None:
            if project_id == dies_at:
                raise Killed

        world.before_read = die
        with pytest.raises(Killed):
            world.run()
        assert world.last_run()[-1] is False
        assert set(world.projects()) == {1, 2, 3}
        world.before_read = lambda _: None
        world.post()  # Even if the search never returns them again.
        assert world.run().outcome == "ok"
        assert world.projects() == {n: "drafted" if n in drafted else "new" for n in (1, 2, 3)}
        assert world.drafts() == [(n, "awaiting_approval") for n in drafted]
        assert len(world.cards()) == len(drafted)
        assert world.nothing_was_submitted()

    def test_a_bug_is_reported_by_place_and_the_run_is_closed(self, world: World) -> None:
        world.post(1)

        def fail(_: int) -> None:
            raise ValueError("private text")

        world.before_read = fail
        report = world.run()
        assert report.outcome.startswith("draft:ValueError:propose:")
        assert world.last_run()[:2] == ("failed", report.outcome)

    def test_a_lost_database_is_reported(self, world: World) -> None:
        world.post(1)

        def cut(_: int) -> None:
            world.cut_connection()

        world.before_read = cut
        # Linux still reads the server's last words (57P01), Windows sees the connection drop.
        assert world.run().outcome in {"draft:store:connection", "draft:store:57P01"}
        world.before_read = lambda _: None
        assert world.run().outcome == "ok"
        assert world.projects() == {1: "drafted"}


class TestReport:
    """What each step found reaches the owner."""

    def test_what_reconcile_found_is_reported(self, world: World) -> None:
        world.post()
        with world.admin.transaction():
            insert_open_draft(world.admin, 7, "submitting", claimed_ago=timedelta(hours=3))
        with world.admin.transaction():
            insert_open_draft(world.admin, 8, "awaiting_approval")
            world.admin.execute("UPDATE projects SET title = 'Scraper'")
        # An older bid of the owner's on 7, so nobody can tell what became of the draft.
        world.api.success(BIDS, {"bids": [bid_json(7)]})
        world.api.success(path(8), project_json(id=8))
        refused = TelegramReply(status=400, body={"ok": False, "error_code": 400})
        world.telegram.queue("sendMessage", refused, refused, refused)
        report = world.run(dry_run=False)
        assert report.unconfirmed_projects == (7,)
        assert dict(report.faults) == {"notice:api_400": 1}

    def test_a_failed_read_while_reconciling_is_reported(self, world: World) -> None:
        world.post()
        world.api.success(path(7), project_json(id=7))
        with world.admin.transaction():
            insert_open_draft(world.admin, 7, "approved", approved_ago=timedelta(minutes=6))
        world.submit_code = "http_403"
        assert dict(world.run(dry_run=False).faults) == {"dispatch:http_403": 1}

    def test_what_discovery_could_not_store_is_reported(self, world: World) -> None:
        world.post(1)
        with world.admin.transaction():
            world.admin.execute("ALTER TABLE projects ADD CHECK (id <> 1)")
        assert dict(world.run().faults) == {"23514:projects_id_check1": 1}

    def test_what_was_done_before_a_step_broke_off_is_reported(self, world: World) -> None:
        world.post(1, 2)

        def fail(_: int) -> None:
            if world.drafts():
                raise ValueError("after the first draft")

        world.before_read = fail
        assert world.run().outcome.startswith("draft:ValueError:")
        assert world.last_run()[2:5] == (2, 2, 1)
        assert world.costs_match()

    def test_a_search_that_failed_as_a_whole_says_what_was_wrong(self, world: World) -> None:
        world.post(1, 2, 3, 4)
        with world.admin.transaction():
            world.admin.execute("ALTER TABLE projects ADD CONSTRAINT changed CHECK (id > 3)")
        config = make_config(discovery={"max_projects_fetched": 4})
        report = world.run(config=config)
        assert report.outcome == "discover:most_projects_refused"
        assert (dict(report.faults), report.capped) == ({"23514:changed": 3}, True)
        assert world.last_run()[2] == 4

    def test_a_search_that_was_cut_is_reported(self, world: World) -> None:
        world.post(*range(1, 101))
        config = make_config(discovery={"max_projects_fetched": 100})
        assert world.run(config=config, budget=1).capped
        assert world.rows("SELECT capped FROM runs") == [(True,)]

    def test_a_run_the_database_would_not_open_says_so(self, world: World) -> None:
        world.admin.execute("REVOKE INSERT ON runs FROM fa_drafter")
        assert world.run().outcome == "start:store:42501"
        assert world.api.requests == []

    def test_cards_that_may_have_arrived_or_were_not_recorded_are_reported(
        self, world: World
    ) -> None:
        world.post(1)
        world.telegram.queue("sendMessage", TelegramReply(raw=b"<html>"))
        assert dict(world.run().faults) == {"card:send_unknown:http_200": 1}
        with world.admin.transaction():
            world.admin.execute("ALTER TABLE drafts ADD CHECK (telegram_message_id IS NULL)")
        world.post()
        assert dict(world.run().faults) == {"card:store_failed:23514": 1}

    def test_a_bid_to_check_is_named_even_if_reconcile_broke_off(self, world: World) -> None:
        world.post()
        with world.admin.transaction():
            insert_open_draft(world.admin, 7, "submitting", claimed_ago=timedelta(hours=3))
            insert_open_draft(world.admin, 8, "awaiting_approval")
        world.api.success(BIDS, {"bids": [bid_json(7)]})

        def fail(_: int) -> None:
            raise ValueError("after the first decision")

        world.before_read = fail
        report = world.run()
        assert report.outcome.startswith("reconcile:ValueError:")
        assert report.unconfirmed_projects == (7,)

    @pytest.mark.parametrize("stage", ["cards", "reconcile"])
    def test_a_card_problem_is_told_even_if_the_database_is_lost_after_it(
        self, world: World, monkeypatch: pytest.MonkeyPatch, stage: str
    ) -> None:
        world.post(1, 2)
        if stage == "reconcile":  # Both cards are still missing from the run before.
            refused = TelegramReply(status=400, body={"ok": False})
            world.telegram.queue("sendMessage", refused, refused)
            world.run()
        world.telegram.queue("sendMessage", TelegramReply(raw=b"<html>"))
        source, asked = Repository.card_source, list[str]()

        def cut_at_the_second(repo: Repository, draft_id: str) -> CardSource | None:
            asked.append(draft_id)
            if len(asked) == 2:
                world.cut_connection()
            return source(repo, draft_id)

        monkeypatch.setattr(Repository, "card_source", cut_at_the_second)
        report = world.run()
        assert report.outcome.startswith(f"{stage}:store:")
        assert dict(report.faults) == {"card:send_unknown:http_200": 1}

    def test_the_first_failure_is_the_one_reported(self, world: World) -> None:
        world.post(1)

        def fail(_: int) -> None:
            world.cut_connection()
            raise ValueError("the cause")

        world.before_read = fail
        assert world.run().outcome.startswith("draft:ValueError:")


class TestCaps:
    def test_drafts_that_wait_and_those_of_today_count(self, world: World) -> None:
        config = make_config(caps={"max_drafts_per_day": 3, "max_drafts_per_run": 2})
        world.post(1, 2, 3, 4)
        world.run(config=config)
        world.run(config=config)
        assert len(world.drafts()) == 3  # The third is the last one of today.

    def test_waiting_drafts_hold_their_bids(self, world: World) -> None:
        world.post(1, 2)
        with world.admin.transaction():
            for n in range(11, 15):
                insert_open_draft(world.admin, n, "approved")
            world.admin.execute("UPDATE drafts SET created_at = now() - interval '26 hours'")
        for n in range(11, 15):
            world.api.success(path(n), project_json(id=n))
        world.run()
        # Six bids, one in reserve and four taken by the waiting drafts.
        assert len([p for p, _ in world.drafts() if p < 11]) == 1

    def test_the_watermark_moves_on_after_the_projects_are_stored(self, world: World) -> None:
        world.post(1)
        world.run()
        moved = world.rows("SELECT last_discovery_watermark IS NOT NULL FROM runtime_state")
        assert moved == [(True,)]


class TestNoSecondBid:
    def test_a_project_with_our_bid_is_never_drafted(self, world: World) -> None:
        world.post(1, 2)
        world.api.success(BIDS, {"bids": [bid_json(1)]})
        world.run()
        assert world.projects() == {1: "bid_exists", 2: "drafted"}
        assert len(world.claude.requests_for(TRIAGE)) == 1  # Known before it was rated.

    def test_only_a_real_run_starts_a_submit_and_not_twice_for_a_claimed_draft(
        self, world: World
    ) -> None:
        world.post()
        world.api.success(path(7), project_json(id=7))
        with world.admin.transaction():
            draft = insert_open_draft(world.admin, 7, "approved", approved_ago=timedelta(minutes=6))
        world.run()
        assert world.nothing_was_submitted()
        world.run(dry_run=False)
        assert world.submits == [draft]
        world.admin.execute("UPDATE drafts SET status = 'submitting', claimed_at = now()")
        world.run(dry_run=False)
        assert world.submits == [draft]


class TestGate:
    def test_it_closes_when_paused_and_outside_the_active_hours(self, world: World) -> None:
        noon = datetime(2026, 12, 23, 11, tzinfo=UTC)
        with connect(world.runner_url) as connection:
            repo = Repository(connection)
            assert gate_closed(repo, make_config(), noon) is None
            night = noon - timedelta(hours=8)
            assert gate_closed(repo, make_config(), night) == "outside_active_hours"
            world.admin.execute("UPDATE runtime_state SET paused = true")
            assert gate_closed(repo, make_config(), noon) == "paused"


def two_days_of_runs(world: World) -> None:
    """Let the runs so far be 49 hours old, with another good one 30 hours ago."""
    world.admin.execute("UPDATE runs SET started_at = now() - interval '49 hours'")
    world.admin.execute(
        "INSERT INTO runs (kind, outcome, started_at)"
        " VALUES ('hourly', 'ok', now() - interval '30 hours')"
    )
