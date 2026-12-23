"""The cards service: show a waiting bid draft to the owner (spec 4.5 step 11, 4.6).

A card is rebuilt from the database alone, so the hourly run, ``mcp_task
send_cards`` and reconcile all use this one path. For each draft it:

1. reads the card source and, before any token exists, refuses a draft that is
   not waiting, and cancels one whose card cannot be shown honestly: a stored
   content hash that is not the revision's, a price outside the stored bounds,
   a blocking proposal issue, a revision in another currency than the project,
   or a text the renderer refuses. Submit would refuse each of those, so the
   owner is never offered Approve on them, and cancelling keeps them from
   holding the queue (those never shown first, then the runner's, then oldest). The
   cancel invalidates the draft's unused tokens, and the owner gets a notice
   (the card shown before is replaced by it), built from the project id and the
   reason code only;
2. mints a fresh token set, which invalidates every unused token of the draft
   and clears its recorded message in the same transaction, so a failure from
   here on leaves the draft for reconcile;
3. edits that card in place, or sends a new one when there was none or
   Telegram can no longer edit it, and records the message for the revision,
   unless another job drew the card meanwhile: then every button ends, and the
   next reconcile draws it again.

``redraw`` is the same for decide, after the owner's edit: it only edits the card
the draft has, and it leaves a draft that cannot be shown to the next pass.

Telegram offers no idempotency key, so a send that may have reached it (a
timeout after sending, or a gateway error page) is never repeated, and no new
card is sent after an edit that may have been applied: the next reconcile sends
a fresh card, whose new tokens disable any copy that did arrive. An edit is
repeated, since an edit to the content already shown counts as done. A card
left on screen after a failed edit keeps buttons whose tokens were invalidated;
decide answers their taps with "This draft changed". ``close`` settles the card of a
draft that stopped waiting without the owner's tap. In a pass over many drafts each
stands alone: a database refusal about one is reported and the rest go on. Raw
tokens go only into the card's buttons (spec 8); the MCP server never imports this
module (ADR 0007).
"""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from decimal import Decimal
from enum import StrEnum
from functools import partial
from typing import Protocol

from freelancer_agent.domain.content_hash import ApprovedContent
from freelancer_agent.domain.injection_heuristics import INJECTION_FLAG_PREFIX, InjectionSignal
from freelancer_agent.domain.money import from_minor
from freelancer_agent.domain.pricing_policy import OwnerPriceVerdict, check_owner_price
from freelancer_agent.domain.proposal_checks import AllowedLink, check_proposal
from freelancer_agent.domain.transitions import (
    DraftStatus,
    Reason,
    TransitionContext,
    check_transition,
)
from freelancer_agent.store.repository import (
    MAX_CARDS_PER_PASS,
    CardSource,
    DraftNotAwaitingError,
    Repository,
    StoreError,
)
from freelancer_agent.telegram.client import TelegramError
from freelancer_agent.telegram.render import (
    NOT_ANALYSED,
    Card,
    CardView,
    ClientView,
    StatusNote,
    inert_buttons,
    render,
)
from freelancer_agent.telegram.tokens import mint_token_set

NO_RATIONALE = "none given"
MAX_ATTEMPTS = 3
BACKOFF_S = 1.0
# A flood control wait longer than this is left to the next run.
MAX_WAIT_S = 10.0
# One pass over waiting drafts stops starting new cards after this long.
PASS_BUDGET_S = 120.0
# Telegram itself refused (nothing applied), or asked us to slow down.
_REFUSED_RETRYABLE = frozenset({"connect", "api_429"})
# The call may have been applied and the failure may pass: a timeout, a dropped
# connection, an unreadable reply; also an http_5xx error page from a gateway in
# front of Telegram (matched by prefix).
_UNCERTAIN = frozenset({"timeout", "connection", "bad_response"})
_UNREACHABLE = _REFUSED_RETRYABLE | _UNCERTAIN
# Telegram's answer when the message to edit is gone or can no longer be edited.
_EDIT_IMPOSSIBLE = "api_400"


class CardResult(StrEnum):
    SENT = "sent"
    RERENDERED = "rerendered"
    # No card source: an unknown draft, a reply draft, or a purged project.
    NO_CARD = "no_card"
    NOT_WAITING = "not_waiting"
    # Cancelled, because its card cannot be shown honestly.
    REFUSED = "refused"
    SEND_FAILED = "send_failed"
    # The send or edit may have been applied; reconcile sends a fresh card.
    SEND_UNKNOWN = "send_unknown"
    # Delivered, but the draft moved on or another job drew its card meanwhile, so
    # nothing was recorded.
    STALE = "stale"
    # The card shows how the draft ended and has no buttons.
    CLOSED = "closed"
    # The database refused a step for this draft, for example a lock somebody else
    # kept. A waiting draft gets a fresh card in the next pass, which also disables the
    # buttons of a card that was delivered but not recorded. An ended draft is not
    # tried again: its old card stays, with buttons whose tokens are invalid.
    STORE_FAILED = "store_failed"
    # Not tried: Telegram was down, the pass was out of time, or decide found a card that
    # cannot be shown, which the next pass refuses.
    SKIPPED = "skipped"


@dataclass(frozen=True, slots=True)
class CardOutcome:
    draft_id: str
    result: CardResult
    # A short code (a Telegram error code, a refusal reason or an SQLSTATE), never
    # free text.
    detail: str | None = None
    # For a refusal: the Telegram error code if the owner's notice was not delivered.
    notice_error: str | None = None


def _is_outage(outcome: CardOutcome) -> bool:
    code = outcome.detail
    return code is not None and (code in _UNREACHABLE or code.startswith(("http_5", "api_5")))


def refusal_notice(project_id: int, code: str) -> str:
    """The owner's notice for a refused draft: a fixed sentence, an id and a code.

    No stored text is shown, since the refused content is exactly what cannot be
    trusted.
    """
    return (
        f"Draft for project #{project_id} was cancelled: it cannot be offered for approval"
        f" as stored ({code}). Nothing was submitted."
    )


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

    Raises ``UnshowableCardError`` for anything submit would refuse or the card
    could not show truthfully. The laptop writes MCP revisions directly, so
    nothing stored is taken on trust: the hash is recomputed, the price is
    checked against the stored bounds, and the text is checked again.
    """
    if source.currency != source.project_currency:
        raise UnshowableCardError("currency_mismatch")
    amount = from_minor(source.amount_minor)
    try:
        content_hash = ApprovedContent(
            kind="bid",
            target_id=source.project_id,
            draft_id=source.draft_id,
            rev=source.rev,
            amount=amount,
            currency=source.currency,
            period_days=source.period_days,
            text=source.text,
        ).content_hash()
    except ValueError as invalid:
        raise UnshowableCardError("content_invalid") from invalid
    if content_hash != source.content_hash:
        raise UnshowableCardError("content_hash_mismatch")
    limits = from_minor(source.floor_minor), from_minor(source.ceiling_minor)
    if check_owner_price(amount, *limits) is not OwnerPriceVerdict.ACCEPT:
        raise UnshowableCardError("price_outside_bounds")
    report = check_proposal(source.text, allowed_links)
    if report.issues:
        raise UnshowableCardError(f"proposal_{report.issues[0].value}")
    analysis = source.analysis
    risks: tuple[str, ...] | None = None
    signals: tuple[InjectionSignal, ...] | None = None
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
        amount=amount,
        period_days=source.period_days,
        floor=from_minor(source.floor_minor),
        policy_verified=source.source == "runner",
        adjusted=source.adjusted,
        risks=risks,
        injection_signals=signals,
        injection_flag=source.injection_flag,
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
        code = flag.removeprefix(INJECTION_FLAG_PREFIX)
        if code != flag and code in known:
            signals.append(InjectionSignal(code))
        else:
            # Includes a signal code this version does not know: shown, not lost.
            risks.append(flag)
    return tuple(risks), tuple(signals)


def _amount(minor: int | None) -> Decimal | None:
    return None if minor is None else from_minor(minor)


@dataclass(frozen=True, slots=True)
class _Failure:
    """A call that never succeeded: its last error, and whether any attempt may have applied."""

    error: TelegramError
    uncertain: bool


@dataclass(frozen=True, slots=True)
class _Drawn:
    """A card to send, and the hashes behind its buttons (none in a dry run)."""

    card: Card
    tokens: tuple[str, ...]


class CardsService:
    def __init__(  # noqa: PLR0913 (keyword only options)
        self,
        repo: Repository,
        sender: CardSender,
        allowed_links: tuple[AllowedLink, ...],
        *,
        dry_run: bool = False,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """In a dry run no approval token is made and every button does nothing. A draft
        shown that way still counts as needing a card, so the first real run turns the
        same message into a working one."""
        self.dry_run = dry_run
        self._repo = repo
        self._sender = sender
        self._links = allowed_links
        self._sleep = sleep
        self._clock = clock

    def show_pending(
        self,
        limit: int = MAX_CARDS_PER_PASS,
        *,
        endings: Sequence[tuple[str, StatusNote]] = (),
    ) -> list[CardOutcome]:
        """Close the cards of the drafts in ``endings``, then send or re render every
        waiting draft that needs a card: those never shown first, then the runner's, then
        oldest first.

        Stops starting new cards once ``PASS_BUDGET_S`` has passed; the rest wait
        for the next run. Refused drafts are cancelled, so they never hold the
        front of the queue. When Telegram cannot be reached for an ending, nothing
        more is tried: each call would wait for its own retries to run out. A draft
        whose row the database will not give up is reported and the rest go on.
        """
        started = self._clock()
        outcomes: list[CardOutcome] = []
        down = False
        for draft_id, note in endings:
            if down or self._clock() - started > PASS_BUDGET_S:
                outcomes.append(CardOutcome(draft_id, CardResult.SKIPPED))
                continue
            outcomes.append(self._alone(draft_id, partial(self.close, draft_id, note)))
            down = _is_outage(outcomes[-1])
        if down:
            return outcomes
        for draft_id in self._repo.drafts_needing_cards(limit):
            if self._clock() - started > PASS_BUDGET_S:
                break
            outcomes.append(self._alone(draft_id, partial(self.show, draft_id)))
        return outcomes

    @staticmethod
    def _alone(draft_id: str, step: Callable[[], CardOutcome]) -> CardOutcome:
        try:
            return step()
        except StoreError as error:
            if not error.about_one_row:
                raise
            return CardOutcome(draft_id, CardResult.STORE_FAILED, error.sqlstate)

    def show(self, draft_id: str) -> CardOutcome:
        """Show one draft's current revision to the owner with fresh tokens."""
        source = self._repo.card_source(draft_id)
        if source is None:
            return CardOutcome(draft_id, CardResult.NO_CARD)
        if source.status is not DraftStatus.AWAITING_APPROVAL:
            return CardOutcome(draft_id, CardResult.NOT_WAITING)
        try:
            drawn = self._draw(source)
        except UnshowableCardError as refused:
            return self._refuse(source, refused.code)
        if drawn is None:
            return CardOutcome(draft_id, CardResult.NOT_WAITING)
        return self._deliver(source, drawn)

    def redraw(self, draft_id: str) -> CardOutcome:
        """Show the current revision on the card the draft has, with fresh tokens.

        For decide, which may not record a new message as the card, and whose acts count
        as the owner's. So what it cannot do is left to the next pass, and that finds the
        draft without a working card: sending a new one, and cancelling a draft that
        cannot be shown.
        """
        if self.dry_run:
            raise ValueError("decide has no dry run")
        source = self._repo.card_source(draft_id)
        if source is None or source.telegram_message_id is None:
            return CardOutcome(draft_id, CardResult.NO_CARD)
        if source.status is not DraftStatus.AWAITING_APPROVAL:
            return CardOutcome(draft_id, CardResult.NOT_WAITING)
        try:
            drawn = self._draw(source)
        except UnshowableCardError as refused:
            return CardOutcome(draft_id, CardResult.SKIPPED, refused.code)
        if drawn is None:
            return CardOutcome(draft_id, CardResult.NOT_WAITING)
        shown = source.telegram_message_id
        failed = self._edit(draft_id, shown, drawn.card)
        if failed is not None:
            if failed.result is CardResult.SEND_UNKNOWN:
                self._repo.release_card(draft_id, drawn.tokens)
            return failed
        kept = self._repo.keep_card_message(draft_id, source.rev, shown, drawn.tokens)
        return CardOutcome(draft_id, CardResult.RERENDERED if kept else CardResult.STALE)

    def close(self, draft_id: str, note: StatusNote) -> CardOutcome:
        """Show on a draft's existing card how it ended, and remove the buttons.

        Mints no tokens and never sends a new message: a card that can no longer
        be edited keeps buttons whose tokens are already invalid.
        """
        source = self._repo.card_source(draft_id)
        if source is None or source.telegram_message_id is None:
            return CardOutcome(draft_id, CardResult.NO_CARD)
        if source.status is DraftStatus.AWAITING_APPROVAL:
            raise ValueError("a waiting draft keeps its card")
        shown = source.telegram_message_id
        try:
            card = render(replace(card_view(source, self._links), note=note), None)
        except (UnshowableCardError, ValueError):
            card = Card(text=f"Draft for project #{source.project_id}: {note.value}", buttons=())
        return self._edit(draft_id, shown, card) or CardOutcome(draft_id, CardResult.CLOSED)

    def _edit(self, draft_id: str, shown: int, card: Card) -> CardOutcome | None:
        """Edit that message and no other; the outcome if it failed."""
        edited = self._attempt(lambda: self._sender.edit_card(shown, card), repeatable=True)
        if not isinstance(edited, _Failure):
            return None
        result = CardResult.SEND_UNKNOWN if edited.uncertain else CardResult.SEND_FAILED
        return CardOutcome(draft_id, result, edited.error.code)

    def _draw(self, source: CardSource) -> _Drawn | None:
        """The card to send; None if the draft stopped waiting.

        Raises ``UnshowableCardError`` before any token exists.
        """
        try:
            view = replace(card_view(source, self._links), test=self.dry_run)
            render(view, None)  # refuses a text it cannot frame
        except ValueError as invalid:
            raise UnshowableCardError("render") from invalid
        return self._inert(source, view) if self.dry_run else self._live(source, view)

    def _live(self, source: CardSource, view: CardView) -> _Drawn | None:
        """The card with a fresh token set."""
        tokens = mint_token_set()
        try:
            self._repo.replace_card_tokens(
                source.draft_id,
                source.rev,
                source.content_hash,
                tokens.hashes.items(),
            )
        except DraftNotAwaitingError:
            return None
        return _Drawn(render(view, tokens.raw), tuple(tokens.hashes.values()))

    def _inert(self, source: CardSource, view: CardView) -> _Drawn | None:
        """The card of a dry run; older tokens go too, or the draft would seem to have
        a working card and never get one."""
        if not self._repo.drop_card_tokens(source.draft_id, source.rev):
            return None
        return _Drawn(replace(render(view, None), buttons=inert_buttons()), ())

    def _refuse(self, source: CardSource, code: str) -> CardOutcome:
        """Cancel the draft, then tell the owner with a notice built from codes only."""
        # The edge needs no recovery count or approval, so the context is inert.
        check_transition(
            DraftStatus.AWAITING_APPROVAL,
            DraftStatus.CANCELLED,
            Reason.CARD_REFUSED,
            TransitionContext(unknown_recoveries=0, approval_valid=False),
        )
        if not self._repo.refuse_card(source.draft_id, source.rev, code):
            return CardOutcome(source.draft_id, CardResult.NOT_WAITING)
        notice = Card(text=refusal_notice(source.project_id, code), buttons=())
        # Replaces the card shown before and removes its (already invalidated)
        # buttons. Nothing resends a notice later, since a cancelled draft never
        # needs a card again: one still lost after the retries is reported.
        put = self._put(source.telegram_message_id, notice)
        lost = put.error.code if isinstance(put, _Failure) else None
        return CardOutcome(source.draft_id, CardResult.REFUSED, code, notice_error=lost)

    def _deliver(self, source: CardSource, drawn: _Drawn) -> CardOutcome:
        """Edit the card shown before, or send a new one, and record the message."""
        draft_id = source.draft_id
        shown = source.telegram_message_id
        put = self._put(shown, drawn.card)
        if isinstance(put, _Failure):
            if not put.uncertain:
                return CardOutcome(draft_id, CardResult.SEND_FAILED, put.error.code)
            self._repo.release_card(draft_id, drawn.tokens)
            return CardOutcome(draft_id, CardResult.SEND_UNKNOWN, put.error.code)
        recorded = self._repo.record_card_message(
            draft_id, source.rev, self._sender.owner_chat_id, put, drawn.tokens
        )
        if not recorded:
            return CardOutcome(draft_id, CardResult.STALE)
        return CardOutcome(draft_id, CardResult.RERENDERED if put == shown else CardResult.SENT)

    def _put(self, shown: int | None, card: Card) -> int | _Failure:
        """Show ``card`` in place of message ``shown``, or as a new message; its message id.

        A new message follows an edit only when Telegram definitely refused it:
        an edit that may have applied already shows this content.
        """
        if shown is not None:
            edited = self._attempt(lambda: self._sender.edit_card(shown, card), repeatable=True)
            if not isinstance(edited, _Failure):
                return shown
            if edited.uncertain or edited.error.code != _EDIT_IMPOSSIBLE:
                return edited
        return self._attempt(lambda: self._sender.send_card(card), repeatable=False)

    def _attempt[T](self, call: Callable[[], T], *, repeatable: bool) -> T | _Failure:
        """``call`` with bounded retries.

        A failure Telegram itself reported (or a refused connection) is retried.
        A failure that may have been applied is retried only for a
        ``repeatable`` call (an edit); a send stops there, so it can never
        duplicate a card.
        """
        uncertain = False
        error = TelegramError("not_attempted")
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                return call()
            except TelegramError as failure:
                error = failure
            transient = error.code in _UNCERTAIN or error.code.startswith("http_5")
            uncertain = uncertain or error.delivered_maybe or transient
            refused = error.code in _REFUSED_RETRYABLE or error.code.startswith("api_5")
            if not (refused or (repeatable and transient)) or attempt == MAX_ATTEMPTS:
                break
            wait = error.retry_after_s
            if wait is None:
                wait = BACKOFF_S * 2 ** (attempt - 1)
            if wait > MAX_WAIT_S:
                break
            self._sleep(wait)
        return _Failure(error, uncertain)
