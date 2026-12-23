"""Typed answers of the owner against the real schema, as the decide job (fa_approver)."""

from __future__ import annotations

import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from functools import partial
from typing import Any, LiteralString

import psycopg
import pytest

from freelancer_agent.domain.owner_edits import (
    BidRevision,
    EditProblem,
    EditRefusal,
    edit_price,
    edit_text,
)
from freelancer_agent.store.decisions import Answer, AnswerResult, DecisionRepository, TapResult
from freelancer_agent.store.repository import StoreError
from freelancer_agent.telegram.render import Action
from freelancer_agent.telegram.tokens import mint_token_set
from tests.e2e.test_store_decisions import (
    CHAT,
    HASH,
    Conn,
    approver_login,
    as_owner,
    card,
    rows,
    tap,
    unused,
)
from tests.fixtures.drafts import insert_open_draft
from tests.fixtures.hourly_world import World, server, world

__all__ = ["server", "world"]

PROMPT = 900
TEXT = "I have built scrapers like this one and can start today. " * 5 + "Shall we talk?"
STATE = "SELECT status, current_rev FROM drafts"
OPEN = "SELECT count(*) FROM pending_prompts WHERE consumed_at IS NULL"


@pytest.fixture
def repo(db: Conn) -> DecisionRepository:
    return DecisionRepository(db)


def edit(typed: str) -> Callable[[Action, BidRevision], BidRevision | EditRefusal]:
    def apply(action: Action, current: BidRevision) -> BidRevision | EditRefusal:
        if action is Action.EDIT_PRICE:
            return edit_price(current, typed)
        return edit_text(current, typed, ())

    return apply


def prompt(
    db: Conn, repo: DecisionRepository, action: Action = Action.EDIT_PRICE
) -> tuple[str, dict[Action, str]]:
    """A card whose owner tapped an edit and was asked for the new value."""
    draft_id, hashes = card(db)
    prompt_id = repo.apply_tap(tap(hashes[action])).prompt_id
    assert prompt_id is not None
    repo.prompt_sent(prompt_id, PROMPT)
    return draft_id, hashes


def answer(update_id: int = 2, **changes: int) -> Answer:
    ids = {"chat_id": CHAT, "prompt_message_id": PROMPT, "github_run_id": 78} | changes
    return Answer(update_id, **ids)


def test_a_new_price_is_a_new_revision_that_still_needs_a_tap(
    db: Conn, repo: DecisionRepository
) -> None:
    draft_id, hashes = prompt(db, repo)
    done = repo.apply_answer(answer(), edit("200 7"))
    assert (done.result, done.draft_id, done.action) == (
        AnswerResult.EDITED,
        draft_id,
        Action.EDIT_PRICE,
    )
    assert done.current is not None
    new_hash = done.current.content_hash()
    assert rows(
        db,
        "SELECT rev, amount_minor, currency, period_days, text, author, content_hash,"
        " floor_minor, ceiling_minor, exchange_rate::int FROM draft_revisions WHERE rev = 2",
    ) == [(2, 20000, "USD", 7, "A proposal.", "owner", new_hash, 3000, 37500, 1)]
    assert rows(db, STATE) == [("awaiting_approval", 2)]
    # The old card is dead, and the same prompt takes no second answer.
    assert (unused(db), rows(db, OPEN)) == (0, [(0,)])
    assert repo.apply_tap(tap(hashes[Action.APPROVE], 3)).result == TapResult.OUTDATED
    assert repo.apply_answer(answer(4), edit("210")).result == AnswerResult.OUTDATED
    assert rows(db, "SELECT * FROM approvals") == []
    ((actor, details),) = rows(
        db, "SELECT actor, details FROM audit_log WHERE event = 'answer_edit_price'"
    )
    assert (actor, details) == (
        "owner",
        {"update_id": 2, "github_run_id": 78, "rev": 2, "content_hash": new_hash},
    )


def test_a_new_text_keeps_the_price(db: Conn, repo: DecisionRepository) -> None:
    prompt(db, repo, Action.EDIT_TEXT)
    assert repo.apply_answer(answer(), edit(TEXT)).result == AnswerResult.EDITED
    assert rows(
        db, "SELECT rev, amount_minor, period_days, text FROM draft_revisions ORDER BY rev"
    ) == [(1, 12000, 3, "A proposal."), (2, 12000, 3, TEXT)]


@pytest.mark.parametrize(
    ("action", "typed", "kept"),
    [
        (Action.EDIT_TEXT, TEXT, True),
        (Action.EDIT_PRICE, "120.00 9", True),
        (Action.EDIT_PRICE, "200", False),
    ],
)
def test_a_price_counts_as_adjusted_until_the_owner_sets_one(
    db: Conn, repo: DecisionRepository, action: Action, typed: str, kept: bool
) -> None:
    prompt(db, repo, action)
    # Revisions cannot be changed; only the owner of the table can prepare one.
    as_owner(
        db,
        "ALTER TABLE draft_revisions DISABLE TRIGGER USER;"
        """ UPDATE draft_revisions SET policy_adjustments = '["raised"]';"""
        " ALTER TABLE draft_revisions ENABLE TRIGGER USER",
    )
    assert repo.apply_answer(answer(), edit(typed)).result == AnswerResult.EDITED
    adjusted = "SELECT policy_adjustments FROM draft_revisions WHERE rev = 2"
    assert rows(db, adjusted) == [(["raised"] if kept else [],)]


def test_a_refused_answer_can_be_corrected(db: Conn, repo: DecisionRepository) -> None:
    prompt(db, repo)
    refused = repo.apply_answer(answer(), edit("20"))
    assert refused.result == AnswerResult.REFUSED
    assert refused.refusal == EditRefusal(EditProblem.BELOW_FLOOR)
    assert refused.current is not None
    assert refused.current.floor_minor == 3000
    assert rows(db, STATE) == [("awaiting_approval", 1)]
    noted = "SELECT details->>'problem' FROM audit_log WHERE event = 'answer_refused'"
    assert rows(db, noted) == [("below_floor",)]
    # The other buttons still work too.
    assert unused(db) == 3
    assert repo.apply_answer(answer(3), edit("200")).result == AnswerResult.EDITED


def test_a_repeated_answer_does_nothing(db: Conn, repo: DecisionRepository) -> None:
    prompt(db, repo)
    assert repo.apply_answer(answer(), edit("200")).result == AnswerResult.EDITED
    assert repo.apply_answer(answer(), edit("210")).result == AnswerResult.DUPLICATE
    assert rows(db, STATE) == [("awaiting_approval", 2)]
    seen = "SELECT update_id, kind FROM telegram_updates ORDER BY update_id"
    assert rows(db, seen) == [(2, "reply"), (501, "callback")]


@pytest.mark.parametrize("action", [Action.APPROVE, Action.REJECT, Action.EDIT_TEXT])
def test_a_forged_answer_cannot_use_up_the_number_of_a_tap(
    db: Conn, repo: DecisionRepository, action: Action
) -> None:
    """The numbers count up and those of messages can be guessed, so anyone who can start
    the job can answer an open question under the number of the next tap."""
    prompt(db, repo)
    assert repo.apply_answer(answer(777), edit("200 7")).result == AnswerResult.EDITED
    draft_id, hashes = card(db, project_id=2)
    done = repo.apply_tap(tap(hashes[action], 777))
    assert (done.result.value, done.draft_id) == (
        {Action.APPROVE: "approved", Action.REJECT: "rejected"}.get(action, action.value),
        draft_id,
    )
    # A second delivery still decides nothing.
    assert repo.apply_tap(tap(hashes[action], 777)).result == TapResult.OUTDATED


def test_an_answer_to_an_open_question_counts_whatever_its_number(
    db: Conn, repo: DecisionRepository
) -> None:
    prompt(db, repo)
    assert repo.apply_answer(answer(777), edit("200")).result == AnswerResult.EDITED
    _, hashes = card(db, project_id=2)
    prompt_id = repo.apply_tap(tap(hashes[Action.EDIT_PRICE], 778)).prompt_id
    assert prompt_id is not None
    repo.prompt_sent(prompt_id, PROMPT + 1)
    real = answer(777, prompt_message_id=PROMPT + 1)
    assert repo.apply_answer(real, edit("210")).result == AnswerResult.EDITED
    assert repo.apply_answer(real, edit("220")).result == AnswerResult.DUPLICATE
    assert rows(db, STATE) == [("awaiting_approval", 2), ("awaiting_approval", 2)]


def test_an_answer_that_changes_nothing_uses_up_no_number(
    db: Conn, repo: DecisionRepository
) -> None:
    """As for taps: whoever forges an event knows the numbers of the next real ones."""
    _, hashes = prompt(db, repo)
    assert repo.apply_answer(answer(2), edit("20")).result == AnswerResult.REFUSED
    no_prompt = answer(3, prompt_message_id=901)
    assert repo.apply_answer(no_prompt, edit("200")).result == AnswerResult.NO_PROMPT
    assert repo.apply_answer(answer(2), edit("200")).result == AnswerResult.EDITED
    assert repo.apply_answer(answer(4), edit("210")).result == AnswerResult.OUTDATED
    for update_id in (3, 4):
        done = repo.apply_tap(tap(hashes[Action.APPROVE], update_id))
        assert done.result == TapResult.OUTDATED


@pytest.mark.parametrize("changes", [{"prompt_message_id": 901}, {"chat_id": 43}])
def test_a_reply_to_another_message_is_no_answer(
    db: Conn, repo: DecisionRepository, changes: dict[str, int]
) -> None:
    prompt(db, repo)
    assert repo.apply_answer(answer(**changes), edit("200")).result == AnswerResult.NO_PROMPT
    assert (rows(db, STATE), rows(db, OPEN)) == ([("awaiting_approval", 1)], [(1,)])


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE pending_prompts SET expires_at = now() - interval '1 second'",
        "UPDATE pending_prompts SET consumed_at = now()",
        "UPDATE drafts SET expires_at = now() - interval '1 second'",
        "UPDATE drafts SET status = 'cancelled'",
        # A chat reply has no price; its edits are not these.
        "UPDATE drafts SET kind = 'reply', thread_id = 5",
        "INSERT INTO draft_revisions (draft_id, rev, amount_minor, currency, period_days, text,"
        " content_hash, author, floor_minor, ceiling_minor, exchange_rate)"
        " SELECT draft_id, 2, 13000, currency, 3, text, repeat('b', 64), 'owner', floor_minor,"
        " ceiling_minor, exchange_rate FROM draft_revisions;"
        " UPDATE drafts SET current_rev = 2",
    ],
)
def test_a_late_answer_changes_nothing(
    db: Conn, repo: DecisionRepository, change: LiteralString
) -> None:
    draft_id, _ = prompt(db, repo)
    as_owner(db, change)
    before = rows(db, STATE)
    done = repo.apply_answer(answer(), edit("200"))
    assert (done.result, done.draft_id) == (AnswerResult.OUTDATED, draft_id)
    assert rows(db, STATE) == before
    noted = "SELECT draft_id::text FROM audit_log WHERE event = 'answer_outdated'"
    assert rows(db, noted) == [(draft_id,)]


def test_a_decision_closes_the_open_prompt(db: Conn, repo: DecisionRepository) -> None:
    _, hashes = prompt(db, repo)
    assert repo.apply_tap(tap(hashes[Action.APPROVE], 2)).result == TapResult.APPROVED
    assert rows(db, OPEN) == [(0,)]
    assert repo.apply_answer(answer(3), edit("200")).result == AnswerResult.OUTDATED


def test_a_prompt_that_was_never_sent_brings_the_card_back(
    db: Conn, repo: DecisionRepository
) -> None:
    draft_id, hashes = card(db)
    prompt_id = repo.apply_tap(tap(hashes[Action.EDIT_TEXT])).prompt_id
    assert prompt_id is not None
    as_owner(
        db,
        "UPDATE drafts SET telegram_chat_id = 42, telegram_message_id = 7;"
        " UPDATE projects SET title = 'Scraper'",
    )
    assert repo.drafts_needing_cards(5) == []
    repo.prompt_not_sent(prompt_id)
    assert (unused(db), rows(db, OPEN)) == (0, [(0,)])
    assert repo.drafts_needing_cards(5) == [draft_id]


def test_a_late_failure_to_ask_spares_the_new_card_and_its_question(
    db: Conn, repo: DecisionRepository
) -> None:
    draft_id, hashes = card(db)
    slow = repo.apply_tap(tap(hashes[Action.EDIT_TEXT])).prompt_id
    assert slow is not None
    as_owner(db, "UPDATE pending_prompts SET created_at = now() - interval '11 minutes'")
    fresh = mint_token_set().hashes
    pairs = [(action.value, digest) for action, digest in fresh.items()]
    repo.replace_card_tokens(draft_id, 1, HASH, pairs)
    newer = repo.apply_tap(tap(fresh[Action.EDIT_PRICE], 502)).prompt_id
    assert newer is not None
    repo.prompt_sent(newer, PROMPT)
    repo.prompt_not_sent(slow)
    assert (unused(db), rows(db, OPEN)) == (3, [(1,)])
    assert repo.apply_answer(answer(), edit("200")).result == AnswerResult.EDITED


LEFT_BEHIND = [
    (
        "UPDATE pending_prompts SET expires_at = now() - interval '1 second'",
        AnswerResult.OUTDATED,
    ),
    # The job that asked died before it stored the message.
    (
        "UPDATE pending_prompts SET prompt_message_id = NULL,"
        " created_at = now() - interval '11 minutes'",
        AnswerResult.NO_PROMPT,
    ),
]


@pytest.mark.parametrize(("change", "late"), LEFT_BEHIND)
def test_a_question_left_behind_brings_its_button_back(
    db: Conn, repo: DecisionRepository, change: LiteralString, late: AnswerResult
) -> None:
    draft_id, _ = prompt(db, repo)
    as_owner(
        db,
        "UPDATE drafts SET telegram_chat_id = 42, telegram_message_id = 7;"
        " UPDATE projects SET title = 'Scraper'",
    )
    assert repo.drafts_needing_cards(5) == []
    as_owner(db, change)
    assert repo.drafts_needing_cards(5) == [draft_id]
    # The new card closes that question, so the next run has nothing left to do.
    fresh = [(action.value, digest) for action, digest in mint_token_set().hashes.items()]
    repo.replace_card_tokens(draft_id, 1, HASH, fresh)
    as_owner(db, "UPDATE drafts SET telegram_message_id = 7")
    assert (unused(db), rows(db, OPEN)) == (4, [(0,)])
    assert repo.drafts_needing_cards(5) == []
    assert repo.apply_answer(answer(), edit("200")).result == late
    assert rows(db, STATE) == [("awaiting_approval", 1)]


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE pending_prompts SET created_at = now() - interval '59 minutes'",
        # The job that asks is still at it.
        "UPDATE pending_prompts SET prompt_message_id = NULL",
    ],
)
def test_a_new_card_keeps_a_question_that_can_still_be_answered(
    db: Conn, repo: DecisionRepository, change: LiteralString
) -> None:
    draft_id, _ = prompt(db, repo)
    as_owner(
        db,
        "UPDATE drafts SET telegram_chat_id = 42, telegram_message_id = 7;"
        " UPDATE projects SET title = 'Scraper'",
    )
    as_owner(db, change)
    assert repo.drafts_needing_cards(5) == []
    fresh = [(action.value, digest) for action, digest in mint_token_set().hashes.items()]
    repo.replace_card_tokens(draft_id, 1, HASH, fresh)
    assert rows(db, OPEN) == [(1,)]


@pytest.mark.parametrize(
    "wrong",
    [
        {"draft_id": "other"},
        {"project_id": 99},
        {"rev": 3},
        {"currency": "EUR"},
        {"floor_minor": 1},
        {"ceiling_minor": 10_000_000},
    ],
)
def test_an_edit_can_change_nothing_but_the_offer(
    db: Conn, repo: DecisionRepository, wrong: dict[str, Any]
) -> None:
    prompt(db, repo)
    other, _ = card(db, project_id=2)
    changes = {"draft_id": other} if "draft_id" in wrong else wrong

    def broken(_: Action, current: BidRevision) -> BidRevision:
        edited = edit_price(current, "200")
        assert isinstance(edited, BidRevision)
        return replace(edited, **changes)

    with pytest.raises(ValueError, match="only the price"):
        repo.apply_answer(answer(), broken)
    assert rows(db, STATE) == [("awaiting_approval", 1)] * 2
    assert rows(db, "SELECT count(*) FROM draft_revisions") == [(2,)]
    assert (rows(db, OPEN), unused(db)) == ([(1,)], 7)


def test_a_question_is_sent_once(db: Conn, repo: DecisionRepository) -> None:
    prompt(db, repo)
    ((prompt_id,),) = rows(db, "SELECT id::text FROM pending_prompts")
    for unknown in (prompt_id, "00000000-0000-0000-0000-000000000000"):
        with pytest.raises(ValueError, match="unknown or was sent"):
            repo.prompt_sent(unknown, PROMPT + 1)
    assert repo.apply_answer(answer(), edit("200")).result == AnswerResult.EDITED


def test_a_failure_takes_everything_back(db: Conn, repo: DecisionRepository) -> None:
    prompt(db, repo)
    as_owner(
        db,
        "CREATE FUNCTION refuse() RETURNS trigger LANGUAGE plpgsql AS"
        " $$ BEGIN RAISE EXCEPTION 'no'; END $$;"
        " CREATE TRIGGER refuse BEFORE INSERT ON audit_log FOR EACH ROW"
        " WHEN (NEW.event = 'answer_edit_price') EXECUTE FUNCTION refuse()",
    )
    with pytest.raises(StoreError):
        repo.apply_answer(answer(), edit("200"))
    assert (rows(db, STATE), rows(db, OPEN)) == ([("awaiting_approval", 1)], [(1,)])
    assert (unused(db), rows(db, "SELECT count(*) FROM draft_revisions")) == (3, [(1,)])
    as_owner(db, "DROP FUNCTION refuse CASCADE")
    assert repo.apply_answer(answer(), edit("200")).result == AnswerResult.EDITED


@pytest.mark.parametrize("name", ["chat_id", "prompt_message_id", "github_run_id"])
def test_an_impossible_id_is_refused(name: str) -> None:
    make = partial(answer, **{name: 0})
    with pytest.raises(ValueError, match="positive"):
        make()


@pytest.mark.parametrize(
    ("second", "result"), [(2, AnswerResult.DUPLICATE), (3, AnswerResult.OUTDATED)]
)
def test_two_answers_at_once_make_one_revision(
    world: World, second: int, result: AnswerResult
) -> None:
    """The same delivery twice, or two answers; each from a job of its own."""
    approver = approver_login(world)
    with world.admin.transaction():
        draft_id = insert_open_draft(world.admin, 1, "awaiting_approval")
        world.admin.execute(
            "INSERT INTO pending_prompts (chat_id, prompt_message_id, draft_id, rev, action,"
            " expires_at) VALUES (%s, %s, %s, 1, 'edit_price', now() + interval '1 hour')",
            (CHAT, PROMPT, draft_id),
        )

    def send(update_id: int) -> AnswerResult:
        with psycopg.connect(approver, autocommit=True) as db:
            typed = edit(str(200 + update_id))
            return DecisionRepository(db).apply_answer(answer(update_id), typed).result

    waiting = (
        "SELECT count(*) FROM pg_stat_activity"
        " WHERE usename = 'approver' AND wait_event_type = 'Lock'"
    )
    with ThreadPoolExecutor(2) as pool:
        with world.admin.transaction():
            world.admin.execute("SELECT 1 FROM drafts FOR UPDATE")
            sent = [pool.submit(send, 2), pool.submit(send, second)]
            deadline = time.monotonic() + 15
            while rows(world.admin, waiting) != [(2,)]:
                assert time.monotonic() < deadline, "both answers should wait for the draft"
                # The view is a snapshot, kept until the transaction ends or this.
                world.admin.execute("SELECT pg_stat_clear_snapshot()")
                time.sleep(0.02)
        results = {one.result() for one in sent}
    assert results == {AnswerResult.EDITED, result}
    assert rows(world.admin, "SELECT count(*), max(rev) FROM draft_revisions") == [(2, 2)]
    assert rows(world.admin, "SELECT count(*) FROM telegram_updates") == [(1,)]
