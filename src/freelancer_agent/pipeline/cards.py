"""The cards service: show a waiting bid draft to the owner (spec 4.5 step 11, 4.6).

A card is rebuilt from the database alone, so the hourly run, ``mcp_task
send_cards`` and reconcile all use this one path. For each draft it:

1. reads the card source and refuses, before any token exists, a draft that is
   not waiting or whose card cannot be shown honestly (blocking proposal issues,
   a revision in another currency than the project, a text the renderer refuses);
2. forgets the recorded message, if any, so a failure from here on leaves the
   draft without a card and the next reconcile sends it again;
3. mints a fresh token set, which invalidates every unused token of the draft;
4. edits the card in place when one was shown before, otherwise sends a new
   one, and records the message for the revision the card shows.

Retries are bounded. A send that may have reached Telegram is never repeated
(it would duplicate the card): the draft keeps no message and reconcile sends a
fresh card, whose new tokens disable the buttons of any copy that did arrive.
An edit is repeated, since editing to the same content is harmless. Raw tokens
go only into the card's buttons (spec 8); this module is never imported by the
MCP server (ADR 0007).
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from typing import Protocol

from freelancer_agent.domain.injection_heuristics import InjectionSignal
from freelancer_agent.domain.money import from_minor
from freelancer_agent.domain.proposal_checks import AllowedLink, check_proposal
from freelancer_agent.domain.transitions import DraftStatus
from freelancer_agent.store.repository import (
    MAX_CARDS_PER_PASS,
    CardSource,
    DraftNotAwaitingError,
    Repository,
)
from freelancer_agent.telegram.client import TelegramError
from freelancer_agent.telegram.render import (
    NOT_ANALYSED,
    Card,
    CardView,
    ClientView,
    render,
)
from freelancer_agent.telegram.tokens import mint_token_set

INJECTION_PREFIX = "injection: "
NO_RATIONALE = "none given"
MAX_ATTEMPTS = 3
BACKOFF_S = 1.0
# A flood control wait longer than this is left to the next run.
MAX_WAIT_S = 10.0
# One pass over waiting drafts stops starting new cards after this long.
PASS_BUDGET_S = 120.0
# Failures that surely delivered nothing, or Telegram asking us to slow down.
_RETRYABLE = frozenset({"connect", "api_429"})
# Failures after which an edit may or may not have been applied.
_UNCERTAIN = frozenset({"timeout", "connection", "bad_response"})
# Telegram's answer when the message to edit is gone or can no longer be edited.
_EDIT_IMPOSSIBLE = "api_400"


class CardResult(StrEnum):
    SENT = "sent"
    RERENDERED = "rerendered"
    # No card source: an unknown draft, a reply draft, or a purged project.
    NO_CARD = "no_card"
    NOT_WAITING = "not_waiting"
    UNSHOWABLE = "unshowable"
    SEND_FAILED = "send_failed"
    # The send may have reached Telegram; reconcile sends a fresh card.
    SEND_UNKNOWN = "send_unknown"
    # Delivered, but the draft moved on meanwhile, so nothing was recorded.
    STALE = "stale"


@dataclass(frozen=True, slots=True)
class CardOutcome:
    draft_id: str
    result: CardResult
    # A short code (a Telegram error code or a refusal reason), never free text.
    detail: str | None = None


class CardSender(Protocol):
    @property
    def owner_chat_id(self) -> int: ...

    def send_card(self, card: Card) -> int: ...

    def edit_card(self, message_id: int, card: Card) -> None: ...


class UnshowableCardError(Exception):
    """The draft's card cannot be shown as stored; ``code`` names why."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def card_view(source: CardSource, allowed_links: tuple[AllowedLink, ...]) -> CardView:
    """The card for ``source``. Pure.

    Raises ``UnshowableCardError`` when the revision is in another currency than
    the project (one card shows one currency) or its text has a blocking issue
    (text the runner would never draft and submit would refuse; the owner must
    never be offered Approve on it).
    """
    if source.currency != source.project_currency:
        raise UnshowableCardError("currency_mismatch")
    report = check_proposal(source.text, allowed_links)
    if report.issues:
        raise UnshowableCardError(f"proposal_{report.issues[0].value}")
    analysis = source.analysis
    risks: tuple[str, ...] | None = None
    signals: tuple[InjectionSignal, ...] = ()
    rationale = NOT_ANALYSED
    if analysis is not None:
        risks, signals = _split_flags(analysis.red_flags)
        rationale = analysis.price_rationale or NO_RATIONALE
    client = source.client
    return CardView(
        project_id=source.project_id,
        title=source.title,
        project_type=source.project_type.value,
        currency=source.currency,
        fit_score=None if analysis is None else analysis.fit_score,
        bid_count=source.bid_count,
        bid_avg=_amount(source.bid_avg_minor),
        client=None
        if client is None
        else ClientView(
            name=client.username,
            country=client.country,
            rating=client.rating,
            review_count=client.review_count,
            payment_verified=client.payment_verified,
        ),
        budget_min=from_minor(source.budget_min_minor),
        budget_max=_amount(source.budget_max_minor),
        worth_low=None if analysis is None else _amount(analysis.worth_low_minor),
        worth_high=None if analysis is None else _amount(analysis.worth_high_minor),
        hours_low=None if analysis is None else analysis.est_hours_low,
        hours_high=None if analysis is None else analysis.est_hours_high,
        amount=from_minor(source.amount_minor),
        period_days=source.period_days,
        floor=from_minor(source.floor_minor),
        adjusted=source.adjusted,
        risks=risks,
        injection_signals=signals,
        warnings=report.warnings,
        price_rationale=rationale,
        rev=source.rev,
        text=source.text,
    )


def _split_flags(flags: tuple[str, ...]) -> tuple[tuple[str, ...], tuple[InjectionSignal, ...]]:
    """Risks for the owner, and the triage signals the analysis stored among them."""
    risks: list[str] = []
    signals: list[InjectionSignal] = []
    known = {signal.value for signal in InjectionSignal}
    for flag in flags:
        code = flag.removeprefix(INJECTION_PREFIX)
        if code != flag and code in known:
            signals.append(InjectionSignal(code))
        else:
            # Includes a signal code this version does not know: shown, not lost.
            risks.append(flag)
    return tuple(risks), tuple(signals)


def _amount(minor: int | None) -> Decimal | None:
    return None if minor is None else from_minor(minor)


class CardsService:
    def __init__(
        self,
        repo: Repository,
        sender: CardSender,
        allowed_links: tuple[AllowedLink, ...],
        *,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._repo = repo
        self._sender = sender
        self._links = allowed_links
        self._sleep = sleep
        self._clock = clock

    def show_pending(self, limit: int = MAX_CARDS_PER_PASS) -> list[CardOutcome]:
        """Send or re render every waiting draft that needs a card, oldest first.

        Stops starting new cards once ``PASS_BUDGET_S`` has passed; the rest wait
        for the next run.
        """
        started = self._clock()
        outcomes: list[CardOutcome] = []
        for draft_id in self._repo.drafts_needing_cards(limit):
            if self._clock() - started > PASS_BUDGET_S:
                break
            outcomes.append(self.show(draft_id))
        return outcomes

    def show(self, draft_id: str) -> CardOutcome:
        """Show one draft's current revision to the owner with fresh tokens."""
        source = self._repo.card_source(draft_id)
        if source is None:
            return CardOutcome(draft_id, CardResult.NO_CARD)
        prepared = self._prepare(source)
        if isinstance(prepared, CardOutcome):
            return prepared
        return self._deliver(source, prepared)

    def _prepare(self, source: CardSource) -> Card | CardOutcome:
        """The card with a fresh token set, or why none may be shown."""
        draft_id = source.draft_id
        if source.status is not DraftStatus.AWAITING_APPROVAL:
            return CardOutcome(draft_id, CardResult.NOT_WAITING)
        try:
            view = card_view(source, self._links)
            render(view, None)  # refuses a text it cannot frame, before any token exists
        except UnshowableCardError as refused:
            return CardOutcome(draft_id, CardResult.UNSHOWABLE, refused.code)
        except ValueError:
            return CardOutcome(draft_id, CardResult.UNSHOWABLE, "render")
        if source.telegram_message_id is not None:
            self._repo.forget_card_message(draft_id)
        tokens = mint_token_set()
        try:
            self._repo.replace_card_tokens(
                draft_id, source.rev, source.content_hash, tokens.hashes.items()
            )
        except DraftNotAwaitingError:
            return CardOutcome(draft_id, CardResult.NOT_WAITING)
        return render(view, tokens.raw)

    def _deliver(self, source: CardSource, card: Card) -> CardOutcome:
        """Edit the card shown before, or send a new one, and record the message."""
        draft_id = source.draft_id
        shown = source.telegram_message_id
        if shown is not None:
            edited = self._attempt(lambda: self._sender.edit_card(shown, card), repeatable=True)
            if edited is None:
                return self._record(source, shown, CardResult.RERENDERED)
            if edited.code != _EDIT_IMPOSSIBLE:
                return CardOutcome(draft_id, CardResult.SEND_FAILED, edited.code)
        sent = self._attempt(lambda: self._sender.send_card(card), repeatable=False)
        if isinstance(sent, TelegramError):
            result = CardResult.SEND_UNKNOWN if sent.delivered_maybe else CardResult.SEND_FAILED
            return CardOutcome(draft_id, result, sent.code)
        return self._record(source, sent, CardResult.SENT)

    def _record(self, source: CardSource, message_id: int, result: CardResult) -> CardOutcome:
        recorded = self._repo.record_card_message(
            source.draft_id, source.rev, self._sender.owner_chat_id, message_id
        )
        return CardOutcome(source.draft_id, result if recorded else CardResult.STALE)

    def _attempt[T](self, call: Callable[[], T], *, repeatable: bool) -> T | TelegramError:
        """``call`` with bounded retries; the last error when it never succeeds.

        Only a ``repeatable`` call (an edit) is retried after a failure that may
        have been applied; a send is not, so it can never duplicate a card.
        """
        error = TelegramError("not_attempted")
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                return call()
            except TelegramError as failure:
                error = failure
            retryable = error.code in _RETRYABLE or error.code.startswith(("http_5", "api_5"))
            if repeatable and error.code in _UNCERTAIN:
                retryable = True
            if not retryable or attempt == MAX_ATTEMPTS:
                break
            wait = error.retry_after_s
            if wait is None:
                wait = BACKOFF_S * 2 ** (attempt - 1)
            if wait > MAX_WAIT_S:
                break
            self._sleep(wait)
        return error
