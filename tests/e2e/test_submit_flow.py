"""The submit job as the workflow starts it, from the owner's tap to the bid, and what
goes wrong in between. Every job is a process of its own around stub servers."""

from __future__ import annotations

import json
import subprocess
import time
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from tests.e2e.test_event_command import LIVE, button, decide, dispatched, event
from tests.e2e.test_pipeline_reconcile import project_path
from tests.e2e.test_pipeline_submit import OWNER, POST, USD
from tests.e2e.test_runner_command import RUN_LINK, config
from tests.fixtures.drafts import insert_open_draft
from tests.fixtures.freelancer_stub import Reply, bid_json, project_json
from tests.fixtures.hourly_world import BIDS, SELF, Finished, World, events, server, world
from tests.fixtures.telegram_stub import TelegramReply

__all__ = ["config", "server", "world"]

DOWN = TelegramReply(status=502, raw=b"<html>Bad Gateway")


def placed(project_id: int = 1) -> Reply:
    result = {"id": 991, "project_id": project_id, "bidder_id": OWNER}
    return Reply(body={"status": "success", "result": result})


def submit(world: World, config: Path, draft_id: str, **changes: str | None) -> Finished:
    return world.command("submit", config, DRAFT_ID=draft_id, **(LIVE | changes))


def bids(world: World) -> list[dict[str, Any]]:
    return [json.loads(r.body) for r in world.api.requests if r.method == "POST"]


@pytest.fixture
def approved(world: World) -> str:
    """A draft the owner approved six minutes ago, with its card; the API takes its bid."""
    with world.admin.transaction():
        draft_id = insert_open_draft(
            world.admin, 1, "approved", approved_ago=timedelta(minutes=6), honest=True
        )
        world.admin.execute(
            "UPDATE drafts SET telegram_chat_id = 1, telegram_message_id = 101,"
            " expires_at = now() + interval '6 hours'"
        )
        world.admin.execute("UPDATE projects SET title = 'Scraper'")
    world.post()  # The search of the hourly run finds nothing.
    world.api.success(project_path(1), project_json(id=1, **USD))
    world.api.reply(POST, placed())
    return draft_id


def outcome(done: Finished) -> str:
    (one,) = [
        line["outcome"] for line in events(done.printed) if line["event"] == "submit_finished"
    ]
    return one


def test_the_bid_is_what_the_owner_approved_last(world: World, config: Path) -> None:
    """Hourly run, new price, approval, submit: the bid carries the edited price."""
    world.post(1)
    world.api.reply(POST, placed())
    assert world.command("hourly", config, DRY_RUN="false").code == 0
    (card,) = world.cards()
    change = event(kind="callback", token=button(card, "Change price"))
    assert decide(world, config, change).code == 0
    ((low, high),) = world.rows("SELECT floor_minor, ceiling_minor FROM draft_revisions")
    price = (low + high) // 200
    answer = event(update_id=502, message_id=103, text=f"{price}.50 9", reply_to_message_id=102)
    assert decide(world, config, answer).code == 0
    ((waiting,),) = world.rows("SELECT id::text FROM drafts")
    # Nothing goes out before the tap, whoever asks for it.
    assert outcome(submit(world, config, waiting)) == "not_approved"
    approve = event(update_id=503, kind="callback", token=button(world.edits()[-1], "Approve"))
    done = decide(world, config, approve, **LIVE)
    draft_id = done.github_output.strip().removeprefix("draft_id=")
    assert bids(world) == []
    sent = submit(world, config, draft_id)
    assert (sent.code, sent.github_output, outcome(sent)) == (0, "", "bid_placed")
    ((text,),) = world.rows("SELECT text FROM draft_revisions WHERE rev = 2")
    assert bids(world) == [
        {
            "project_id": 1,
            "bidder_id": OWNER,
            "amount": price + 0.5,
            "period": 9,
            "description": text,
            "milestone_percentage": 100,
        }
    ]
    assert world.drafts() == [(1, "submitted")]
    assert world.projects() == {1: "bid_submitted"}
    assert "Submitted" in world.edits()[-1]["text"]


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"AGENT_ENABLED": None}, "agent_disabled"),
        ({"AGENT_ENABLED": "false"}, "agent_disabled"),
        ({"SUBMIT_ENABLED": None}, "submits_off"),
        ({"SUBMIT_ENABLED": "false"}, "submits_off"),
        ({"DRY_RUN": None}, "submits_off"),
        ({"DRY_RUN": "true"}, "submits_off"),
    ],
)
def test_every_switch_must_be_on(
    world: World, config: Path, approved: str, changes: dict[str, str | None], reason: str
) -> None:
    done = submit(world, config, approved, **changes)
    assert (done.code, events(done.printed)) == (
        0,
        [{"event": "nothing_to_do", "reason": reason}],
    )
    assert (world.drafts(), world.api.requests) == ([(1, "approved")], [])


@pytest.mark.parametrize(
    ("changes", "says"),
    [
        ({"DRAFT_ID": None}, "DRAFT_ID"),
        ({"DRAFT_ID": "1; rm x"}, "DRAFT_ID"),
        ({"DRAFT_ID": str(uuid.uuid4()) + "\n"}, "DRAFT_ID"),
        ({"SUBMIT_ENABLED": "yes"}, "SUBMIT_ENABLED"),
        ({"FA_FREELANCER_TOKEN": None}, "freelancer_token"),
        ({"GITHUB_OUTPUT": "."}, "GITHUB_OUTPUT"),
    ],
)
def test_a_wrong_setup_stops_before_the_claim(
    world: World, config: Path, approved: str, changes: dict[str, str | None], says: str
) -> None:
    done = world.command("submit", config, **({"DRAFT_ID": approved} | LIVE | changes))
    assert done.code == 2
    assert says in done.printed
    assert (world.drafts(), world.api.requests) == ([(1, "approved")], [])


def test_a_submit_that_names_no_draft_says_so(world: World, config: Path) -> None:
    """And the workflow is told not to add that a bid may have been sent."""
    done = submit(world, config, "1; rm x")
    (alert,) = world.cards()
    assert alert["text"].startswith("A submit was started without a valid draft id")
    assert "rm x" not in alert["text"] + done.printed
    assert (done.code, "alerted=true" in done.github_output) == (2, True)


def test_a_paused_agent_sends_nothing(world: World, config: Path, approved: str) -> None:
    world.admin.execute("UPDATE runtime_state SET paused = true")
    done = submit(world, config, approved)
    assert (done.code, outcome(done), world.api.requests) == (0, "paused", [])
    assert world.drafts() == [(1, "approved")]


def test_two_jobs_at_once_place_one_bid(world: World, config: Path, approved: str) -> None:
    jobs: list[subprocess.Popen[str]] = []
    try:
        with world.admin.transaction():
            world.admin.execute("SELECT 1 FROM projects FOR UPDATE")
            jobs += [world.start("submit", config, DRAFT_ID=approved, **LIVE) for _ in range(2)]
            deadline = time.monotonic() + 60
            waiting = "SELECT count(DISTINCT pid) FROM pg_locks WHERE NOT granted"
            while world.rows(waiting) != [(2,)]:
                assert time.monotonic() < deadline
                time.sleep(0.02)
        printed = [job.communicate(timeout=100)[0] for job in jobs]
    finally:
        for job in jobs:
            job.kill()
    assert [job.returncode for job in jobs] == [0, 0]
    assert sorted("bid_placed" in one for one in printed) == [False, True]
    assert sorted("not_approved" in one for one in printed) == [False, True]
    assert len(bids(world)) == 1


@pytest.mark.parametrize("arrived", [True, False])
def test_a_job_killed_while_sending_never_leads_to_a_second_bid(
    world: World, config: Path, approved: str, arrived: bool
) -> None:
    world.api.reply(POST, Reply(status=502, delay_s=5), placed())
    job = world.start("submit", config, DRAFT_ID=approved, **LIVE)
    try:
        deadline = time.monotonic() + 60
        while not bids(world):
            assert job.poll() is None, "the job ended before it sent the bid"
            assert time.monotonic() < deadline
            time.sleep(0.02)
    finally:
        job.kill()
        job.communicate()
    assert world.drafts() == [(1, "submitting")]
    # Started again at once, and then the hourly run while the bid may still arrive.
    assert outcome(submit(world, config, approved)) == "not_approved"
    assert world.command("hourly", config, **LIVE).code == 0
    assert world.drafts() == [(1, "submitting")]
    with world.admin.transaction():
        world.admin.execute("SET LOCAL session_replication_role = replica")
        world.admin.execute("UPDATE drafts SET claimed_at = now() - interval '11 minutes'")
    if arrived:
        mine = bid_json(1) | {"id": 55, "time_submitted": int(datetime.now(UTC).timestamp())}
        world.api.success(BIDS, {"bids": [mine]})
    assert world.command("hourly", config, **LIVE).code == 0
    if arrived:
        assert world.rows("SELECT status, submitted_remote_id FROM drafts") == [("submitted", 55)]
        assert (len(bids(world)), dispatched(world)) == (1, [])
        return
    # Proven absent: one more attempt, in a run of its own.
    assert world.drafts() == [(1, "approved")]
    assert len(dispatched(world)) == 1
    assert outcome(submit(world, config, approved)) == "bid_placed"
    assert world.drafts() == [(1, "submitted")]
    assert len(bids(world)) == 2


@pytest.mark.parametrize(
    ("path", "reply", "ends", "says"),
    [
        (
            POST,
            Reply(400, {"status": "error", "error_code": "Codes.OUT_OF_BIDS"}),
            "failed",
            "Freelancer refused it (400:Codes.OUT_OF_BIDS)",
        ),
        (POST, Reply(503), "submit_unknown", "Freelancer did not confirm it"),
        (SELF, Reply(401), "approved", "Rotate it"),
        (SELF, Reply(403), "approved", "Rotate it"),
        (project_path(1), Reply(403), "approved", "the project could not be read"),
        (
            project_path(1),
            Reply(
                body={
                    "status": "success",
                    "result": project_json(
                        id=1, **{**USD, "budget": {"minimum": 5.0, "maximum": 60.0}}
                    ),
                }
            ),
            "cancelled",
            "your price is no longer allowed",
        ),
    ],
    ids=["refused", "unclear", "token_401", "token_403", "project", "price"],
)
def test_the_owner_hears_why_an_approved_bid_did_not_go_out(  # noqa: PLR0913, PLR0917
    world: World, config: Path, approved: str, path: str, reply: Reply, ends: str, says: str
) -> None:
    world.api.reply(path, reply)
    done = submit(world, config, approved)
    assert (done.code, done.github_output) == (0, "alerted=true\n")
    (message,) = world.cards()
    assert message["text"].startswith("Bid for #1: ")
    assert says in message["text"]
    assert RUN_LINK in message["text"]
    assert world.drafts() == [(1, ends)]
    assert len(bids(world)) == (path == POST)


def test_an_api_that_is_down_only_makes_the_bid_wait(
    world: World, config: Path, approved: str
) -> None:
    world.api.reply(SELF, Reply(status=503, headers={"Retry-After": "0"}))
    done = submit(world, config, approved)
    assert (done.code, outcome(done), world.cards()) == (0, "preflight_transient", [])
    assert "Not sent yet" in world.edits()[-1]["text"]
    assert (world.drafts(), bids(world)) == ([(1, "approved")], [])
    # The next attempt has to wait until the last claim is dead.
    assert outcome(submit(world, config, approved)) == "too_fresh"


def test_a_placed_bid_stands_while_telegram_is_down(
    world: World, config: Path, approved: str
) -> None:
    world.telegram.queue("editMessageText", *[DOWN] * 5)
    world.telegram.queue("sendMessage", *[DOWN] * 5)
    done = submit(world, config, approved)
    # Nobody could be told, so the job fails and the workflow reports it.
    assert (done.code, done.github_output, outcome(done)) == (1, "", "bid_placed")
    assert (world.drafts(), len(bids(world))) == ([(1, "submitted")], 1)


def test_a_result_that_cannot_be_saved_is_told_and_fails_the_job(
    world: World, config: Path, approved: str
) -> None:
    world.api.reply(POST, replace(placed(), delay_s=3))
    job = world.start("submit", config, DRAFT_ID=approved, **LIVE)
    try:
        deadline = time.monotonic() + 60
        while not bids(world):
            assert job.poll() is None, "the job ended before it sent the bid"
            assert time.monotonic() < deadline
            time.sleep(0.02)
        world.admin.execute("REVOKE INSERT ON audit_log FROM fa_drafter")
        printed = job.communicate(timeout=60)[0]
    finally:
        job.kill()
        world.admin.execute(
            "GRANT INSERT (actor, event, draft_id, project_id, trace_id, details)"
            " ON audit_log TO fa_drafter"
        )
    assert job.returncode == 1, printed
    (message,) = world.cards()
    assert "the result was not saved" in message["text"]
    assert (world.drafts(), len(bids(world))) == ([(1, "submitting")], 1)


def test_without_the_database_nothing_is_sent(world: World, config: Path, approved: str) -> None:
    nowhere = "postgresql://runner:throwaway@127.0.0.1:9/none"
    done = submit(world, config, approved, FA_DATABASE_URL=nowhere)
    assert (done.code, done.github_output, bids(world)) == (1, "alerted=true\n", [])
    assert "may not have been sent" in world.cards()[-1]["text"]
