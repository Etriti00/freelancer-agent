"""From the hourly run to the owner's decision, every job a process of its own, with
what goes wrong in between: repeated events, a killed job, Telegram down, odd texts."""

from __future__ import annotations

import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from tests.e2e.test_event_command import LIVE, button, decide, dispatched, event, settings
from tests.e2e.test_pipeline_cards import PROPOSAL
from tests.e2e.test_runner_command import config
from tests.fixtures.hourly_world import Finished, World, server, world
from tests.fixtures.telegram_stub import TelegramReply

__all__ = ["config", "server", "world"]

UNCLEAR = TelegramReply(status=502, raw=b"<html>Bad Gateway")
# How a killed process ends; no job ends like that by itself, except on Windows.
KILLED = 1 if sys.platform == "win32" else -signal.SIGKILL
HANGS = TelegramReply(status=502, raw=b"", delay_s=3)


def hourly(world: World, config: Path, **changes: str | None) -> Finished:
    return world.command("hourly", config, **({"DRY_RUN": "false"} | changes))


def first_card(world: World, config: Path) -> dict[str, Any]:
    world.post(1)
    assert hourly(world, config).code == 0
    (card,) = world.cards()
    return card


def tap(token: str, update_id: int, message_id: int = 101) -> str:
    return event(kind="callback", token=token, update_id=update_id, message_id=message_id)


def ask(world: World, config: Path, card: dict[str, Any], label: str) -> None:
    """The question gets the message id 102."""
    assert decide(world, config, tap(button(card, label), 501)).code == 0


def answer(text: str, update_id: int) -> str:
    return event(text=text, reply_to_message_id=102, update_id=update_id, message_id=update_id)


def kill_while_telegram_works(world: World, config: Path, sent: str, method: str) -> None:
    before = len(world.telegram.calls)
    world.telegram.queue(method, HANGS)
    process = world.start("telegram_event", config, **settings(world, sent, **LIVE))
    try:
        deadline = time.monotonic() + 60
        while len(world.telegram.calls) == before:
            assert process.poll() is None, "the job ended before it called Telegram"
            assert time.monotonic() < deadline
            time.sleep(0.02)
    finally:
        process.kill()
        process.communicate()
    assert process.returncode == KILLED
    world.telegram.queue(method)


def test_a_job_killed_after_an_approval_is_finished_by_the_next_hourly_run(
    world: World, config: Path
) -> None:
    approve = tap(button(first_card(world, config), "Approve"), 501)
    kill_while_telegram_works(world, config, approve, "editMessageText")
    assert world.drafts() == [(1, "approved")]
    # The same event again approves nothing twice and releases no second submit.
    again = decide(world, config, approve, **LIVE)
    assert (again.code, again.github_output) == (0, "")
    assert dispatched(world) == []
    # The hourly run leaves the submit job 5 minutes to start by itself.
    with world.admin.transaction():
        world.admin.execute("SET LOCAL session_replication_role = replica")
        world.admin.execute("UPDATE approvals SET approved_at = now() - interval '6 minutes'")
    assert hourly(world, config, SUBMIT_ENABLED="true").code == 0
    assert len(dispatched(world)) == 1
    assert world.rows("SELECT count(*) FROM approvals") == [(1,)]
    assert world.nothing_was_submitted()


def test_a_job_killed_while_asking_leaves_a_card_that_comes_back(
    world: World, config: Path
) -> None:
    card = first_card(world, config)
    kill_while_telegram_works(world, config, tap(button(card, "Change price"), 501), "sendMessage")
    world.admin.execute("UPDATE pending_prompts SET created_at = now() - interval '11 minutes'")
    assert hourly(world, config).code == 0
    new = world.telegram.calls[-1].body
    rows = new["reply_markup"]["inline_keyboard"]
    labels = [one["text"] for row in rows for one in row]
    assert labels == ["Approve", "Change price", "Edit text", "Reject"]
    assert decide(world, config, tap(button(new, "Change price"), 504)).code == 0
    assert world.cards()[-1]["reply_markup"]["force_reply"] is True
    # The old buttons are dead, the new card works.
    assert decide(world, config, tap(button(card, "Approve"), 505), **LIVE).github_output == ""
    assert world.drafts() == [(1, "awaiting_approval")]
    done = decide(world, config, tap(button(new, "Approve"), 506), **LIVE)
    assert done.github_output.startswith("draft_id=")


def test_an_approval_goes_on_while_telegram_is_down(world: World, config: Path) -> None:
    approve = tap(button(first_card(world, config), "Approve"), 501)
    world.telegram.queue("editMessageText", *[UNCLEAR] * 3)
    world.telegram.queue("sendMessage", *[UNCLEAR] * 5)
    done = decide(world, config, approve, **LIVE)
    # The job fails, so that the workflow reports it, but the submit is released.
    assert done.code == 1
    assert done.github_output.startswith("draft_id=")
    assert "alerted" not in done.github_output
    assert world.drafts() == [(1, "approved")]


def test_a_price_outside_the_limits_is_refused_and_may_be_corrected(
    world: World, config: Path
) -> None:
    ask(world, config, first_card(world, config), "Change price")
    ((low, high),) = world.rows("SELECT floor_minor, ceiling_minor FROM draft_revisions")
    for number, (price, why) in enumerate(
        [(low // 100 - 1, "below the floor"), (high // 100 + 1, "above the highest allowed")]
    ):
        assert decide(world, config, answer(str(price), 510 + number)).code == 0
        assert why in world.cards()[-1]["text"]
    assert world.rows("SELECT count(*) FROM draft_revisions") == [(1,)]
    assert decide(world, config, answer(f"{(low + high) // 200} 7", 520)).code == 0
    assert world.rows("SELECT count(*) FROM draft_revisions") == [(2,)]


def test_a_text_is_refused_or_kept_to_the_letter(world: World, config: Path) -> None:
    ask(world, config, first_card(world, config), "Edit text")
    for number, (bad, why) in enumerate(
        [
            ("See https://evil.example/x", "a link that is not on your list"),
            ("Write to me@evil.example", "an email address or phone number"),
            ("Hidden\u200b word", "invisible characters"),
        ]
    ):
        assert decide(world, config, answer(f"{PROPOSAL} {bad}", 510 + number)).code == 0
        said = world.cards()[-1]["text"]
        assert "the text was refused because" in said
        assert why in said
    assert world.rows("SELECT count(*) FROM draft_revisions") == [(1,)]
    odd = (
        PROPOSAL + """ It's done "today" \U0001f642 $(id) `id` ${HOME} ; rm x && y | z %PATH% \\n"""
    )
    assert decide(world, config, answer(odd, 520)).code == 0
    assert world.rows("SELECT text FROM draft_revisions WHERE rev = 2") == [(odd,)]
    assert odd in world.edits()[-1]["text"]


def test_an_answer_delivered_twice_at_once_counts_once(world: World, config: Path) -> None:
    ask(world, config, first_card(world, config), "Edit text")
    sent = answer(PROPOSAL + " I can start today.", 510)
    jobs: list[subprocess.Popen[str]] = []
    try:
        with world.admin.transaction():
            world.admin.execute("SELECT 1 FROM drafts FOR UPDATE")
            for _ in range(2):
                jobs.append(world.start("telegram_event", config, **settings(world, sent)))
            deadline = time.monotonic() + 60
            # Both have read the open question and wait for the draft.
            while world.rows("SELECT count(DISTINCT pid) FROM pg_locks WHERE NOT granted") != [
                (2,)
            ]:
                assert time.monotonic() < deadline
                time.sleep(0.02)
        printed = [job.communicate(timeout=100)[0] for job in jobs]
    finally:
        for job in jobs:
            job.kill()
    assert [job.returncode for job in jobs] == [0, 0]
    assert sorted("answer_edited" in one for one in printed) == [False, True]
    assert sorted("answer_duplicate" in one for one in printed) == [False, True]
    assert world.rows("SELECT count(*) FROM draft_revisions") == [(2,)]
    assert (len(world.edits()), len(world.cards())) == (1, 2)


def test_a_pause_stops_the_hourly_run_until_it_is_resumed(world: World, config: Path) -> None:
    assert decide(world, config, event(text="/pause")).code == 0
    assert decide(world, config, tap(button(world.cards()[-1], "Pause"), 502)).code == 0
    world.post(1)
    assert hourly(world, config).code == 0
    assert world.drafts() == []
    assert decide(world, config, event(text="/resume", update_id=503)).code == 0
    resume = tap(button(world.cards()[-1], "Resume"), 504, 103)
    assert decide(world, config, resume, **LIVE).code == 0
    assert "No approved bids are waiting." in world.edits()[-1]["text"]
    assert world.edits()[-1]["message_id"] == 103
    assert hourly(world, config).code == 0
    assert world.drafts() == [(1, "awaiting_approval")]
