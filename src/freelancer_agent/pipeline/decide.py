"""Do what one Telegram event of the owner asks for (spec 4.4), as fa_approver.

What the owner decides is stored first, in one transaction; only then is Telegram told.
So a failure on the way to Telegram never undoes a decision, and a repeated delivery of
the event does nothing. What such a failure leaves behind the next hourly run repairs:
it shows a card again that has no working button or whose question nobody can answer, and
starts the submit of an approved draft that nobody started.

Message ids from the event are used only after a valid button was tapped. For anything
else they prove nothing, since whoever can start the workflow can write them.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final, assert_never

from freelancer_agent.domain.owner_edits import (
    BidRevision,
    EditRefusal,
    edit_price,
    edit_text,
)
from freelancer_agent.domain.proposal_checks import AllowedLink
from freelancer_agent.domain.transitions import DraftStatus
from freelancer_agent.pipeline.cards import CardOutcome, CardResult, CardsService
from freelancer_agent.store.decisions import (
    Answer,
    AnswerResult,
    DecisionRepository,
    Tap,
    Tapped,
    TapResult,
)
from freelancer_agent.store.repository import StoreError
from freelancer_agent.telegram.client import TelegramClient
from freelancer_agent.telegram.commands import Switch, confirmation, confirmed, status_card
from freelancer_agent.telegram.delivery import Failure, attempt
from freelancer_agent.telegram.event import (
    Command,
    CommandEvent,
    Event,
    OtherEvent,
    ReplyEvent,
    TapEvent,
)
from freelancer_agent.telegram.prompts import edit_prompt, refusal_text
from freelancer_agent.telegram.render import Action, Card, StatusNote
from freelancer_agent.telegram.tokens import mint_token

DRAFT_CHANGED: Final = (
    "This draft changed or no longer waits for approval. If there is a newer card, use that one."
)
SWITCH_OUTDATED: Final = "That button no longer works. Send /pause or /resume again."
ANSWER_OUTDATED: Final = "That question is closed. Use the buttons of the latest card."
NOT_A_QUESTION: Final = "That message takes no answer. Use the buttons of a card."
_OLD_BUTTONS: Final = "The card may not show it, but its buttons no longer work."
_SAVED: Final = "Your change is saved."
# An update that failed on the way may have arrived, and then the buttons do work.
_NEW_CARD: Final = (
    f"{_SAVED} If the card still shows the old bid, its buttons no longer work."
    " A new card comes with the next hourly run, unless you decide before that."
)
_UNCHECKED: Final = (
    f"{_SAVED} If the card still shows the old bid, its buttons no longer work."
    " Send /status to see how many bids wait for you."
)
_NO_CARD: Final = (
    f"{_SAVED} But it cannot be shown on a card."
    " The next hourly run closes this draft and tells you why."
)
_NOT_READ: Final = "Approved bids could not be read. The next hourly run starts their submits."


@dataclass(frozen=True, slots=True)
class Decided:
    # A code for the log.
    outcome: str
    # The draft the owner approved, to be submitted by the next job.
    approved_draft: str | None = None
    # Codes of what the owner could not be told or shown.
    faults: tuple[str, ...] = ()
    # Why the card does not show what it should, for the log. The owner was told.
    card_problem: str | None = None


class Decider:
    def __init__(  # noqa: PLR0913 (keyword only options)
        self,
        repo: DecisionRepository,
        cards: CardsService,
        telegram: TelegramClient,
        *,
        links: tuple[AllowedLink, ...],
        draft_ttl: timedelta,
        github_run_id: int,
        start_submit: Callable[[str], str | None] | None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        """``start_submit`` starts one submit run and returns None, or a code if it
        failed; without it submits are switched off."""
        self._repo = repo
        self._cards = cards
        self._telegram = telegram
        self._links = links
        self._draft_ttl = draft_ttl
        self._run_id = github_run_id
        self._start_submit = start_submit
        self._sleep = sleep
        self._faults: list[str] = []
        self._card_problem: str | None = None

    def handle(self, event: Event) -> Decided:
        self._faults, self._card_problem = [], None
        approved: str | None = None
        match event:
            case TapEvent():
                tapped = self._repo.apply_tap(
                    Tap(
                        event.update_id,
                        event.token_hash,
                        user_id=self._telegram.owner_chat_id,
                        chat_id=self._telegram.owner_chat_id,
                        github_run_id=self._run_id,
                    )
                )
                if tapped.result is TapResult.APPROVED:
                    approved = tapped.draft_id
                self._after_tap(tapped, event.message_id)
                outcome = f"tap_{tapped.result.value}"
            case ReplyEvent():
                outcome = f"answer_{self._answer(event).value}"
            case CommandEvent():
                self._command(event.command)
                outcome = f"command_{event.command.name.lower()}"
            case OtherEvent():
                outcome = "nothing_to_do"
            case _:
                assert_never(event)
        return Decided(outcome, approved, tuple(self._faults), self._card_problem)

    def _after_tap(self, tapped: Tapped, message_id: int) -> None:
        match tapped.result:
            case TapResult.APPROVED:
                self._close(tapped, StatusNote.APPROVED)
            case TapResult.REJECTED:
                self._close(tapped, StatusNote.REJECTED)
            case TapResult.EDIT_PRICE | TapResult.EDIT_TEXT:
                self._ask(tapped)
            case TapResult.PAUSED:
                self._replace(message_id, confirmed(Switch.PAUSE))
            case TapResult.RESUMED:
                done = confirmed(Switch.RESUME)
                self._replace(message_id, Card(f"{done.text}\n{self._start_submits()}", ()))
            case TapResult.OUTDATED:
                self._say(SWITCH_OUTDATED if tapped.draft_id is None else DRAFT_CHANGED)
            case TapResult.DUPLICATE | TapResult.UNKNOWN_TOKEN:
                pass
            case _:
                assert_never(tapped.result)

    def _close(self, tapped: Tapped, note: StatusNote) -> None:
        draft_id = _known(tapped.draft_id)
        if self._card(lambda: self._cards.close(draft_id, note)) is not CardResult.CLOSED:
            self._say(f"{note.value}. {_OLD_BUTTONS}")

    def _ask(self, tapped: Tapped) -> None:
        prompt_id, draft_id = _known(tapped.prompt_id), _known(tapped.draft_id)
        try:
            current = self._repo.bid(draft_id, _known(tapped.rev))
            if current is None:  # It expired or changed in this very moment.
                self._say(DRAFT_CHANGED)
                return
            prompt = edit_prompt(Action(tapped.result.value), current)
            sent = self._attempt(lambda: self._telegram.ask(prompt), repeatable=False)
            if isinstance(sent, Failure):
                self._faults.append(f"prompt:{sent.error.code}")
                # It may have arrived. Approve and Reject stay good then, and a question
                # without a message brings the card back after a while.
                if not sent.uncertain:
                    self._repo.prompt_not_sent(prompt_id)
            else:
                self._repo.prompt_sent(prompt_id, sent)
        except StoreError as error:
            # The card comes back like that of an uncertain question.
            self._faults.append(f"prompt:store:{error.sqlstate}")

    def _start_submits(self) -> str:
        if self._start_submit is None:
            return "Submitting is switched off, so approved bids keep waiting."
        try:
            drafts = self._repo.open_bid_drafts(self._draft_ttl)
        except StoreError as error:
            self._faults.append(f"submits:store:{error.sqlstate}")
            return _NOT_READ
        approved = [draft for draft in drafts if draft.status is DraftStatus.APPROVED]
        valid = [draft for draft in approved if not draft.lapsed]
        requested = 0
        for draft in valid:
            code = self._start_submit(draft.draft_id)
            if code is not None:
                # The others would fail the same way; the next hourly run starts them.
                self._faults.append(f"dispatch:{code}")
                break
            requested += 1
        # The job of each may still refuse, so nothing is said to have started.
        return _submits_text(requested, len(valid) - requested, len(approved) - len(valid))

    def _answer(self, event: ReplyEvent) -> AnswerResult:
        def edit(action: Action, current: BidRevision) -> BidRevision | EditRefusal:
            if action is Action.EDIT_PRICE:
                return edit_price(current, event.text)
            return edit_text(current, event.text, self._links)

        done = self._repo.apply_answer(
            Answer(
                event.update_id,
                self._telegram.owner_chat_id,
                event.reply_to_message_id,
                self._run_id,
            ),
            edit,
        )
        match done.result:
            case AnswerResult.EDITED:
                self._redraw(_known(done.current))
            case AnswerResult.REFUSED:
                if done.refusal is None or done.current is None:
                    raise ValueError("a refused answer names its reason")
                self._say(refusal_text(done.refusal, done.current))
            case AnswerResult.OUTDATED:
                self._say(ANSWER_OUTDATED)
            case AnswerResult.NO_PROMPT:
                self._say(NOT_A_QUESTION)
            case AnswerResult.DUPLICATE:
                pass
            case _:
                assert_never(done.result)
        return done.result

    def _redraw(self, new: BidRevision) -> None:
        shown = self._card(lambda: self._cards.redraw(new.draft_id))
        if shown is CardResult.RERENDERED:
            return
        if shown is CardResult.SKIPPED:
            self._say(_NO_CARD)
            return
        try:
            waits = self._repo.bid(new.draft_id, new.rev) is not None
        except StoreError:  # It may have ended meanwhile, so nothing is promised.
            self._say(_UNCHECKED)
            return
        # Only a draft that still waits gets a new card.
        self._say(_NEW_CARD if waits else f"{_SAVED} {DRAFT_CHANGED}")

    def _command(self, command: Command) -> None:
        match command:
            case Command.STATUS:
                self._send(status_card(self._repo.status(), datetime.now(UTC)))
            case Command.PAUSE:
                self._offer(Switch.PAUSE)
            case Command.RESUME:
                self._offer(Switch.RESUME)
            case _:
                assert_never(command)

    def _offer(self, switch: Switch) -> None:
        raw, digest = mint_token()
        self._repo.offer_switch(switch.value, digest, self._run_id)
        self._send(confirmation(switch, raw))

    def _card(self, step: Callable[[], CardOutcome]) -> CardResult:
        """Update the card. The decision is stored already, so not even the database may
        stop what follows."""
        try:
            shown = step()
        except StoreError as error:
            shown = CardOutcome("", CardResult.STORE_FAILED, error.sqlstate)
        if shown.result not in {CardResult.CLOSED, CardResult.RERENDERED}:
            self._card_problem = ":".join(filter(None, (shown.result.value, shown.detail)))
        return shown.result

    def _replace(self, message_id: int, card: Card) -> None:
        edited = self._attempt(lambda: self._telegram.edit_card(message_id, card), repeatable=True)
        if not isinstance(edited, Failure):
            return
        if edited.uncertain:  # It may show already, and a second message would confuse.
            self._faults.append(f"message:{edited.error.code}")
        else:
            self._send(card)

    def _say(self, text: str) -> None:
        self._send(Card(text, ()))

    def _send(self, card: Card) -> None:
        sent = self._attempt(lambda: self._telegram.send_card(card), repeatable=False)
        if isinstance(sent, Failure):
            self._faults.append(f"message:{sent.error.code}")

    def _attempt[T](self, call: Callable[[], T], *, repeatable: bool) -> T | Failure:
        return attempt(call, repeatable=repeatable, sleep=self._sleep)


def _submits_text(requested: int, left: int, lapsed: int) -> str:
    lines: list[str] = []
    if requested:
        lines.append(f"Submit requested for {_bids(requested)}.")
    if left:
        lines.append(f"Submit not requested for {_bids(left)}. The next hourly run tries again.")
    if lapsed:
        lines.append(f"Too old to submit: {_bids(lapsed)}.")
    return "\n".join(lines) or "No approved bids are waiting."


def _bids(count: int) -> str:
    return "1 bid" if count == 1 else f"{count} bids"


def _known[T](value: T | None) -> T:
    if value is None:
        raise ValueError("the decision lacks what its result needs")
    return value
