"""The cards service end to end: Postgres as the runner, Telegram as a local Bot API stub."""

from __future__ import annotations

import hashlib
from dataclasses import replace
from typing import Any, LiteralString

import psycopg
import pytest

from freelancer_agent.domain.content_hash import ApprovedContent
from freelancer_agent.domain.money import from_minor
from freelancer_agent.pipeline import cards
from freelancer_agent.pipeline.cards import CardOutcome, CardResult, CardsService
from freelancer_agent.runner.hourly import card_faults
from freelancer_agent.store.repository import MAX_CARDS_PER_PASS, CardSource, Repository
from freelancer_agent.telegram import delivery
from freelancer_agent.telegram.client import TelegramClient
from freelancer_agent.telegram.render import CALLBACK_PREFIX, Card, StatusNote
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
    repo: Repository,
    stub: StubTelegram,
    sleeps: Sleeps,
    *,
    timeout_s: float = 5.0,
    dry_run: bool = False,
) -> CardsService:
    client = TelegramClient(BOT_TOKEN, OWNER_CHAT_ID, base_url=stub.base_url, timeout_s=timeout_s)
    return CardsService(repo, client, (), dry_run=dry_run, sleep=sleeps)


def new_draft(repo: Repository, text: str = PROPOSAL) -> str:
    stored = project()
    repo.upsert_project(stored, ACME)
    return repo.create_bid_draft(bid_draft(stored, text)).draft_id


def mcp_draft(  # noqa: PLR0913 (keyword overrides of one row)
    repo: Repository,
    db: Conn,
    *,
    project_id: int = 40810453,
    amount_minor: int = 900000,
    content_hash: str | None = None,
    adjustments: str = "[]",
) -> str:
    """A draft as the laptop writes it: no analysis, its own bounds and hash."""
    repo.upsert_project(project(id=project_id))
    reset_role(db)
    draft_id = insert_draft(db, project_id, source="mcp")
    if content_hash is None:
        content_hash = ApprovedContent(
            kind="bid",
            target_id=project_id,
            draft_id=draft_id,
            rev=1,
            amount=from_minor(amount_minor),
            currency="INR",
            period_days=5,
            text=PROPOSAL,
        ).content_hash()
    db.execute(
        "INSERT INTO draft_revisions (draft_id, rev, amount_minor, currency, period_days,"
        " text, content_hash, author, floor_minor, ceiling_minor, exchange_rate,"
        " policy_adjustments)"
        " VALUES (%s, 1, %s, 'INR', 5, %s, %s, 'mcp', 280800, 1875000, 0.010684, %s)",
        (draft_id, amount_minor, PROPOSAL, content_hash, adjustments),
    )
    as_role(db, "fa_drafter")
    return draft_id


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


def as_approver(db: Conn) -> None:
    reset_role(db)
    as_role(db, "fa_approver")


def shown_card(
    repo: Repository, db: Conn, stub: StubTelegram, sleeps: Sleeps
) -> tuple[CardsService, str]:
    """A card the hourly run sent as message 101, seen from the decide job."""
    cards, draft_id = service(repo, stub, sleeps), new_draft(repo)
    assert cards.show(draft_id).result is CardResult.SENT
    as_approver(db)
    return cards, draft_id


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

    def test_an_mcp_draft_says_what_was_not_analysed_or_verified(
        self, repo: Repository, db: Conn, telegram_stub: StubTelegram, sleeps: Sleeps
    ) -> None:
        draft_id = mcp_draft(repo, db)
        as_owner(db, "UPDATE drafts SET injection_flag = true WHERE id = %s", (draft_id,))
        assert repo.drafts_needing_cards(5) == [draft_id]
        outcome = service(repo, telegram_stub, sleeps).show(draft_id)
        assert outcome.result is CardResult.SENT
        text = telegram_stub.calls[0].body["text"]
        assert "Fit not analysed | " in text
        assert "| Floor: 2,808.00 INR (unverified) |" in text
        assert "\nRisks: not analysed\n" in text
        assert "\nInjection signals: not analysed, draft flagged\n" in text
        assert "\nWhy this price: not analysed\n" in text
        assert "Client: unknown\n" in text

    def test_injection_signals_stored_with_the_analysis_appear_as_signals(
        self, repo: Repository, telegram_stub: StubTelegram, sleeps: Sleeps
    ) -> None:
        stored = project()
        repo.upsert_project(stored)
        new = bid_draft(stored, PROPOSAL)
        flags = (
            "vague scope",
            "injection: contact_bait",
            "injection: off_platform",
            "injection: future_code",
        )
        new = replace(new, analysis=replace(new.analysis, red_flags=flags))
        draft_id = repo.create_bid_draft(new).draft_id
        service(repo, telegram_stub, sleeps).show(draft_id)
        text = telegram_stub.calls[0].body["text"]
        assert "\nRisks (2): vague scope; injection: future_code\n" in text
        assert "\nInjection signals (2): contact_bait, off_platform\n" in text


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

    def refused(
        self, repo: Repository, db: Conn, stub: StubTelegram, sleeps: Sleeps, draft_id: str
    ) -> str | None:
        """Show the draft; assert it was cancelled and the owner told; the reason."""
        outcome = service(repo, stub, sleeps).show(draft_id)
        assert outcome.result is CardResult.REFUSED
        assert outcome.notice_error is None
        assert outcome.detail is not None
        (notice,) = stub.calls
        assert notice.method == "sendMessage"
        assert notice.body["reply_markup"] == {"inline_keyboard": []}
        assert notice.body["text"] == cards.refusal_notice(40810453, outcome.detail)
        assert usable_hashes(db, draft_id) == set()
        assert one(db, "SELECT status FROM drafts WHERE id = %s", (draft_id,)) == ("cancelled",)
        assert one(
            db,
            "SELECT details->>'reason' FROM audit_log WHERE draft_id = %s"
            " AND event = 'card_refused'",
            (draft_id,),
        ) == (outcome.detail,)
        return outcome.detail

    def test_text_with_a_blocking_issue_is_never_offered_for_approval(
        self, repo: Repository, db: Conn, telegram_stub: StubTelegram, sleeps: Sleeps
    ) -> None:
        draft_id = new_draft(repo, PROPOSAL + " Write to me at someone@example.com.")
        reason = self.refused(repo, db, telegram_stub, sleeps, draft_id)
        assert reason == "proposal_contact_details"

    def test_a_revision_in_another_currency_than_the_project_is_refused(
        self, repo: Repository, db: Conn, telegram_stub: StubTelegram, sleeps: Sleeps
    ) -> None:
        draft_id = new_draft(repo)
        as_owner(db, "UPDATE projects SET currency = 'USD' WHERE id = 40810453", ())
        reason = self.refused(repo, db, telegram_stub, sleeps, draft_id)
        assert reason == "currency_mismatch"

    def test_a_stored_hash_that_is_not_the_revisions_is_refused(
        self, repo: Repository, db: Conn, telegram_stub: StubTelegram, sleeps: Sleeps
    ) -> None:
        draft_id = mcp_draft(repo, db, content_hash="c" * 64)
        reason = self.refused(repo, db, telegram_stub, sleeps, draft_id)
        assert reason == "content_hash_mismatch"

    def test_a_price_outside_the_stored_bounds_is_refused(
        self, repo: Repository, db: Conn, telegram_stub: StubTelegram, sleeps: Sleeps
    ) -> None:
        draft_id = mcp_draft(repo, db, amount_minor=280799)
        reason = self.refused(repo, db, telegram_stub, sleeps, draft_id)
        assert reason == "price_outside_bounds"

    def test_a_text_the_card_cannot_frame_is_refused(
        self,
        repo: Repository,
        db: Conn,
        telegram_stub: StubTelegram,
        sleeps: Sleeps,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The proposal checks stop such a text first, so only a lower limit gets here."""
        monkeypatch.setattr("freelancer_agent.telegram.render.MAX_PROPOSAL_UNITS", 10)
        reason = self.refused(repo, db, telegram_stub, sleeps, new_draft(repo))
        assert reason == "render"

    def test_refused_drafts_leave_the_queue_for_the_others(
        self, repo: Repository, db: Conn, telegram_stub: StubTelegram, sleeps: Sleeps
    ) -> None:
        forged = [mcp_draft(repo, db, project_id=pid, content_hash="c" * 64) for pid in (1, 2)]
        valid = mcp_draft(repo, db, project_id=3)
        svc = service(repo, telegram_stub, sleeps)
        first = svc.show_pending(limit=2)
        assert [outcome.draft_id for outcome in first] == forged
        assert {outcome.result for outcome in first} == {CardResult.REFUSED}
        assert svc.show_pending(limit=2) == [CardOutcome(valid, CardResult.SENT)]
        # Two notices without buttons, then the one real card.
        keyboards = [call.body["reply_markup"]["inline_keyboard"] for call in telegram_stub.calls]
        assert [bool(keyboard) for keyboard in keyboards] == [False, False, True]

    def test_a_card_already_shown_is_replaced_by_the_notice_and_its_buttons_die(
        self, repo: Repository, db: Conn, telegram_stub: StubTelegram, sleeps: Sleeps
    ) -> None:
        draft_id = new_draft(repo)
        svc = service(repo, telegram_stub, sleeps)
        assert svc.show(draft_id).result is CardResult.SENT
        as_owner(db, "UPDATE approval_tokens SET used_at = now() WHERE draft_id = %s", (draft_id,))
        as_owner(db, "UPDATE projects SET currency = 'USD' WHERE id = 40810453", ())
        outcome = svc.show(draft_id)
        assert outcome == CardOutcome(draft_id, CardResult.REFUSED, "currency_mismatch")
        edit = telegram_stub.calls[-1]
        assert (edit.method, edit.body["message_id"]) == ("editMessageText", 101)
        assert edit.body["text"] == cards.refusal_notice(40810453, "currency_mismatch")
        assert edit.body["reply_markup"] == {"inline_keyboard": []}

    def test_a_refusal_invalidates_tokens_of_a_card_still_live(
        self, repo: Repository, db: Conn, telegram_stub: StubTelegram, sleeps: Sleeps
    ) -> None:
        draft_id = new_draft(repo)
        svc = service(repo, telegram_stub, sleeps)
        assert svc.show(draft_id).result is CardResult.SENT
        assert len(usable_hashes(db, draft_id)) == 4
        as_owner(db, "UPDATE projects SET currency = 'USD' WHERE id = 40810453", ())
        assert svc.show(draft_id).result is CardResult.REFUSED
        assert usable_hashes(db, draft_id) == set()

    def test_a_notice_whose_card_is_gone_arrives_as_a_new_message(
        self, repo: Repository, db: Conn, telegram_stub: StubTelegram, sleeps: Sleeps
    ) -> None:
        draft_id = new_draft(repo)
        svc = service(repo, telegram_stub, sleeps)
        assert svc.show(draft_id).result is CardResult.SENT
        as_owner(db, "UPDATE projects SET currency = 'USD' WHERE id = 40810453", ())
        telegram_stub.queue("editMessageText", api_error(400, "message to edit not found"))
        outcome = svc.show(draft_id)
        assert outcome == CardOutcome(draft_id, CardResult.REFUSED, "currency_mismatch")
        edit, sent = telegram_stub.calls[-2:]
        assert (edit.method, sent.method) == ("editMessageText", "sendMessage")
        assert sent.body["text"] == cards.refusal_notice(40810453, "currency_mismatch")
        assert sent.body["reply_markup"] == {"inline_keyboard": []}

    def test_a_notice_waits_out_flood_control(
        self, repo: Repository, db: Conn, telegram_stub: StubTelegram, sleeps: Sleeps
    ) -> None:
        draft_id = mcp_draft(repo, db, content_hash="c" * 64)
        telegram_stub.queue("sendMessage", api_error(429, "Too Many Requests", retry_after=3))
        outcome = service(repo, telegram_stub, sleeps).show(draft_id)
        assert outcome == CardOutcome(draft_id, CardResult.REFUSED, "content_hash_mismatch")
        assert [call.method for call in telegram_stub.calls] == ["sendMessage", "sendMessage"]
        assert sleeps.calls == [3]

    def test_a_notice_that_may_have_arrived_is_not_sent_twice(
        self, repo: Repository, db: Conn, telegram_stub: StubTelegram, sleeps: Sleeps
    ) -> None:
        draft_id = mcp_draft(repo, db, content_hash="c" * 64)
        telegram_stub.queue("sendMessage", TelegramReply(status=502, body="<html>bad gateway"))
        outcome = service(repo, telegram_stub, sleeps).show(draft_id)
        assert (outcome.result, outcome.notice_error) == (CardResult.REFUSED, "http_502")
        assert len(telegram_stub.calls) == 1

    def test_a_lost_notice_is_reported_and_the_draft_stays_cancelled(
        self, repo: Repository, db: Conn, telegram_stub: StubTelegram, sleeps: Sleeps
    ) -> None:
        draft_id = mcp_draft(repo, db, content_hash="c" * 64)
        telegram_stub.queue("sendMessage", api_error(403, "bot was blocked by the user"))
        outcome = service(repo, telegram_stub, sleeps).show(draft_id)
        assert outcome == CardOutcome(
            draft_id, CardResult.REFUSED, "content_hash_mismatch", notice_error="api_403"
        )
        assert one(db, "SELECT status FROM drafts WHERE id = %s", (draft_id,)) == ("cancelled",)
        assert len(telegram_stub.calls) == 1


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
        # The old card stays on screen with buttons whose tokens were invalidated;
        # with no message recorded, reconcile sends a fresh card.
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
        assert sleeps.calls == [delivery.BACKOFF_S]

    def test_a_repeated_edit_that_had_been_applied_sends_no_second_card(
        self, repo: Repository, db: Conn, telegram_stub: StubTelegram, sleeps: Sleeps
    ) -> None:
        draft_id, _ = self.shown(repo, db, telegram_stub, sleeps)
        svc = service(repo, telegram_stub, sleeps, timeout_s=0.3)
        telegram_stub.queue(
            "editMessageText",
            TelegramReply(body={"ok": True}, delay_s=1.0),
            api_error(400, "Bad Request: message is not modified: specified new message content"),
        )
        assert svc.show(draft_id) == CardOutcome(draft_id, CardResult.RERENDERED)
        assert [call.method for call in telegram_stub.calls].count("sendMessage") == 1
        assert one(db, SENT_IDS, (draft_id,)) == (OWNER_CHAT_ID, 101)

    def test_an_edit_that_may_have_applied_is_never_followed_by_a_new_card(
        self, repo: Repository, db: Conn, telegram_stub: StubTelegram, sleeps: Sleeps
    ) -> None:
        draft_id, _ = self.shown(repo, db, telegram_stub, sleeps)
        svc = service(repo, telegram_stub, sleeps, timeout_s=0.3)
        slow = TelegramReply(body={"ok": True}, delay_s=1.0)
        gone = api_error(400, "Bad Request: message to edit not found")
        telegram_stub.queue("editMessageText", slow, gone)
        assert svc.show(draft_id) == CardOutcome(draft_id, CardResult.SEND_UNKNOWN, "api_400")
        assert [call.method for call in telegram_stub.calls].count("sendMessage") == 1
        # No message is recorded, so reconcile sends a fresh card next time.
        assert repo.drafts_needing_cards(5) == [draft_id]


class TestRedrawing:
    """What decide does after an edit, as its own role."""

    def test_the_card_the_owner_has_is_edited_with_fresh_tokens(
        self, repo: Repository, db: Conn, telegram_stub: StubTelegram, sleeps: Sleeps
    ) -> None:
        cards, draft_id = shown_card(repo, db, telegram_stub, sleeps)
        old = usable_hashes(db, draft_id)
        assert cards.redraw(draft_id) == CardOutcome(draft_id, CardResult.RERENDERED)
        call = telegram_stub.calls[-1]
        assert (call.method, call.body["message_id"]) == ("editMessageText", 101)
        assert button_hashes(call.body) == usable_hashes(db, draft_id)
        assert not old & usable_hashes(db, draft_id)
        assert one(db, SENT_IDS, (draft_id,)) == (OWNER_CHAT_ID, 101)
        assert repo.drafts_needing_cards(5) == []

    @pytest.mark.parametrize("code", [400, 403])
    def test_a_card_that_cannot_be_edited_is_left_to_the_next_run(
        self, repo: Repository, db: Conn, telegram_stub: StubTelegram, sleeps: Sleeps, code: int
    ) -> None:
        cards, draft_id = shown_card(repo, db, telegram_stub, sleeps)
        telegram_stub.queue("editMessageText", api_error(code, "no"))
        assert cards.redraw(draft_id) == CardOutcome(
            draft_id, CardResult.SEND_FAILED, f"api_{code}"
        )
        assert [call.method for call in telegram_stub.calls] == ["sendMessage", "editMessageText"]
        assert repo.drafts_needing_cards(5) == [draft_id]

    def test_an_unclear_edit_is_repeated_and_then_left_to_the_next_run(
        self, repo: Repository, db: Conn, telegram_stub: StubTelegram, sleeps: Sleeps
    ) -> None:
        cards, draft_id = shown_card(repo, db, telegram_stub, sleeps)
        broken = TelegramReply(status=502, raw=b"<html>Bad Gateway")
        telegram_stub.queue("editMessageText", broken)
        assert cards.redraw(draft_id) == CardOutcome(draft_id, CardResult.RERENDERED)
        assert repo.drafts_needing_cards(5) == []
        telegram_stub.queue("editMessageText", broken, broken, broken)
        assert cards.redraw(draft_id) == CardOutcome(draft_id, CardResult.SEND_UNKNOWN, "http_502")
        assert repo.drafts_needing_cards(5) == [draft_id]

    def test_decide_has_no_dry_run(
        self, repo: Repository, telegram_stub: StubTelegram, sleeps: Sleeps
    ) -> None:
        with pytest.raises(ValueError, match="no dry run"):
            service(repo, telegram_stub, sleeps, dry_run=True).redraw(new_draft(repo))

    def test_a_card_that_was_never_recorded_is_left_to_the_next_run(
        self, repo: Repository, db: Conn, telegram_stub: StubTelegram, sleeps: Sleeps
    ) -> None:
        draft_id = new_draft(repo)
        as_approver(db)
        cards = service(repo, telegram_stub, sleeps)
        assert cards.redraw(draft_id) == CardOutcome(draft_id, CardResult.NO_CARD)
        assert (telegram_stub.calls, usable_hashes(db, draft_id)) == ([], set())

    def test_a_draft_that_moved_on_keeps_its_card(
        self, repo: Repository, db: Conn, telegram_stub: StubTelegram, sleeps: Sleeps
    ) -> None:
        cards, draft_id = shown_card(repo, db, telegram_stub, sleeps)
        db.execute("UPDATE drafts SET status = 'rejected' WHERE id = %s", (draft_id,))
        assert cards.redraw(draft_id) == CardOutcome(draft_id, CardResult.NOT_WAITING)
        assert len(telegram_stub.calls) == 1

    @pytest.mark.parametrize(
        "meanwhile",
        [
            "UPDATE drafts SET status = 'rejected' WHERE id = %s",
            "UPDATE drafts SET expires_at = clock_timestamp() WHERE id = %s",
            "UPDATE drafts SET telegram_message_id = 555 WHERE id = %s",
        ],
    )
    def test_what_changed_during_the_edit_is_not_overwritten(  # noqa: PLR0913, PLR0917
        self,
        repo: Repository,
        db: Conn,
        telegram_stub: StubTelegram,
        sleeps: Sleeps,
        meanwhile: LiteralString,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        cards, draft_id = shown_card(repo, db, telegram_stub, sleeps)
        keep = repo.keep_card_message

        def late(*given: Any) -> bool:
            as_owner(db, meanwhile, (draft_id,))
            as_approver(db)
            return keep(*given)

        monkeypatch.setattr(repo, "keep_card_message", late)
        assert cards.redraw(draft_id) == CardOutcome(draft_id, CardResult.STALE)
        kept = 555 if "555" in meanwhile else None
        assert one(db, SENT_IDS, (draft_id,)) == (OWNER_CHAT_ID, kept)

    def test_only_the_shown_revision_is_kept_and_only_a_possible_message(
        self, repo: Repository, db: Conn
    ) -> None:
        draft_id = new_draft(repo)
        as_approver(db)
        assert not repo.keep_card_message(draft_id, 2, 101, ())
        with pytest.raises(ValueError, match="positive"):
            repo.keep_card_message(draft_id, 1, 0, ())
        assert repo.keep_card_message(draft_id, 1, 101, ())

    def test_a_card_that_cannot_be_shown_is_left_to_the_next_run(
        self, repo: Repository, db: Conn, telegram_stub: StubTelegram, sleeps: Sleeps
    ) -> None:
        cards, draft_id = shown_card(repo, db, telegram_stub, sleeps)
        as_owner(db, "UPDATE projects SET currency = 'USD' WHERE id = %s", (40810453,))
        as_approver(db)
        # The edit before this ended every older button.
        db.execute("UPDATE approval_tokens SET used_at = now() WHERE draft_id = %s", (draft_id,))
        assert cards.redraw(draft_id) == CardOutcome(
            draft_id, CardResult.SKIPPED, "currency_mismatch"
        )
        assert (len(telegram_stub.calls), usable_hashes(db, draft_id)) == (1, set())
        # Refused under the runner's name, not the owner's.
        as_owner(db, "SELECT %s", (1,))
        assert repo.drafts_needing_cards(5) == [draft_id]
        assert cards.show(draft_id).result is CardResult.REFUSED
        noted = "SELECT actor FROM audit_log WHERE event = 'card_refused' AND draft_id = %s"
        reset_role(db)
        assert one(db, noted, (draft_id,)) == ("runner",)


class TestTwoJobsDrawOneCard:
    """The hourly run and decide may overlap; nothing tells whose edit came last."""

    @staticmethod
    def overlap(repo: Repository, db: Conn, monkeypatch: pytest.MonkeyPatch, rival: Any) -> None:
        """Let ``rival`` do all its work between the next mint and the edit that follows."""
        mint = repo.replace_card_tokens

        def mint_then_wait(*given: Any, **options: Any) -> Any:
            monkeypatch.setattr(repo, "replace_card_tokens", mint)
            minted = mint(*given, **options)
            rival()
            return minted

        monkeypatch.setattr(repo, "replace_card_tokens", mint_then_wait)

    @pytest.mark.parametrize("last", ["decide", "hourly"])
    @pytest.mark.parametrize("unclear", [False, True])
    def test_a_card_whose_buttons_died_is_drawn_again(  # noqa: PLR0913, PLR0917
        self,
        repo: Repository,
        db: Conn,
        telegram_stub: StubTelegram,
        sleeps: Sleeps,
        monkeypatch: pytest.MonkeyPatch,
        last: str,
        unclear: bool,
    ) -> None:
        cards, draft_id = shown_card(repo, db, telegram_stub, sleeps)

        def decide() -> CardOutcome:
            as_approver(db)
            return cards.redraw(draft_id)

        def hourly() -> CardOutcome:
            reset_role(db)
            as_role(db, "fa_drafter")
            return cards.show(draft_id)

        slow, fast = (decide, hourly) if last == "decide" else (hourly, decide)
        # What decide read before the hourly run began to draw. Later it would find no
        # recorded card, and leave the draft alone.
        early = repo.card_source(draft_id)
        read = repo.card_source

        def read_early(_: str) -> CardSource | None:
            return early

        rivals: list[CardOutcome] = []

        def rival() -> None:
            if fast is decide:
                monkeypatch.setattr(repo, "card_source", read_early)
            rivals.append(fast())
            monkeypatch.setattr(repo, "card_source", read)
            assert len(usable_hashes(db, draft_id)) == 4
            if unclear:
                broken = TelegramReply(status=502, raw=b"<html>Bad Gateway")
                telegram_stub.queue("editMessageText", broken, broken, broken)
            if slow is decide:
                as_approver(db)
            else:
                reset_role(db)
                as_role(db, "fa_drafter")

        self.overlap(repo, db, monkeypatch, rival)
        result = slow().result
        assert result is (CardResult.SEND_UNKNOWN if unclear else CardResult.STALE)
        assert [outcome.result for outcome in rivals] == [
            CardResult.SENT if fast is hourly else CardResult.RERENDERED
        ]
        assert usable_hashes(db, draft_id) == set()
        reset_role(db)
        as_role(db, "fa_drafter")
        assert repo.drafts_needing_cards(5) == [draft_id]
        assert hourly().result in {CardResult.SENT, CardResult.RERENDERED}
        assert button_hashes(telegram_stub.calls[-1].body) == usable_hashes(db, draft_id)
        assert repo.drafts_needing_cards(5) == []

    def test_a_pass_draws_a_card_again_that_another_job_overtook(
        self,
        repo: Repository,
        db: Conn,
        telegram_stub: StubTelegram,
        sleeps: Sleeps,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        cards, draft_id = service(repo, telegram_stub, sleeps), new_draft(repo)
        rivals: list[CardOutcome] = []
        self.overlap(repo, db, monkeypatch, lambda: rivals.append(cards.show(draft_id)))
        assert [one.result for one in cards.show_pending()] == [CardResult.RERENDERED]
        assert [one.result for one in rivals] == [CardResult.SENT]
        # The card of the other job is the one that works in the end.
        methods = [call.method for call in telegram_stub.calls]
        assert methods == ["sendMessage", "sendMessage", "editMessageText"]
        assert button_hashes(telegram_stub.calls[-1].body) == usable_hashes(db, draft_id) != set()
        assert repo.drafts_needing_cards(5) == []

    @pytest.mark.parametrize(
        ("ticks", "result", "drawn"),
        [
            ([0.0, 0.0, cards.PASS_BUDGET_S], CardResult.RERENDERED, 3),
            ([0.0, 0.0, cards.PASS_BUDGET_S + 1], CardResult.STALE, 2),
        ],
    )
    def test_a_late_pass_leaves_an_overtaken_card_to_the_next_one(  # noqa: PLR0913, PLR0917
        self,
        repo: Repository,
        db: Conn,
        telegram_stub: StubTelegram,
        sleeps: Sleeps,
        monkeypatch: pytest.MonkeyPatch,
        ticks: list[float],
        result: CardResult,
        drawn: int,
    ) -> None:
        draft_id = new_draft(repo)
        times = iter(ticks)
        client = TelegramClient(BOT_TOKEN, OWNER_CHAT_ID, base_url=telegram_stub.base_url)
        svc = CardsService(repo, client, (), sleep=sleeps, clock=lambda: next(times))
        self.overlap(repo, db, monkeypatch, lambda: svc.show(draft_id))
        assert svc.show_pending() == [CardOutcome(draft_id, result)]
        assert len(telegram_stub.calls) == drawn
        assert (repo.drafts_needing_cards(5) == [draft_id]) is (result is CardResult.STALE)

    @pytest.mark.parametrize(
        "change",
        [
            "UPDATE drafts SET status = 'rejected' WHERE id = %s",
            "UPDATE drafts SET expires_at = now() - interval '1 second' WHERE id = %s",
        ],
    )
    def test_a_draft_that_ended_while_its_card_was_sent_raises_no_alarm(  # noqa: PLR0913, PLR0917
        self,
        repo: Repository,
        db: Conn,
        telegram_stub: StubTelegram,
        sleeps: Sleeps,
        monkeypatch: pytest.MonkeyPatch,
        change: LiteralString,
    ) -> None:
        draft_id = new_draft(repo)

        def end() -> None:
            as_owner(db, change, (draft_id,))

        self.overlap(repo, db, monkeypatch, end)
        outcomes = service(repo, telegram_stub, sleeps).show_pending()
        assert outcomes == [CardOutcome(draft_id, CardResult.NOT_WAITING)]
        assert not card_faults(outcomes)
        assert len(telegram_stub.calls) == 1

    def test_a_run_that_fails_to_send_leaves_no_card_recorded(
        self,
        repo: Repository,
        db: Conn,
        telegram_stub: StubTelegram,
        sleeps: Sleeps,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """It read the draft while decide drew, so it knows of no card, though decide
        has recorded one by the time the run ends its buttons."""
        cards, draft_id = shown_card(repo, db, telegram_stub, sleeps)
        db.execute("UPDATE drafts SET telegram_message_id = NULL WHERE id = %s", (draft_id,))
        early = repo.card_source(draft_id)
        db.execute("UPDATE drafts SET telegram_message_id = 101 WHERE id = %s", (draft_id,))
        assert cards.redraw(draft_id).result is CardResult.RERENDERED

        def read_early(_: str) -> CardSource | None:
            return early

        reset_role(db)
        as_role(db, "fa_drafter")
        monkeypatch.setattr(repo, "card_source", read_early)
        telegram_stub.queue("sendMessage", api_error(403, "bot was blocked by the user"))
        assert cards.show(draft_id).result is CardResult.SEND_FAILED
        assert repo.drafts_needing_cards(5) == [draft_id]

    def test_a_tap_on_the_card_just_drawn_does_not_end_it(
        self, repo: Repository, db: Conn, telegram_stub: StubTelegram, sleeps: Sleeps
    ) -> None:
        _, draft_id = shown_card(repo, db, telegram_stub, sleeps)
        tokens = usable_hashes(db, draft_id)
        db.execute(
            "UPDATE approval_tokens SET used_at = now()"
            " WHERE draft_id = %s AND action = 'edit_price'",
            (draft_id,),
        )
        db.execute("UPDATE drafts SET telegram_message_id = NULL WHERE id = %s", (draft_id,))
        assert repo.keep_card_message(draft_id, 1, 101, tokens)
        assert len(usable_hashes(db, draft_id)) == 3

    def test_a_dry_run_card_over_a_live_one_ends_the_live_buttons(
        self, repo: Repository, db: Conn, telegram_stub: StubTelegram, sleeps: Sleeps
    ) -> None:
        _, draft_id = shown_card(repo, db, telegram_stub, sleeps)
        as_owner(db, "SELECT %s", (1,))
        assert not repo.record_card_message(draft_id, 1, OWNER_CHAT_ID, 101, ())
        assert usable_hashes(db, draft_id) == set()
        assert repo.record_card_message(draft_id, 1, OWNER_CHAT_ID, 101, ())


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
        assert len(telegram_stub.calls) == delivery.MAX_ATTEMPTS
        assert sleeps.calls == [1.0, 2.0]
        # The tokens exist but no card was recorded: reconcile sends a fresh one.
        assert one(db, SENT_IDS, (draft_id,)) == (None, None)
        assert repo.drafts_needing_cards(5) == [draft_id]

    def test_a_gateway_error_page_after_a_send_is_never_retried(
        self, repo: Repository, telegram_stub: StubTelegram, sleeps: Sleeps
    ) -> None:
        draft_id = new_draft(repo)
        telegram_stub.queue("sendMessage", TelegramReply(status=502, raw=b"<html>Bad Gateway"))
        outcome = service(repo, telegram_stub, sleeps).show(draft_id)
        assert outcome == CardOutcome(draft_id, CardResult.SEND_UNKNOWN, "http_502")
        assert (len(telegram_stub.calls), sleeps.calls) == (1, [])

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
        waiting = [mcp_draft(repo, db, project_id=project_id) for project_id in (41, 42)]
        rejected = mcp_draft(repo, db, project_id=43)
        lapsed = mcp_draft(repo, db, project_id=44)
        reset_role(db)
        db.execute("UPDATE drafts SET status = 'rejected' WHERE id = %s", (rejected,))
        db.execute(
            "UPDATE drafts SET expires_at = now() - interval '1 second' WHERE id = %s", (lapsed,)
        )
        as_role(db, "fa_drafter")
        assert repo.drafts_needing_cards(5) == waiting
        assert repo.drafts_needing_cards(1) == waiting[:1]
        for limit in (0, MAX_CARDS_PER_PASS + 1):
            with pytest.raises(ValueError, match="between"):
                repo.drafts_needing_cards(limit)

    def test_the_runners_drafts_come_before_older_laptop_drafts(
        self, repo: Repository, db: Conn
    ) -> None:
        laptop = [mcp_draft(repo, db, project_id=project_id) for project_id in (41, 42)]
        runner = new_draft(repo)
        reset_role(db)
        db.execute(
            "UPDATE drafts SET created_at = now() + interval '1 hour' WHERE id = %s", (runner,)
        )
        as_role(db, "fa_drafter")
        assert repo.drafts_needing_cards(5) == [runner, *laptop]
        assert repo.drafts_needing_cards(1) == [runner]

    def test_drafts_without_a_revision_do_not_hold_the_queue(
        self, repo: Repository, db: Conn, telegram_stub: StubTelegram, sleeps: Sleeps
    ) -> None:
        # The laptop can insert a draft and never its revision: nothing to show yet.
        reset_role(db)
        incomplete = [
            insert_draft(db, insert_project(db, project_id), source="mcp") for project_id in (1, 2)
        ]
        as_role(db, "fa_drafter")
        complete = mcp_draft(repo, db, project_id=3)
        outcomes = service(repo, telegram_stub, sleeps).show_pending(limit=2)
        assert outcomes == [CardOutcome(complete, CardResult.SENT)]
        # Their revision may still be on its way, so they wait and expire as usual.
        waiting = db.execute(
            "SELECT count(*) FROM drafts WHERE id = ANY(%s::uuid[])"
            " AND status = 'awaiting_approval'",
            (incomplete,),
        ).fetchone()
        assert waiting == (2,)

    @pytest.mark.parametrize(
        "change",
        [
            "UPDATE projects SET title = NULL, purged_at = now() WHERE id = 1",
            "UPDATE projects SET title = NULL WHERE id = 1",
        ],
    )
    def test_a_draft_on_a_project_without_text_does_not_hold_the_queue(
        self,
        repo: Repository,
        db: Conn,
        telegram_stub: StubTelegram,
        sleeps: Sleeps,
        change: LiteralString,
    ) -> None:
        mcp_draft(repo, db, project_id=1)
        sound = mcp_draft(repo, db, project_id=2)
        reset_role(db)
        db.execute(change)
        as_role(db, "fa_drafter")
        outcomes = service(repo, telegram_stub, sleeps).show_pending(limit=1)
        assert outcomes == [CardOutcome(sound, CardResult.SENT)]

    @pytest.mark.parametrize("adjustments", ["{}", "null", "5", '"x"'])
    def test_malformed_policy_adjustments_do_not_stop_the_pass(
        self,
        repo: Repository,
        db: Conn,
        telegram_stub: StubTelegram,
        sleeps: Sleeps,
        adjustments: str,
    ) -> None:
        odd = mcp_draft(repo, db, project_id=1, adjustments=adjustments)
        sound = mcp_draft(repo, db, project_id=2)
        outcomes = service(repo, telegram_stub, sleeps).show_pending()
        assert outcomes == [
            CardOutcome(odd, CardResult.SENT),
            CardOutcome(sound, CardResult.SENT),
        ]
        first, second = (call.body["text"] for call in telegram_stub.calls)
        assert "Adjusted by policy: yes (unverified)\n" in first
        assert "Adjusted by policy: no (unverified)\n" in second

    def test_a_pass_stops_starting_cards_when_its_time_is_up(
        self, repo: Repository, db: Conn, telegram_stub: StubTelegram, sleeps: Sleeps
    ) -> None:
        drafts = [mcp_draft(repo, db, project_id=pid) for pid in (1, 2, 3)]
        # Start, then the check before each card: the second card finds the time up.
        ticks = iter([0.0, 0.0, cards.PASS_BUDGET_S + 1])
        client = TelegramClient(BOT_TOKEN, OWNER_CHAT_ID, base_url=telegram_stub.base_url)
        svc = CardsService(repo, client, (), sleep=sleeps, clock=lambda: next(ticks))
        assert svc.show_pending() == [CardOutcome(drafts[0], CardResult.SENT)]
        assert len(telegram_stub.calls) == 1
        assert repo.drafts_needing_cards(5) == drafts[1:]


class TestClosedCards:
    """A card whose draft ended without the owner's tap."""

    def ended(self, repo: Repository, db: Conn, **draft: Any) -> str:
        draft_id = mcp_draft(repo, db, **draft)
        as_owner(
            db,
            "UPDATE drafts SET telegram_message_id = 101, status = 'expired' WHERE id = %s",
            (draft_id,),
        )
        return draft_id

    def test_the_card_says_how_the_draft_ended_and_loses_its_buttons(
        self, repo: Repository, db: Conn, telegram_stub: StubTelegram, sleeps: Sleeps
    ) -> None:
        draft_id = self.ended(repo, db)
        outcome = service(repo, telegram_stub, sleeps).close(draft_id, StatusNote.EXPIRED)
        assert outcome == CardOutcome(draft_id, CardResult.CLOSED)
        (call,) = telegram_stub.calls
        assert (call.method, call.body["message_id"]) == ("editMessageText", 101)
        assert "\nStatus: Expired\n" in call.body["text"]
        assert call.body["reply_markup"] == {"inline_keyboard": []}
        assert one(db, "SELECT count(*) FROM approval_tokens") == (0,)

    def test_content_that_cannot_be_shown_is_replaced_by_the_outcome_alone(
        self, repo: Repository, db: Conn, telegram_stub: StubTelegram, sleeps: Sleeps
    ) -> None:
        draft_id = self.ended(repo, db, content_hash="c" * 64)
        outcome = service(repo, telegram_stub, sleeps).close(draft_id, StatusNote.EXPIRED)
        assert outcome == CardOutcome(draft_id, CardResult.CLOSED)
        (call,) = telegram_stub.calls
        assert call.body["text"] == "Draft for project #40810453: Expired"
        assert call.body["reply_markup"] == {"inline_keyboard": []}

    def test_an_unclear_edit_is_reported_as_unclear(
        self, repo: Repository, db: Conn, telegram_stub: StubTelegram, sleeps: Sleeps
    ) -> None:
        draft_id = self.ended(repo, db)
        broken = TelegramReply(status=502, raw=b"<html>Bad Gateway")
        telegram_stub.queue("editMessageText", broken, broken, broken)
        outcome = service(repo, telegram_stub, sleeps).close(draft_id, StatusNote.EXPIRED)
        assert outcome == CardOutcome(draft_id, CardResult.SEND_UNKNOWN, "http_502")

    @pytest.mark.parametrize(
        ("error", "result", "detail", "calls"),
        [
            (api_error(500, "x"), CardResult.CLOSED, None, 2),
            (api_error(400, "message can't be edited"), CardResult.SEND_FAILED, "api_400", 1),
        ],
    )
    def test_a_failed_edit_is_retried_but_never_becomes_a_new_message(  # noqa: PLR0913, PLR0917
        self,
        repo: Repository,
        db: Conn,
        telegram_stub: StubTelegram,
        sleeps: Sleeps,
        error: TelegramReply,
        result: CardResult,
        detail: str | None,
        calls: int,
    ) -> None:
        draft_id = self.ended(repo, db)
        telegram_stub.queue("editMessageText", error)
        outcome = service(repo, telegram_stub, sleeps).close(draft_id, StatusNote.EXPIRED)
        assert outcome == CardOutcome(draft_id, result, detail)
        assert [call.method for call in telegram_stub.calls] == ["editMessageText"] * calls

    def test_endings_and_waiting_cards_share_one_time_budget(
        self, repo: Repository, db: Conn, telegram_stub: StubTelegram, sleeps: Sleeps
    ) -> None:
        endings = [(self.ended(repo, db, project_id=n), StatusNote.EXPIRED) for n in (1, 2)]
        waiting = mcp_draft(repo, db, project_id=3)
        late = cards.PASS_BUDGET_S + 1
        ticks = iter([0.0, 0.0, late, late])
        client = TelegramClient(BOT_TOKEN, OWNER_CHAT_ID, base_url=telegram_stub.base_url)
        svc = CardsService(repo, client, (), sleep=sleeps, clock=lambda: next(ticks))
        results = [outcome.result for outcome in svc.show_pending(endings=endings)]
        assert results == [CardResult.CLOSED, CardResult.SKIPPED]
        assert repo.drafts_needing_cards(5) == [waiting]

    def test_an_ending_that_cannot_be_edited_does_not_stop_the_pass(
        self, repo: Repository, db: Conn, telegram_stub: StubTelegram, sleeps: Sleeps
    ) -> None:
        ended = self.ended(repo, db, project_id=1)
        mcp_draft(repo, db, project_id=2)
        telegram_stub.queue("editMessageText", api_error(400, "message can't be edited"))
        svc = service(repo, telegram_stub, sleeps)
        results = [o.result for o in svc.show_pending(endings=[(ended, StatusNote.EXPIRED)])]
        assert results == [CardResult.SEND_FAILED, CardResult.SENT]

    def test_only_an_ended_draft_with_a_card_has_one_to_close(
        self, repo: Repository, db: Conn, telegram_stub: StubTelegram, sleeps: Sleeps
    ) -> None:
        svc = service(repo, telegram_stub, sleeps)
        draft_id = mcp_draft(repo, db)
        assert svc.close(draft_id, StatusNote.EXPIRED).result is CardResult.NO_CARD
        as_owner(db, "UPDATE drafts SET telegram_message_id = 101 WHERE id = %s", (draft_id,))
        with pytest.raises(ValueError, match="waiting draft"):
            svc.close(draft_id, StatusNote.EXPIRED)
        assert telegram_stub.calls == []


class TestDryRun:
    def test_a_dry_card_never_passes_for_a_working_one(
        self, repo: Repository, db: Conn, telegram_stub: StubTelegram, sleeps: Sleeps
    ) -> None:
        """The real card before it never arrived, so its tokens are still unused."""
        draft_id = new_draft(repo)
        telegram_stub.queue("sendMessage", api_error(400, "refused"))
        assert service(repo, telegram_stub, sleeps).show(draft_id).result == "send_failed"
        dry = service(repo, telegram_stub, sleeps, dry_run=True)
        assert dry.show(draft_id).result == "sent"
        assert one(db, SENT_IDS, (draft_id,))[1] is not None
        assert one(db, "SELECT count(*) FROM approval_tokens WHERE used_at IS NULL") == (0,)
        assert repo.drafts_needing_cards(5) == [draft_id]

    def test_a_dry_pass_starts_with_the_drafts_nobody_has_seen(
        self, repo: Repository, telegram_stub: StubTelegram, sleeps: Sleeps
    ) -> None:
        """A dry card always counts as needing one, so the oldest would come every time."""
        shown = new_draft(repo)
        dry = service(repo, telegram_stub, sleeps, dry_run=True)
        dry.show_pending(1)
        newer = project(id=2)
        repo.upsert_project(newer, ACME)
        unseen = repo.create_bid_draft(bid_draft(newer, PROPOSAL)).draft_id
        assert [outcome.draft_id for outcome in dry.show_pending(1)] == [unseen]
        assert set(repo.drafts_needing_cards(5)) == {shown, unseen}

    def test_a_dry_run_leaves_a_draft_alone_that_moved_on(self, repo: Repository, db: Conn) -> None:
        draft_id = new_draft(repo)
        assert not repo.drop_card_tokens(draft_id, 2)
        assert repo.drop_card_tokens(draft_id, 1)
        reset_role(db)
        db.execute("UPDATE drafts SET status = 'rejected' WHERE id = %s", (draft_id,))
        as_role(db, "fa_drafter")
        assert not repo.drop_card_tokens(draft_id, 1)
