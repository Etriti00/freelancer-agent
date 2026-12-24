"""``send_cards``: the owner gets the card of a draft made on their own computer."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from freelancer_agent.store.repository import Repository
from freelancer_agent.telegram.render import TEST_NOTICE
from tests.e2e.test_pipeline_cards import mcp_draft
from tests.e2e.test_runner_command import RUN_LINK, Inside, callbacks, config, inside
from tests.fixtures.hourly_world import World, events, server, world
from tests.fixtures.postgres import reset_role
from tests.fixtures.telegram_stub import TelegramReply

__all__ = ["config", "inside", "server", "world"]

NOWHERE = "postgresql://runner:throwaway@127.0.0.1:9/app"
SENT = {"event": "cards_finished", "times": 1}


@pytest.fixture
def draft(world: World) -> str:
    with world.admin.transaction():
        draft_id = mcp_draft(Repository(world.admin), world.admin)
        reset_role(world.admin)
    return draft_id


def tokens(world: World) -> int:
    ((count,),) = world.rows("SELECT count(*) FROM approval_tokens")
    return count


def test_a_waiting_draft_gets_one_working_card(world: World, config: Path, draft: str) -> None:
    # Neither Freelancer nor a model is needed for it.
    without = dict.fromkeys(("FA_FREELANCER_TOKEN", "FA_ANTHROPIC_API_KEY", "FA_GITHUB_TOKEN"))
    done = world.command("send_cards", config, DRY_RUN="false", **without)
    assert (done.code, events(done.printed)) == (0, [SENT])
    (card,) = world.cards()
    assert "test" not in callbacks([card])
    assert tokens(world) == len(callbacks([card])) > 0
    assert world.rows("SELECT id::text, telegram_message_id IS NOT NULL FROM drafts") == [
        (draft, True)
    ]
    # Asked for again, a card that works is left alone.
    again = world.command("send_cards", config, DRY_RUN="false", **without)
    assert (again.code, len(world.cards()), world.edits()) == (0, 1, [])
    assert (world.api.requests, world.http.requests) == ([], [])


@pytest.mark.parametrize("dry_run", [None, "", "true"])
@pytest.mark.usefixtures("draft")
def test_a_dry_run_sends_a_card_that_can_approve_nothing(
    world: World, inside: Inside, dry_run: str | None
) -> None:
    assert inside("send_cards", DRY_RUN=dry_run)[0] == 0
    (card,) = world.cards()
    assert card["text"].startswith(TEST_NOTICE)
    assert (set(callbacks([card])), tokens(world)) == ({"test"}, 0)


@pytest.mark.usefixtures("draft")
def test_nothing_is_sent_while_the_agent_is_off_or_paused(world: World, inside: Inside) -> None:
    code, printed = inside("send_cards", AGENT_ENABLED=None, FA_DATABASE_URL=None)
    assert (code, events(printed)) == (
        0,
        [{"event": "nothing_to_do", "reason": "agent_disabled"}],
    )
    world.admin.execute("UPDATE runtime_state SET paused = true")
    code, printed = inside("send_cards", DRY_RUN="false")
    assert (code, events(printed)) == (0, [{"event": "nothing_to_do", "reason": "paused"}])
    assert world.telegram.calls == []


@pytest.mark.usefixtures("draft")
def test_a_card_that_was_not_sent_is_told_and_left_for_the_next_run(
    world: World, inside: Inside, config: Path
) -> None:
    world.telegram.queue("sendMessage", TelegramReply(status=400, body={"ok": False}))
    code, printed = inside("send_cards", DRY_RUN="false")
    left = events(printed)[1]
    assert (code, left["event"], left["times"]) == (1, "left_for_next_run", 1)
    assert left["code"].startswith("card:send_failed:")
    alert = world.cards()[-1]["text"]
    assert alert == (
        f"The card of a new draft may be missing: {left['code']}\n"
        "If the draft still waits, the next hourly run in your active hours sends it.\n"
        f"Run: {RUN_LINK}"
    )
    assert "alerted=true" in config.with_name("github_output").read_text(encoding="utf-8")
    assert inside("send_cards", DRY_RUN="false")[0] == 0


@pytest.mark.usefixtures("draft")
def test_a_card_that_is_overtaken_twice_is_reported(
    world: World, inside: Inside, monkeypatch: pytest.MonkeyPatch
) -> None:
    mint = Repository.replace_card_tokens

    def then_another_job_mints(
        repo: Repository, draft_id: str, rev: int, content_hash: str, tokens: Any
    ) -> None:
        mint(repo, draft_id, rev, content_hash, tokens)
        others = [(action, token[::-1]) for action, token in tokens]
        mint(repo, draft_id, rev, content_hash, others)

    monkeypatch.setattr(Repository, "replace_card_tokens", then_another_job_mints)
    assert inside("send_cards", DRY_RUN="false")[0] == 1
    *drawn, alert = world.cards()
    assert len(drawn) == 2
    assert alert["text"].startswith("The card of a new draft may be missing: card:stale")


def test_a_draft_that_was_cancelled_untold_promises_no_card(
    world: World, inside: Inside, draft: str
) -> None:
    # The project changed its currency, so the draft cannot be offered any more.
    world.admin.execute("UPDATE projects SET currency = 'EUR'")
    world.telegram.queue("sendMessage", TelegramReply(status=400, body={"ok": False}))
    assert inside("send_cards", DRY_RUN="false")[0] == 1
    assert world.rows("SELECT id::text, status FROM drafts") == [(draft, "cancelled")]
    alert = world.cards()[-1]["text"]
    assert alert.startswith("A new draft was cancelled")
    assert "sends it" not in alert


def test_a_cancelled_draft_is_told_even_if_the_database_is_lost_after_it(
    world: World, inside: Inside, draft: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    with world.admin.transaction():
        mcp_draft(Repository(world.admin), world.admin, project_id=7)
        reset_role(world.admin)
    # The first draft cannot be offered any more, and its notice is refused.
    world.admin.execute("UPDATE projects SET currency = 'EUR' WHERE id <> 7")
    world.telegram.queue("sendMessage", TelegramReply(status=400, body={"ok": False}))
    mint = Repository.replace_card_tokens

    def cut_first(repo: Repository, *given: Any) -> None:
        world.cut_connection()
        mint(repo, *given)

    monkeypatch.setattr(Repository, "replace_card_tokens", cut_first)
    assert inside("send_cards", DRY_RUN="false")[0] == 1
    states = dict(world.rows("SELECT id::text, status FROM drafts"))
    assert states.pop(draft) == "cancelled"
    assert list(states.values()) == ["awaiting_approval"]
    alert = world.cards()[-1]["text"]
    assert alert.startswith("The card of a new draft may be missing: store:")
    assert "A new draft was cancelled" in alert


def test_an_unreachable_database_is_told(world: World, inside: Inside) -> None:
    assert inside("send_cards", FA_DATABASE_URL=NOWHERE)[0] == 1
    (alert,) = world.cards()
    assert alert["text"].startswith("The card of a new draft may be missing: store:")


@pytest.mark.parametrize(
    ("name", "value"),
    [("FA_DATABASE_URL", None), ("DRY_RUN", "no"), ("GITHUB_OUTPUT", "."), ("FA_CONFIG", "none")],
)
def test_a_wrong_setting_stops_before_anything_is_sent(
    world: World, inside: Inside, name: str, value: str | None
) -> None:
    code, printed = inside("send_cards", **{name: value})
    assert (code, world.telegram.calls) == (2, [])
    assert printed.startswith("configuration: ")
