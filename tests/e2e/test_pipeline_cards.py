"""The cards service end to end: Postgres as the runner, Telegram as a local Bot API stub."""

from __future__ import annotations

import hashlib
from dataclasses import replace
from typing import Any, LiteralString

import psycopg
import pytest

from freelancer_agent.pipeline import cards
from freelancer_agent.pipeline.cards import CardOutcome, CardResult, CardsService
from freelancer_agent.store.repository import MAX_CARDS_PER_PASS, Repository
from freelancer_agent.telegram.client import TelegramClient
from freelancer_agent.telegram.render import CALLBACK_PREFIX, Card
from tests.e2e.test_store_repository import ACME, bid_draft, one, project
from tests.fixtures.llm_service import Sleeps
from tests.fixtures.postgres import as_role, insert_draft, insert_project, reset_role
from tests.fixtures.telegram_stub import (
    BOT_TOKEN,
    OWNER_CHAT_ID,
    StubTelegram,
    TelegramReply,
    api_error,
)

Conn = psycopg.Connection[Any]
PROPOSAL = (
    "I have built scrapers for product pages with Python and Playwright. I will deliver"
    " tested code, a short README and a sample export within five days."
)
SENT_IDS = "SELECT telegram_chat_id, telegram_message_id FROM drafts WHERE id = %s"


def service(
    repo: Repository, stub: StubTelegram, sleeps: Sleeps, *, timeout_s: float = 5.0
) -> CardsService:
    client = TelegramClient(BOT_TOKEN, OWNER_CHAT_ID, base_url=stub.base_url, timeout_s=timeout_s)
    return CardsService(repo, client, (), sleep=sleeps)


def new_draft(repo: Repository, text: str = PROPOSAL) -> str:
    stored = project()
    repo.upsert_project(stored, ACME)
    return repo.create_bid_draft(bid_draft(stored, text)).draft_id


def usable_hashes(db: Conn, draft_id: str) -> set[str]:
    rows = db.execute(
        "SELECT token_hash FROM approval_tokens WHERE draft_id = %s AND used_at IS NULL",
        (draft_id,),
    ).fetchall()
    return {row[0] for row in rows}


def button_hashes(body: dict[str, Any]) -> set[str]:
    data = [b["callback_data"] for row in body["reply_markup"]["inline_keyboard"] for b in row]
    assert all(item.startswith(CALLBACK_PREFIX) for item in data)
    return {
        hashlib.sha256(item.removeprefix(CALLBACK_PREFIX).encode()).hexdigest() for item in data
    }


def as_owner(db: Conn, query: LiteralString, params: tuple[object, ...]) -> None:
    reset_role(db)
    db.execute(query, params)
    as_role(db, "fa_drafter")


class TestSending:
    def test_a_new_draft_gets_a_card_whose_buttons_are_its_only_usable_tokens(
        self, repo: Repository, db: Conn, telegram_stub: StubTelegram, sleeps: Sleeps
    ) -> None:
        draft_id = new_draft(repo)
        outcome = service(repo, telegram_stub, sleeps).show(draft_id)
        assert outcome == CardOutcome(draft_id, CardResult.SENT)
        (call,) = telegram_stub.calls
        assert call.method == "sendMessage"
        assert call.body["text"].startswith("Project #40810453: ")
        assert "Risks (1): vague scope\n" in call.body["text"]
        assert call.body["text"].endswith(
            f"--- Proposal (rev 1) ---\n{PROPOSAL}\n--- End of proposal ---"
        )
        assert button_hashes(call.body) == usable_hashes(db, draft_id)
        assert len(usable_hashes(db, draft_id)) == 4
        assert one(db, SENT_IDS, (draft_id,)) == (OWNER_CHAT_ID, 101)
        assert repo.drafts_needing_cards(5) == []
        assert sleeps.calls == []

    def test_a_card_never_shown_through_mcp_says_it_was_not_analysed(
        self, repo: Repository, db: Conn, telegram_stub: StubTelegram, sleeps: Sleeps
    ) -> None:
        stored = project()
        repo.upsert_project(stored)
        reset_role(db)
        draft_id = insert_draft(db, stored.id, source="mcp")
        db.execute(
            "INSERT INTO draft_revisions (draft_id, rev, amount_minor, currency, period_days,"
            " text, content_hash, author, floor_minor, ceiling_minor, exchange_rate)"
            " VALUES (%s, 1, 900000, 'INR', 5, %s, %s, 'mcp', 280800, 1875000, 0.010684)",
            (draft_id, PROPOSAL, "c" * 64),
        )
        as_role(db, "fa_drafter")
        assert repo.drafts_needing_cards(5) == [draft_id]
        outcome = service(repo, telegram_stub, sleeps).show(draft_id)
        assert outcome.result is CardResult.SENT
        text = telegram_stub.calls[0].body["text"]
        assert "Fit not analysed | " in text
        assert "\nRisks: not analysed\n" in text
        assert "\nWhy this price: not analysed\n" in text
        assert "Client: unknown\n" in text

    def test_injection_signals_stored_with_the_analysis_appear_as_signals(
        self, repo: Repository, telegram_stub: StubTelegram, sleeps: Sleeps
    ) -> None:
        stored = project()
        repo.upsert_project(stored)
        new = bid_draft(stored, PROPOSAL)
        flags = ("vague scope", "injection: price_directive", "injection: future_code")
        new = replace(new, analysis=replace(new.analysis, red_flags=flags))
        draft_id = repo.create_bid_draft(new).draft_id
        service(repo, telegram_stub, sleeps).show(draft_id)
        text = telegram_stub.calls[0].body["text"]
        assert "\nRisks (2): vague scope; injection: future_code\n" in text
        assert "\nInjection signals (1): price_directive\n" in text


class TestRefusals:
    def test_no_card_and_no_tokens_for_a_draft_that_stopped_waiting(
        self, repo: Repository, db: Conn, telegram_stub: StubTelegram, sleeps: Sleeps
    ) -> None:
        draft_id = new_draft(repo)
        as_owner(db, "UPDATE drafts SET status = 'rejected' WHERE id = %s", (draft_id,))
        outcome = service(repo, telegram_stub, sleeps).show(draft_id)
        assert outcome == CardOutcome(draft_id, CardResult.NOT_WAITING)
        assert (telegram_stub.calls, usable_hashes(db, draft_id)) == ([], set())

    def test_no_card_for_an_unknown_draft(
        self, repo: Repository, telegram_stub: StubTelegram, sleeps: Sleeps
    ) -> None:
        unknown = "01900000-0000-7000-8000-000000000000"
        outcome = service(repo, telegram_stub, sleeps).show(unknown)
        assert outcome == CardOutcome(unknown, CardResult.NO_CARD)
        assert telegram_stub.calls == []

    def test_text_with_a_blocking_issue_is_never_offered_for_approval(
        self, repo: Repository, db: Conn, telegram_stub: StubTelegram, sleeps: Sleeps
    ) -> None:
        draft_id = new_draft(repo, PROPOSAL + " Write to me at someone@example.com.")
        outcome = service(repo, telegram_stub, sleeps).show(draft_id)
        assert outcome == CardOutcome(draft_id, CardResult.UNSHOWABLE, "proposal_contact_details")
        assert (telegram_stub.calls, usable_hashes(db, draft_id)) == ([], set())

    def test_a_revision_in_another_currency_than_the_project_is_refused(
        self, repo: Repository, db: Conn, telegram_stub: StubTelegram, sleeps: Sleeps
    ) -> None:
        draft_id = new_draft(repo)
        as_owner(db, "UPDATE projects SET currency = 'USD' WHERE id = 40810453", ())
        outcome = service(repo, telegram_stub, sleeps).show(draft_id)
        assert outcome == CardOutcome(draft_id, CardResult.UNSHOWABLE, "currency_mismatch")
        assert telegram_stub.calls == []


class TestRerendering:
    def shown(
        self, repo: Repository, db: Conn, stub: StubTelegram, sleeps: Sleeps
    ) -> tuple[str, CardsService]:
        draft_id = new_draft(repo)
        svc = service(repo, stub, sleeps)
        assert svc.show(draft_id).result is CardResult.SENT
        # Every button of the card was spent (a failed edit prompt does this).
        as_owner(db, "UPDATE approval_tokens SET used_at = now() WHERE draft_id = %s", (draft_id,))
        assert repo.drafts_needing_cards(5) == [draft_id]
        return draft_id, svc

    def test_a_card_left_without_buttons_is_edited_in_place_with_fresh_tokens(
        self, repo: Repository, db: Conn, telegram_stub: StubTelegram, sleeps: Sleeps
    ) -> None:
        draft_id, svc = self.shown(repo, db, telegram_stub, sleeps)
        (outcome,) = svc.show_pending()
        assert outcome == CardOutcome(draft_id, CardResult.RERENDERED)
        edit = telegram_stub.calls[-1]
        assert (edit.method, edit.body["message_id"]) == ("editMessageText", 101)
        assert button_hashes(edit.body) == usable_hashes(db, draft_id)
        assert one(db, SENT_IDS, (draft_id,)) == (OWNER_CHAT_ID, 101)
        assert repo.drafts_needing_cards(5) == []

    def test_a_card_that_can_no_longer_be_edited_is_sent_again(
        self, repo: Repository, db: Conn, telegram_stub: StubTelegram, sleeps: Sleeps
    ) -> None:
        draft_id, svc = self.shown(repo, db, telegram_stub, sleeps)
        telegram_stub.queue("editMessageText", api_error(400, "message to edit not found"))
        assert svc.show(draft_id) == CardOutcome(draft_id, CardResult.SENT)
        assert [call.method for call in telegram_stub.calls] == [
            "sendMessage",
            "editMessageText",
            "sendMessage",
        ]
        assert one(db, SENT_IDS, (draft_id,)) == (OWNER_CHAT_ID, 102)

    def test_a_failed_edit_leaves_the_draft_for_reconcile_to_send_again(
        self, repo: Repository, db: Conn, telegram_stub: StubTelegram, sleeps: Sleeps
    ) -> None:
        draft_id, svc = self.shown(repo, db, telegram_stub, sleeps)
        telegram_stub.queue("editMessageText", api_error(403, "bot was blocked by the user"))
        assert svc.show(draft_id) == CardOutcome(draft_id, CardResult.SEND_FAILED, "api_403")
        assert one(db, SENT_IDS, (draft_id,))[1] is None
        assert repo.drafts_needing_cards(5) == [draft_id]

    def test_an_edit_that_may_have_been_applied_is_repeated(
        self, repo: Repository, db: Conn, telegram_stub: StubTelegram, sleeps: Sleeps
    ) -> None:
        draft_id, _ = self.shown(repo, db, telegram_stub, sleeps)
        svc = service(repo, telegram_stub, sleeps, timeout_s=0.3)
        telegram_stub.queue("editMessageText", TelegramReply(body={"ok": True}, delay_s=1.0))
        assert svc.show(draft_id) == CardOutcome(draft_id, CardResult.RERENDERED)
        assert [call.method for call in telegram_stub.calls][-2:] == ["editMessageText"] * 2
        assert sleeps.calls == [cards.BACKOFF_S]


class TestDeliveryFailures:
    def test_flood_control_waits_as_told_then_sends(
        self, repo: Repository, db: Conn, telegram_stub: StubTelegram, sleeps: Sleeps
    ) -> None:
        draft_id = new_draft(repo)
        telegram_stub.queue("sendMessage", api_error(429, "Too Many Requests", retry_after=3))
        assert service(repo, telegram_stub, sleeps).show(draft_id).result is CardResult.SENT
        assert sleeps.calls == [3.0]
        assert len(telegram_stub.calls) == 2

    def test_server_errors_are_retried_a_bounded_number_of_times(
        self, repo: Repository, db: Conn, telegram_stub: StubTelegram, sleeps: Sleeps
    ) -> None:
        draft_id = new_draft(repo)
        down = api_error(502, "Bad Gateway")
        telegram_stub.queue("sendMessage", down, down, down)
        outcome = service(repo, telegram_stub, sleeps).show(draft_id)
        assert outcome == CardOutcome(draft_id, CardResult.SEND_FAILED, "api_502")
        assert len(telegram_stub.calls) == cards.MAX_ATTEMPTS
        assert sleeps.calls == [1.0, 2.0]
        # The tokens exist but no card was recorded: reconcile sends a fresh one.
        assert one(db, SENT_IDS, (draft_id,)) == (None, None)
        assert repo.drafts_needing_cards(5) == [draft_id]

    def test_a_long_flood_wait_is_left_to_the_next_run(
        self, repo: Repository, telegram_stub: StubTelegram, sleeps: Sleeps
    ) -> None:
        draft_id = new_draft(repo)
        telegram_stub.queue("sendMessage", api_error(429, "Too Many Requests", retry_after=60))
        outcome = service(repo, telegram_stub, sleeps).show(draft_id)
        assert outcome == CardOutcome(draft_id, CardResult.SEND_FAILED, "api_429")
        assert (len(telegram_stub.calls), sleeps.calls) == (1, [])

    def test_a_refused_send_is_not_retried(
        self, repo: Repository, telegram_stub: StubTelegram, sleeps: Sleeps
    ) -> None:
        draft_id = new_draft(repo)
        telegram_stub.queue("sendMessage", api_error(403, "bot was blocked by the user"))
        outcome = service(repo, telegram_stub, sleeps).show(draft_id)
        assert outcome == CardOutcome(draft_id, CardResult.SEND_FAILED, "api_403")
        assert len(telegram_stub.calls) == 1

    def test_a_send_that_may_have_arrived_is_never_repeated(
        self, repo: Repository, db: Conn, telegram_stub: StubTelegram, sleeps: Sleeps
    ) -> None:
        draft_id = new_draft(repo)
        telegram_stub.queue("sendMessage", TelegramReply(body={"ok": True}, delay_s=1.0))
        outcome = service(repo, telegram_stub, sleeps, timeout_s=0.3).show(draft_id)
        assert outcome == CardOutcome(draft_id, CardResult.SEND_UNKNOWN, "timeout")
        assert (len(telegram_stub.calls), sleeps.calls) == (1, [])
        first = usable_hashes(db, draft_id)
        # Reconcile's fresh card disables the buttons of a copy that did arrive.
        assert repo.drafts_needing_cards(5) == [draft_id]
        assert service(repo, telegram_stub, sleeps).show(draft_id).result is CardResult.SENT
        assert usable_hashes(db, draft_id).isdisjoint(first)

    def test_a_draft_decided_while_its_card_was_sent_is_not_recorded(
        self, repo: Repository, db: Conn, telegram_stub: StubTelegram, sleeps: Sleeps
    ) -> None:
        draft_id = new_draft(repo)
        client = TelegramClient(BOT_TOKEN, OWNER_CHAT_ID, base_url=telegram_stub.base_url)

        class RejectingMeanwhile:
            owner_chat_id = OWNER_CHAT_ID

            def send_card(self, card: Card) -> int:
                as_owner(db, "UPDATE drafts SET status = 'rejected' WHERE id = %s", (draft_id,))
                return client.send_card(card)

            def edit_card(self, message_id: int, card: Card) -> None:
                client.edit_card(message_id, card)

        svc = CardsService(repo, RejectingMeanwhile(), (), sleep=sleeps)
        assert svc.show(draft_id) == CardOutcome(draft_id, CardResult.STALE)
        assert one(db, SENT_IDS, (draft_id,)) == (None, None)


class TestPendingPass:
    def test_only_waiting_unexpired_bid_drafts_without_a_usable_card_are_listed(
        self, repo: Repository, db: Conn, telegram_stub: StubTelegram, sleeps: Sleeps
    ) -> None:
        shown = new_draft(repo)
        service(repo, telegram_stub, sleeps).show(shown)
        reset_role(db)
        waiting = [insert_draft(db, insert_project(db, project_id)) for project_id in (41, 42)]
        insert_draft(db, insert_project(db, 43), status="rejected")
        lapsed = insert_draft(db, insert_project(db, 44))
        db.execute(
            "UPDATE drafts SET expires_at = now() - interval '1 second' WHERE id = %s", (lapsed,)
        )
        as_role(db, "fa_drafter")
        assert repo.drafts_needing_cards(5) == waiting
        assert repo.drafts_needing_cards(1) == waiting[:1]
        for limit in (0, MAX_CARDS_PER_PASS + 1):
            with pytest.raises(ValueError, match="between"):
                repo.drafts_needing_cards(limit)

    def test_a_pass_stops_starting_cards_when_its_time_is_up(
        self, repo: Repository, telegram_stub: StubTelegram, sleeps: Sleeps
    ) -> None:
        new_draft(repo)
        ticks = iter([0.0, cards.PASS_BUDGET_S + 1])
        client = TelegramClient(BOT_TOKEN, OWNER_CHAT_ID, base_url=telegram_stub.base_url)
        svc = CardsService(repo, client, (), sleep=sleeps, clock=lambda: next(ticks))
        assert svc.show_pending() == []
        assert telegram_stub.calls == []
