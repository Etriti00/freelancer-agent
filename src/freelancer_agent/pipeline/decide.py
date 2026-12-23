"""Do what one Telegram event of the owner asks for (spec 4.4), as fa_approver.

What the owner decides is stored first, in one transaction; only then is Telegram told.
So a failure on the way to Telegram never undoes a decision, and a repeated delivery of
the event does nothing. What such a failure leaves behind the next hourly run repairs:
it shows a card again that has no working button, and starts the submit of an approved
draft that nobody started.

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

DRAFT_CHANGED: Final = "This draft changed, use the latest card."
SWITCH_OUTDATED: Final = "That button no longer works. Send /pause or /resume again."
ANSWER_OUTDATED: Final = "That question is closed. Use the buttons of the latest card."
NOT_A_QUESTION: Final = "That message takes no answer. Use the buttons of a card."
_CARD_LATER: Final = "The card could not be updated"


@dataclass(frozen=True, slots=True)
class Decided:
    # A code for the log.
    outcome: str
    # The draft the owner approved, to be submitted by the next job.
    approved_draft: str | None = None
    # Codes of what the owner could not be told or shown.
    faults: tuple[str, ...] = ()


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

    def handle(self, event: Event) -> Decided:
        self._faults = []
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
        return Decided(outcome, approved, tuple(self._faults))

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
        code = self._card(lambda: self._cards.close(draft_id, note), CardResult.CLOSED)
        if code is not None:
            self._say(f"{note.value}. {_CARD_LATER}, its buttons no longer work.")

    def _ask(self, tapped: Tapped) -> None:
        prompt_id, draft_id = _known(tapped.prompt_id), _known(tapped.draft_id)
        current = self._repo.bid(draft_id, tapped.rev or 0)
        if current is None:  # It expired or changed in this very moment.
            self._say(DRAFT_CHANGED)
            return
        prompt = edit_prompt(Action(tapped.result.value), current)
        sent = self._attempt(lambda: self._telegram.ask(prompt), repeatable=False)
        if isinstance(sent, Failure):
            self._repo.prompt_not_sent(prompt_id)
            self._faults.append(f"prompt:{sent.error.code}")
            return
        self._repo.prompt_sent(prompt_id, sent)

    def _start_submits(self) -> str:
        if self._start_submit is None:
            return "Submits are switched off, so approved bids go on waiting."
        started = lapsed = 0
        for draft in self._repo.open_bid_drafts(self._draft_ttl):
            if draft.status is not DraftStatus.APPROVED:
                continue
            if draft.lapsed:
                lapsed += 1
                continue
            code = self._start_submit(draft.draft_id)
            if code is not None:
                # The others would fail the same way; the next hourly run starts them.
                self._faults.append(f"dispatch:{code}")
                break
            started += 1
        return f"Submits started: {started}. Too old to submit: {lapsed}."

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
                draft_id = _known(done.draft_id)
                code = self._card(lambda: self._cards.redraw(draft_id), CardResult.RERENDERED)
                if code is not None:
                    self._say(f"Saved. {_CARD_LATER}, a new one comes with the next hourly run.")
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

    def _command(self, command: Command) -> None:
        if command is Command.STATUS:
            self._send(status_card(self._repo.status(), datetime.now(UTC)))
            return
        switch = Switch.PAUSE if command is Command.PAUSE else Switch.RESUME
        raw, digest = mint_token()
        self._repo.offer_switch(switch.value, digest, self._run_id)
        self._send(confirmation(switch, raw))

    def _card(self, step: Callable[[], CardOutcome], wanted: CardResult) -> str | None:
        """Update the card; a code if it does not show what it should. The decision is
        stored already, so not even the database may stop what follows."""
        try:
            shown = step()
        except StoreError as error:
            return f"store:{error.sqlstate}"
        return None if shown.result is wanted else shown.result.value

    def _replace(self, message_id: int, card: Card) -> None:
        edited = self._attempt(lambda: self._telegram.edit_card(message_id, card), repeatable=True)
        if isinstance(edited, Failure):
            self._send(card)

    def _say(self, text: str) -> None:
        self._send(Card(text, ()))

    def _send(self, card: Card) -> None:
        sent = self._attempt(lambda: self._telegram.send_card(card), repeatable=False)
        if isinstance(sent, Failure):
            self._faults.append(f"message:{sent.error.code}")

    def _attempt[T](self, call: Callable[[], T], *, repeatable: bool) -> T | Failure:
        return attempt(call, repeatable=repeatable, sleep=self._sleep)


def _known(value: str | None) -> str:
    if value is None:
        raise ValueError("the decision names no draft or prompt")
    return value
