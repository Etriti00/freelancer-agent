"""One Telegram event from its JSON to what the owner sees, as the decide job runs it."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any, LiteralString

import psycopg
import pytest

from freelancer_agent.pipeline import decide
from freelancer_agent.pipeline.cards import CardResult, CardsService
from freelancer_agent.pipeline.decide import Decided, Decider
from freelancer_agent.store.decisions import DecisionRepository
from freelancer_agent.telegram.client import TelegramClient
from freelancer_agent.telegram.event import TapEvent, read_event
from freelancer_agent.telegram.render import Action
from freelancer_agent.telegram.tokens import mint_token_set
from tests.e2e.test_pipeline_cards import PROPOSAL, Conn, new_draft
from tests.e2e.test_store_decisions import approver_login
from tests.e2e.test_store_repository import one
from tests.fixtures.drafts import HASH, insert_open_draft
from tests.fixtures.hourly_world import World, server, world
from tests.fixtures.llm_service import Sleeps
from tests.fixtures.postgres import as_role, reset_role
from tests.fixtures.telegram_stub import (
    BOT_TOKEN,
    OWNER_CHAT_ID,
    StubTelegram,
    TelegramReply,
    api_error,
)

__all__ = ["server", "world"]

REFUSED = api_error(400, "Bad Request: message can't be edited")
BLOCKED = api_error(403, "bot was blocked by the user")
# An error page from in front of Telegram, which may have done what was asked.
UNCLEAR = TelegramReply(status=502, raw=b"<html>Bad Gateway")
# The draft expires in the transaction of the owner's act, after that was accepted.
EXPIRES_MEANWHILE = """
    CREATE FUNCTION expire() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER AS
    $$ BEGIN UPDATE drafts SET expires_at = clock_timestamp(); RETURN NULL; END $$;
    CREATE TRIGGER expire AFTER INSERT ON telegram_updates
    FOR EACH ROW EXECUTE FUNCTION expire()"""
# From the audit entry on, the last step of an accepted answer, the job reads no draft.
REFUSED_MEANWHILE = """
    CREATE FUNCTION refuse() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER AS
    $$ BEGIN REVOKE SELECT ON drafts FROM fa_approver; RETURN NULL; END $$;
    CREATE TRIGGER refuse AFTER INSERT ON audit_log
    FOR EACH ROW EXECUTE FUNCTION refuse()"""


@dataclass
class Desk:
    """The owner at the phone: sees messages, taps buttons, replies."""

    db: Conn
    telegram: StubTelegram
    repo: DecisionRepository
    cards: CardsService
    decider: Decider
    submits: list[str] = field(default_factory=list[str])
    submit_code: str | None = None
    submits_that_work: int = 0
    updates: int = 500

    def send(self, *, update_id: int | None = None, **event: Any) -> Decided:
        self.updates += 1
        ids = {"update_id": update_id or self.updates, "message_id": 7}
        raw = json.dumps(ids | {"from_id": OWNER_CHAT_ID, "chat_id": OWNER_CHAT_ID} | event)
        return self.decider.handle(read_event(raw, OWNER_CHAT_ID))

    def tap(self, token: str, message_id: int = 101, **more: Any) -> Decided:
        return self.send(kind="callback", token=token, message_id=message_id, **more)

    def reply(self, text: str, to: int, **more: Any) -> Decided:
        return self.send(kind="message", text=text, reply_to_message_id=to, **more)

    def show(self) -> str:
        reset_role(self.db)
        as_role(self.db, "fa_drafter")
        draft_id = new_draft(self.repo)
        assert self.cards.show(draft_id).result is CardResult.SENT
        reset_role(self.db)
        as_role(self.db, "fa_approver")
        return draft_id

    @property
    def last(self) -> dict[str, Any]:
        return self.telegram.calls[-1].body

    def button(self, label: str, at: int = -1) -> str:
        keyboard = self.telegram.calls[at].body["reply_markup"]["inline_keyboard"]
        (data,) = [b["callback_data"] for row in keyboard for b in row if b["text"] == label]
        return data.removeprefix("t:")

    def prepare(self, statement: LiteralString) -> None:
        """Something the job itself could not do."""
        reset_role(self.db)
        self.db.execute(statement)
        as_role(self.db, "fa_approver")

    def methods(self) -> list[str]:
        return [call.method for call in self.telegram.calls]

    def draft(self) -> tuple[Any, ...]:
        return one(self.db, "SELECT status, current_rev FROM drafts")


@pytest.fixture
def desk(db: Conn, telegram_stub: StubTelegram, submits_on: bool) -> Desk:
    client = TelegramClient(BOT_TOKEN, OWNER_CHAT_ID, base_url=telegram_stub.base_url)
    repo, sleeps = DecisionRepository(db), Sleeps()
    cards = CardsService(repo, client, (), sleep=sleeps)

    def start(draft_id: str) -> str | None:
        found.submits.append(draft_id)
        return found.submit_code if len(found.submits) > found.submits_that_work else None

    decider = Decider(
        repo,
        cards,
        client,
        links=(),
        draft_ttl=timedelta(hours=12),
        github_run_id=77,
        start_submit=start if submits_on else None,
        sleep=sleeps,
    )
    as_role(db, "fa_approver")
    found = Desk(db, telegram_stub, repo, cards, decider)
    return found


@pytest.fixture
def submits_on() -> bool:
    return True


@pytest.mark.parametrize(
    ("label", "outcome", "status", "note"),
    [
        ("Approve", "tap_approved", "approved", "Approved"),
        ("Reject", "tap_rejected", "rejected", "Rejected"),
    ],
)
def test_a_decision_is_stored_and_shown_on_the_card(
    desk: Desk, label: str, outcome: str, status: str, note: str
) -> None:
    draft_id = desk.show()
    token = desk.button(label)
    done = desk.tap(token)
    assert done == Decided(outcome, draft_id if status == "approved" else None)
    assert desk.draft() == (status, 1)
    assert desk.methods() == ["sendMessage", "editMessageText"]
    assert desk.last["message_id"] == 101
    assert f"\nStatus: {note}\n" in desk.last["text"]
    assert desk.last["reply_markup"] == {"inline_keyboard": []}
    # Telegram delivers it again: nothing is said or decided twice.
    assert desk.tap(token, update_id=desk.updates) == Decided("tap_duplicate")
    assert len(desk.telegram.calls) == 2


def test_the_owner_hears_of_a_decision_the_card_cannot_show(desk: Desk) -> None:
    draft_id = desk.show()
    token = desk.button("Approve")
    desk.telegram.queue("editMessageText", REFUSED)
    assert desk.tap(token) == Decided("tap_approved", draft_id, (), "send_failed:api_400")
    assert desk.last["text"] == (
        "Approved. The card may not show it, but its buttons no longer work."
    )
    assert desk.draft() == ("approved", 1)


def test_an_approval_counts_even_if_telegram_is_gone(desk: Desk) -> None:
    draft_id = desk.show()
    token = desk.button("Approve")
    desk.telegram.queue("editMessageText", REFUSED)
    desk.telegram.queue("sendMessage", BLOCKED)
    assert desk.tap(token) == Decided(
        "tap_approved", draft_id, ("message:api_403",), "send_failed:api_400"
    )
    assert desk.draft() == ("approved", 1)


def test_an_approval_counts_even_if_the_database_then_refuses_the_card(desk: Desk) -> None:
    draft_id = desk.show()
    token = desk.button("Approve")
    # Only the card needs the client, the approval does not.
    desk.prepare("REVOKE SELECT ON clients FROM fa_approver")
    assert desk.tap(token) == Decided("tap_approved", draft_id, (), "store_failed:42501")
    assert desk.last["text"].startswith("Approved. The card may not show it")
    assert desk.draft() == ("approved", 1)


def test_a_draft_that_ends_during_the_tap_is_not_asked_about(desk: Desk) -> None:
    desk.show()
    desk.prepare(EXPIRES_MEANWHILE)
    assert desk.tap(desk.button("Change price")) == Decided("tap_edit_price")
    assert desk.last["text"] == decide.DRAFT_CHANGED
    assert "force_reply" not in desk.last["reply_markup"]


def test_a_database_error_after_the_tap_is_reported(desk: Desk) -> None:
    desk.show()
    desk.prepare("REVOKE SELECT ON draft_revisions FROM fa_approver")
    done = desk.tap(desk.button("Change price"))
    assert done == Decided("tap_edit_price", None, ("prompt:store:42501",))
    # The question without a message brings the card back later.
    assert one(desk.db, "SELECT count(*) FROM pending_prompts WHERE consumed_at IS NULL") == (1,)


@pytest.mark.parametrize(
    ("label", "typed", "shown", "hint"),
    [
        ("Change price", "9500 7", "9,500.00 INR", r"[0-9.]+ [0-9]+"),
        ("Edit text", PROPOSAL + " I can start today.", "I can start today.", "The whole.*"),
    ],
)
def test_an_edit_is_asked_for_answered_and_approved_on_the_new_card(
    desk: Desk, label: str, typed: str, shown: str, hint: str
) -> None:
    draft_id = desk.show()
    old = desk.button("Approve")
    assert desk.tap(desk.button(label)).faults == ()
    question = desk.last["reply_markup"]
    assert question["force_reply"] is True
    assert re.fullmatch(hint, question["input_field_placeholder"])
    assert desk.reply(typed, 102) == Decided("answer_edited")
    assert desk.draft() == ("awaiting_approval", 2)
    assert (desk.methods()[-1], desk.last["message_id"]) == ("editMessageText", 101)
    assert shown in desk.last["text"]
    new = desk.button("Approve")
    # The same answer again, and a second one: one revision, one card.
    calls = len(desk.telegram.calls)
    assert desk.reply(typed, 102, update_id=desk.updates).outcome == "answer_duplicate"
    assert len(desk.telegram.calls) == calls
    assert desk.reply("9600", 102).outcome == "answer_outdated"
    assert desk.last["text"] == decide.ANSWER_OUTDATED
    assert desk.tap(old).outcome == "tap_outdated"
    assert desk.last["text"] == decide.DRAFT_CHANGED
    assert desk.draft() == ("awaiting_approval", 2)
    assert desk.tap(new) == Decided("tap_approved", draft_id)
    assert one(desk.db, "SELECT rev FROM approvals") == (2,)


def test_a_refused_answer_says_why_and_may_be_corrected(desk: Desk) -> None:
    desk.show()
    desk.tap(desk.button("Change price"))
    assert desk.reply("1,200", 102) == Decided("answer_refused")
    assert "not clear as a price" in desk.last["text"]
    assert desk.draft() == ("awaiting_approval", 1)
    assert desk.reply("9500", 102) == Decided("answer_edited")


@pytest.mark.parametrize(
    ("replies", "problem"),
    [((REFUSED,), "send_failed:api_400"), ((UNCLEAR,) * 3, "send_unknown:http_502")],
)
def test_a_new_card_is_announced_when_the_old_one_cannot_be_edited(
    desk: Desk, replies: tuple[TelegramReply, ...], problem: str
) -> None:
    desk.show()
    old = desk.button("Approve")
    desk.tap(desk.button("Change price"))
    desk.telegram.queue("editMessageText", *replies)
    assert desk.reply("9500", 102) == Decided("answer_edited", None, (), problem)
    assert desk.last["text"] == (
        "Your change is saved. If the card still shows the old bid, its buttons no longer work."
        " A new card comes with the next hourly run, unless you decide before that."
    )
    assert len(desk.repo.drafts_needing_cards(5)) == 1
    # The edit may have arrived after all, and what it shows may be approved.
    new = desk.button("Approve", desk.methods().index("editMessageText"))
    assert desk.tap(old).outcome == "tap_outdated"
    assert desk.tap(new).outcome == "tap_approved"
    assert desk.repo.drafts_needing_cards(5) == []


@pytest.mark.parametrize(
    ("change", "problem", "words"),
    [
        (EXPIRES_MEANWHILE, "not_waiting", decide.DRAFT_CHANGED),
        (
            "UPDATE projects SET currency = 'EUR'",
            "skipped:currency_mismatch",
            "But it cannot be shown on a card."
            " The next hourly run closes this draft and tells you why.",
        ),
    ],
)
def test_no_new_card_is_promised_when_none_comes(
    desk: Desk, change: LiteralString, problem: str, words: str
) -> None:
    desk.show()
    desk.tap(desk.button("Change price"))
    desk.prepare(change)
    assert desk.reply("9500", 102) == Decided("answer_edited", None, (), problem)
    assert desk.last["text"] == f"Your change is saved. {words}"
    assert desk.draft()[1] == 2


@pytest.mark.parametrize(
    ("refuse", "words"),
    [
        (
            "REVOKE SELECT ON clients FROM fa_approver",
            "A new card comes with the next hourly run, unless you decide before that.",
        ),
        (REFUSED_MEANWHILE, "Send /status to see how many bids wait for you."),
    ],
)
def test_an_answer_counts_even_if_the_database_then_refuses_the_card(
    desk: Desk, refuse: LiteralString, words: str
) -> None:
    desk.show()
    desk.tap(desk.button("Change price"))
    desk.prepare(refuse)
    assert desk.reply("9500", 102) == Decided("answer_edited", None, (), "store_failed:42501")
    assert desk.last["text"] == (
        "Your change is saved. If the card still shows the old bid, its buttons no longer work."
        f" {words}"
    )
    reset_role(desk.db)
    assert desk.draft() == ("awaiting_approval", 2)


def test_a_question_that_cannot_be_sent_gives_the_card_back(desk: Desk) -> None:
    desk.show()
    token = desk.button("Change price")
    desk.telegram.queue("sendMessage", *[api_error(500, "x")] * 3)
    assert desk.tap(token) == Decided("tap_edit_price", None, ("prompt:api_500",))
    assert desk.methods().count("sendMessage") == 4
    assert one(desk.db, "SELECT count(*) FROM pending_prompts WHERE consumed_at IS NULL") == (0,)
    assert len(desk.repo.drafts_needing_cards(5)) == 1


def test_a_question_that_may_have_arrived_is_not_asked_twice(desk: Desk) -> None:
    draft_id = desk.show()
    token, approve = desk.button("Edit text"), desk.button("Approve")
    desk.telegram.queue("sendMessage", UNCLEAR)
    assert desk.tap(token).faults == ("prompt:http_502",)
    assert desk.methods().count("sendMessage") == 2
    # Nobody can answer it, so the card comes back with all buttons, but not at once.
    assert desk.repo.drafts_needing_cards(5) == []
    desk.prepare("UPDATE pending_prompts SET created_at = now() - interval '11 minutes'")
    assert desk.repo.drafts_needing_cards(5) == [draft_id]
    # Until then the other buttons of the old card work.
    assert desk.tap(approve) == Decided("tap_approved", draft_id)


@pytest.mark.parametrize("token", ["A" * 22, "test"])
def test_a_forged_button_changes_no_message(desk: Desk, token: str) -> None:
    desk.show()
    done = desk.tap(token, message_id=101)
    assert done.outcome == ("nothing_to_do" if token == "test" else "tap_unknown_token")  # noqa: S105
    assert (len(desk.telegram.calls), desk.draft()) == (1, ("awaiting_approval", 1))


def test_a_reply_to_any_other_message_changes_nothing(desk: Desk) -> None:
    desk.show()
    assert desk.reply("9500", 101) == Decided("answer_no_prompt")
    assert desk.last["text"] == decide.NOT_A_QUESTION
    assert desk.draft() == ("awaiting_approval", 1)


def paused(desk: Desk) -> bool:
    return one(desk.db, "SELECT paused FROM runtime_state")[0]


def approved_drafts(desk: Desk) -> list[str]:
    fresh = insert_open_draft(desk.db, 1, "approved")
    insert_open_draft(desk.db, 2, "approved", approved_ago=timedelta(hours=13))
    insert_open_draft(desk.db, 3, "awaiting_approval")
    other = insert_open_draft(desk.db, 4, "approved")
    as_role(desk.db, "fa_approver")
    return [fresh, other]


def test_pause_and_resume_need_the_tap_and_resume_starts_what_waits(desk: Desk) -> None:
    waiting = approved_drafts(desk)
    assert desk.send(kind="message", text="/pause") == Decided("command_pause")
    assert not paused(desk)
    assert desk.tap(desk.button("Pause"), message_id=101) == Decided("tap_paused")
    assert paused(desk)
    assert desk.last["text"] == "The agent is paused. Send /resume to start it again."
    assert desk.last["message_id"] == 101
    desk.send(kind="message", text="/resume")
    assert (paused(desk), desk.submits) == (True, [])
    token = desk.button("Resume")
    assert desk.tap(token, message_id=102) == Decided("tap_resumed")
    assert (paused(desk), desk.submits) == (False, waiting)
    assert desk.last["text"] == (
        "The agent is no longer paused.\nSubmit requested for 2 bids.\nToo old to submit: 1 bid."
    )
    assert desk.tap(token, message_id=102).outcome == "tap_outdated"
    assert desk.last["text"] == decide.SWITCH_OUTDATED
    assert len(desk.submits) == 2


def resume(desk: Desk) -> Decided:
    desk.send(kind="message", text="/resume")
    return desk.tap(desk.button("Resume"))


@pytest.mark.parametrize(
    ("work", "words"),
    [
        (0, "Submit not requested for 2 bids. The next hourly run tries again.\n"),
        (
            1,
            "Submit requested for 1 bid.\n"
            "Submit not requested for 1 bid. The next hourly run tries again.\n",
        ),
    ],
)
def test_a_submit_that_cannot_be_started_is_reported_and_stops_the_rest(
    desk: Desk, work: int, words: str
) -> None:
    approved_drafts(desk)
    desk.submit_code, desk.submits_that_work = "http_403", work
    assert resume(desk) == Decided("tap_resumed", None, ("dispatch:http_403",))
    assert (len(desk.submits), paused(desk)) == (work + 1, False)
    assert desk.last["text"] == (
        f"The agent is no longer paused.\n{words}Too old to submit: 1 bid."
    )


def test_resume_says_when_nothing_waits(desk: Desk) -> None:
    assert resume(desk) == Decided("tap_resumed")
    assert desk.last["text"].endswith("\nNo approved bids are waiting.")


def test_resume_counts_even_if_the_approved_bids_cannot_be_read(desk: Desk) -> None:
    approved_drafts(desk)
    desk.prepare("REVOKE SELECT ON approvals FROM fa_approver")
    assert resume(desk) == Decided("tap_resumed", None, ("submits:store:42501",))
    assert (paused(desk), desk.submits) == (False, [])
    assert "could not be read" in desk.last["text"]


@pytest.mark.parametrize("submits_on", [False])
def test_resume_says_when_submits_are_off(desk: Desk) -> None:
    approved_drafts(desk)
    # The confirmation is gone from the chat, so the answer comes as a new message.
    desk.telegram.queue("editMessageText", REFUSED)
    assert resume(desk) == Decided("tap_resumed")
    assert desk.methods()[-1] == "sendMessage"
    assert "Submitting is switched off" in desk.last["text"]
    assert desk.submits == []


def test_no_message_is_sent_twice(desk: Desk) -> None:
    """Neither a new one, nor one beside an edit that may show already."""
    desk.telegram.queue("sendMessage", UNCLEAR)
    failed = desk.send(kind="message", text="/status")
    assert failed == Decided("command_status", None, ("message:http_502",))
    assert desk.methods() == ["sendMessage"]
    desk.telegram.queue("editMessageText", *[UNCLEAR] * 3)
    assert resume(desk) == Decided("tap_resumed", None, ("message:http_502",))
    assert desk.methods() == ["sendMessage"] * 2 + ["editMessageText"] * 3
    # Each event reports only its own faults.
    assert desk.send(kind="message", text="/status") == Decided("command_status")


def test_status_and_anything_else_change_nothing(desk: Desk) -> None:
    desk.show()
    assert desk.send(kind="message", text="/status") == Decided("command_status")
    assert "Bids waiting for you: 1\n" in desk.last["text"]
    calls = len(desk.telegram.calls)
    assert desk.send(kind="message", text="hello") == Decided("nothing_to_do")
    assert len(desk.telegram.calls) == calls
    assert desk.draft() == ("awaiting_approval", 1)
    assert one(desk.db, "SELECT count(*) FROM telegram_updates") == (0,)


@pytest.mark.parametrize(
    ("action", "stored"),
    [
        (Action.APPROVE, "approved"),
        (Action.REJECT, "rejected"),
        (Action.EDIT_PRICE, "awaiting_approval"),
    ],
)
def test_a_decision_is_committed_before_telegram_hears_of_it(
    world: World, action: Action, stored: str
) -> None:
    """Seen through a second connection, while Telegram still works on the message."""
    with world.admin.transaction():
        draft_id = insert_open_draft(world.admin, 1, "awaiting_approval")
    minted = mint_token_set()
    with psycopg.connect(world.runner_url.get_secret_value(), autocommit=True) as db:
        pairs = [(name.value, digest) for name, digest in minted.hashes.items()]
        DecisionRepository(db).replace_card_tokens(draft_id, 1, HASH, pairs)
    seen = (
        "SELECT d.status, t.used_at IS NOT NULL FROM drafts d"
        " JOIN approval_tokens t ON t.draft_id = d.id WHERE t.action = %s"
    )
    world.telegram.look = lambda: world.admin.execute(seen, (action.value,)).fetchone()
    with psycopg.connect(approver_login(world), autocommit=True) as db:
        repo = DecisionRepository(db)
        client = TelegramClient(BOT_TOKEN, OWNER_CHAT_ID, base_url=world.telegram.base_url)
        Decider(
            repo,
            CardsService(repo, client, ()),
            client,
            links=(),
            draft_ttl=timedelta(hours=12),
            github_run_id=77,
            start_submit=None,
        ).handle(TapEvent(501, 101, minted.hashes[action]))
    assert world.telegram.seen
    assert world.telegram.seen[0] == (stored, True)
