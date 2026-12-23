"""Apply one tap or one typed answer of the owner, as the approver role (fa_approver).

A tap is the only way a draft is approved (ADR 0004); an answer only makes its next
revision. Everything one of them changes happens in one transaction, together with the
row that marks the Telegram update as seen, so a repeated delivery finds either nothing
or all of it. An event that decides nothing (a forged or old button, a refused answer)
leaves no such row, so it may be noted or answered again. What Telegram has to be told
afterwards is the caller's business; no message is sent from here.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Final

from freelancer_agent.domain.owner_edits import BidRevision, EditRefusal
from freelancer_agent.domain.transitions import (
    DraftStatus,
    Reason,
    TransitionContext,
    check_transition,
)
from freelancer_agent.store.repository import Repository
from freelancer_agent.telegram.render import Action

# How long the owner may take to answer an edit prompt; never longer than the draft.
PROMPT_TTL: Final = timedelta(hours=1)
# How long the button that confirms /pause or /resume works.
COMMAND_TTL: Final = timedelta(minutes=10)
_MAX_BIGINT: Final = 2**63 - 1
_TOKEN_HASH: Final = re.compile(r"[0-9a-f]{64}")


class TapResult(StrEnum):
    APPROVED = "approved"
    REJECTED = "rejected"
    EDIT_PRICE = "edit_price"
    EDIT_TEXT = "edit_text"
    PAUSED = "paused"
    RESUMED = "resumed"
    # Telegram delivered this update before; nothing may be done or said again.
    DUPLICATE = "duplicate"
    # No such token: a forged tap, or one whose draft was purged. Noted each time, since
    # such an update is never marked as seen.
    UNKNOWN_TOKEN = "unknown_token"  # noqa: S105
    # The token was real, but it was used or replaced, or its time is over.
    OUTDATED = "outdated"


@dataclass(frozen=True, slots=True)
class Tap:
    update_id: int
    # SHA 256 of the token in the button; the raw one never reaches the database.
    token_hash: str
    user_id: int
    chat_id: int
    github_run_id: int

    def __post_init__(self) -> None:
        _check_ids(self.update_id, self.user_id, self.chat_id, self.github_run_id)
        if not _TOKEN_HASH.fullmatch(self.token_hash):
            raise ValueError("a tap carries the SHA 256 of its token in lowercase hex")


@dataclass(frozen=True, slots=True)
class Tapped:
    result: TapResult
    draft_id: str | None = None
    rev: int | None = None
    # The prompt to send now, for the two edits.
    prompt_id: str | None = None


class AnswerResult(StrEnum):
    EDITED = "edited"
    # The answer was no good; the prompt stays open for another one.
    REFUSED = "refused"
    DUPLICATE = "duplicate"
    # A reply to some other message.
    NO_PROMPT = "no_prompt"
    # The prompt was answered before, its time is over, or the draft moved on.
    OUTDATED = "outdated"


@dataclass(frozen=True, slots=True)
class Answer:
    update_id: int
    chat_id: int
    prompt_message_id: int
    github_run_id: int

    def __post_init__(self) -> None:
        _check_ids(self.update_id, self.chat_id, self.prompt_message_id, self.github_run_id)


@dataclass(frozen=True, slots=True)
class Answered:
    result: AnswerResult
    draft_id: str | None = None
    action: Action | None = None
    # What was refused, and against which revision.
    refusal: EditRefusal | None = None
    current: BidRevision | None = None


@dataclass(frozen=True, slots=True)
class Status:
    """What ``/status`` tells the owner."""

    paused: bool
    # Bids only, like everything the hourly run counts.
    waiting: int
    approved: int
    # Claimed or sent, without an answer from Freelancer so far.
    unconfirmed: int
    last_run: datetime | None
    last_outcome: str | None


type Edit = Callable[[Action, BidRevision], BidRevision | EditRefusal]


def _check_ids(*ids: int) -> None:
    if any(not 0 < number <= _MAX_BIGINT for number in ids):
        raise ValueError("ids from Telegram and GitHub are positive bigints")


def _kind(cause: Tap | Answer) -> str:
    return "callback" if isinstance(cause, Tap) else "reply"


_PAUSE: Final = {"pause": (True, TapResult.PAUSED), "resume": (False, TapResult.RESUMED)}


class DecisionRepository(Repository):
    """The repository with what only the decide job may do."""

    def apply_tap(self, tap: Tap) -> Tapped:
        return self._run("apply a tap", lambda: self._apply(tap))

    def apply_answer(self, answer: Answer, edit: Edit) -> Answered:
        """``edit`` turns the current revision into the next one, or refuses. It runs
        while the draft is locked, so it must be pure."""
        return self._run("apply an answer", lambda: self._answer(answer, edit))

    def offer_switch(self, action: str, digest: str, github_run_id: int) -> None:
        """Store the token of a button that confirms ``/pause`` or ``/resume``.

        Earlier confirmations of the same action end, so that repeated commands leave
        no pile of live buttons behind. The other action keeps its button: a forged
        ``/resume`` could otherwise end every ``/pause`` before the owner taps it.
        """
        if action not in _PAUSE:
            raise ValueError("only pause and resume are confirmed")
        if not _TOKEN_HASH.fullmatch(digest):
            raise ValueError("a token is stored as its SHA 256 in lowercase hex")
        _check_ids(github_run_id)

        def work() -> None:
            self._lock_switch()
            self._db.execute(
                "UPDATE approval_tokens SET used_at = clock_timestamp()"
                " WHERE draft_id IS NULL AND action = %s AND used_at IS NULL",
                (action,),
            )
            self._db.execute(
                "INSERT INTO approval_tokens (token_hash, action, expires_at)"
                " VALUES (%s, %s, clock_timestamp() + %s)",
                (digest, action, COMMAND_TTL),
            )
            details: dict[str, object] = {"action": action, "github_run_id": github_run_id}
            self._insert_audit("switch_offered", None, None, None, details)

        self._run("offer a switch", work)

    def status(self) -> Status:
        row = self._run(
            "read the status",
            lambda: self._db.execute(
                "SELECT s.paused,"
                " (SELECT count(*) FROM drafts WHERE kind = 'bid'"
                "   AND status = 'awaiting_approval' AND expires_at > clock_timestamp()),"
                " (SELECT count(*) FROM drafts WHERE kind = 'bid' AND status = 'approved'),"
                " (SELECT count(*) FROM drafts WHERE kind = 'bid'"
                "   AND status IN ('submitting', 'submit_unknown')),"
                " r.started_at, r.outcome FROM runtime_state s"
                " LEFT JOIN LATERAL (SELECT started_at, outcome FROM runs"
                "   WHERE kind = 'hourly' ORDER BY started_at DESC LIMIT 1) r ON true"
            ).fetchone(),
        )
        if row is None:
            raise LookupError("runtime_state has no row")
        return Status(*row)

    def bid(self, draft_id: str, rev: int) -> BidRevision | None:
        """What an edit of this revision starts from, if it still waits for the owner."""
        return self._run("read a bid", lambda: self._waiting_revision(draft_id, rev))

    def prompt_sent(self, prompt_id: str, message_id: int) -> None:
        """Only from now on can the prompt be answered."""
        _check_ids(message_id)
        stored = self._run(
            "record a prompt message",
            lambda: (
                self._db.execute(
                    "UPDATE pending_prompts SET prompt_message_id = %s"
                    " WHERE id = %s AND prompt_message_id IS NULL",
                    (message_id, prompt_id),
                ).rowcount
            ),
        )
        if stored != 1:
            raise ValueError("the prompt is unknown or was sent before")

    def prompt_not_sent(self, prompt_id: str) -> None:
        """Nobody can answer it, and every button of the card goes, so that the next
        hourly run shows the card again with working ones. Nothing happens if the prompt
        was closed before: a slow job may come after that new card and its prompts."""

        def work() -> None:
            draft_id = self._scalar(
                "SELECT d.id::text FROM drafts d JOIN pending_prompts p ON p.draft_id = d.id"
                " WHERE p.id = %s FOR NO KEY UPDATE OF d",
                (prompt_id,),
            )
            is_open = self._db.execute(
                "SELECT 1 FROM pending_prompts WHERE id = %s AND consumed_at IS NULL",
                (prompt_id,),
            ).fetchone()
            if is_open is not None:
                self._close_card(draft_id)

        self._run("close a prompt", work)

    def _answer(self, answer: Answer, edit: Edit) -> Answered:
        prompt = self._db.execute(
            "SELECT id::text, draft_id::text, rev, action FROM pending_prompts"
            " WHERE chat_id = %s AND prompt_message_id = %s",
            (answer.chat_id, answer.prompt_message_id),
        ).fetchone()
        if prompt is None:
            return Answered(AnswerResult.NO_PROMPT)
        prompt_id, draft_id, rev = prompt[:3]
        action = Action(prompt[3])
        current = self._waiting_revision(draft_id, rev)
        is_open = self._db.execute(
            "SELECT 1 FROM pending_prompts WHERE id = %s AND consumed_at IS NULL"
            " AND expires_at > clock_timestamp()",
            (prompt_id,),
        ).fetchone()
        if current is None or is_open is None:
            # The same update may have been ahead in the queue and have closed the prompt.
            # Only then its number matters: a forged event may have used it.
            if self._seen(answer):
                return Answered(AnswerResult.DUPLICATE, draft_id, action)
            self._note("answer_outdated", answer, draft_id)
            return Answered(AnswerResult.OUTDATED, draft_id, action)
        edited = edit(action, current)
        if isinstance(edited, EditRefusal):
            self._note("answer_refused", answer, draft_id, rev=rev, problem=edited.problem.value)
            return Answered(AnswerResult.REFUSED, draft_id, action, edited, current)
        same = replace(
            edited,
            amount_minor=current.amount_minor,
            period_days=current.period_days,
            text=current.text,
        )
        if same != replace(current, rev=rev + 1):
            raise ValueError("an edit changes only the price, the period or the text")
        self._remember(answer)
        self._add_revision(edited)
        self._close_card(draft_id)
        content_hash = edited.content_hash()
        self._note(
            f"answer_{action.value}", answer, draft_id, rev=edited.rev, content_hash=content_hash
        )
        return Answered(AnswerResult.EDITED, draft_id, action, current=edited)

    def _waiting_revision(self, draft_id: str, rev: int) -> BidRevision | None:
        """Lock the draft; its revision ``rev`` if that is what waits for the owner."""
        waiting = self._db.execute(
            "SELECT project_id FROM drafts WHERE id = %s AND status = 'awaiting_approval'"
            " AND kind = 'bid' AND current_rev = %s AND expires_at > clock_timestamp()"
            " FOR NO KEY UPDATE",
            (draft_id, rev),
        ).fetchone()
        if waiting is None:
            return None
        row = self._db.execute(
            "SELECT amount_minor, currency, period_days, text, floor_minor, ceiling_minor"
            " FROM draft_revisions WHERE draft_id = %s AND rev = %s",
            (draft_id, rev),
        ).fetchone()
        return None if row is None else BidRevision(waiting[0], draft_id, rev, *row)

    def _add_revision(self, new: BidRevision) -> None:
        """The limits and the currency are copied from the row before, not from ``new``. So
        is what the policy adjusted, until the owner sets a price of their own."""
        self._db.execute(
            "INSERT INTO draft_revisions (draft_id, rev, amount_minor, currency, period_days,"
            " text, content_hash, author, floor_minor, ceiling_minor, exchange_rate,"
            " hours_low_clamped, policy_adjustments)"
            " SELECT draft_id, %s, %s, currency, %s, %s, %s, 'owner', floor_minor,"
            " ceiling_minor, exchange_rate, hours_low_clamped,"
            " CASE WHEN amount_minor = %s THEN policy_adjustments ELSE '[]'::jsonb END"
            " FROM draft_revisions WHERE draft_id = %s AND rev = %s",
            (
                new.rev,
                new.amount_minor,
                new.period_days,
                new.text,
                new.content_hash(),
                new.amount_minor,
                new.draft_id,
                new.rev - 1,
            ),
        )
        self._db.execute(
            "UPDATE drafts SET current_rev = %s WHERE id = %s", (new.rev, new.draft_id)
        )

    def _apply(self, tap: Tap) -> Tapped:
        token = self._db.execute(
            "SELECT draft_id::text, action FROM approval_tokens WHERE token_hash = %s",
            (tap.token_hash,),
        ).fetchone()
        if token is None:
            self._note("tap_unknown_token", tap, None)
            return Tapped(TapResult.UNKNOWN_TOKEN)
        if self._seen(tap):
            return Tapped(TapResult.DUPLICATE)
        draft_id, action = token
        if draft_id is None:
            return self._switch(tap, action)
        return self._decide(tap, draft_id, action)

    def _decide(self, tap: Tap, draft_id: str, action: str) -> Tapped:
        # The draft before its token, as everywhere: card sending takes them in this
        # order, and it may replace the token while this waits.
        draft = self._db.execute(
            "SELECT status, current_rev, expires_at > clock_timestamp() FROM drafts"
            " WHERE id = %s FOR NO KEY UPDATE",
            (draft_id,),
        ).fetchone()
        token = self._take_token(tap)
        if draft is None or token is None:
            return self._outdated(tap, draft_id, action)
        status, current_rev, alive = draft
        rev, content_hash = token
        if status != "awaiting_approval" or rev != current_rev or not alive:
            return self._outdated(tap, draft_id, action)
        self._remember(tap)
        prompt_id: str | None = None
        if action == "approve":
            result = TapResult.APPROVED
            self._db.execute(
                "INSERT INTO approvals (draft_id, rev, content_hash, telegram_user_id,"
                " telegram_update_id, github_run_id, approved_at)"
                " VALUES (%s, %s, %s, %s, %s, %s, clock_timestamp())",
                (draft_id, rev, content_hash, tap.user_id, tap.update_id, tap.github_run_id),
            )
            self._finish(draft_id, DraftStatus.APPROVED, Reason.OWNER_APPROVED)
        elif action == "reject":
            result = TapResult.REJECTED
            self._finish(draft_id, DraftStatus.REJECTED, Reason.OWNER_REJECTED)
        else:
            result = TapResult(action)
            prompt_id = self._scalar(
                "INSERT INTO pending_prompts (chat_id, draft_id, rev, action, expires_at)"
                " SELECT %s, id, %s, %s, least(expires_at, clock_timestamp() + %s)"
                " FROM drafts WHERE id = %s RETURNING id::text",
                (tap.chat_id, rev, action, PROMPT_TTL, draft_id),
            )
        self._note(f"tap_{result.value}", tap, draft_id, rev=rev, content_hash=content_hash)
        return Tapped(result, draft_id, rev, prompt_id)

    def _lock_switch(self) -> None:
        """One offer or tap at a time: two offers at once would not see the token of each
        other, and both buttons would stay live."""
        self._db.execute("SELECT 1 FROM runtime_state FOR NO KEY UPDATE")

    def _switch(self, tap: Tap, action: str) -> Tapped:
        self._lock_switch()
        if self._take_token(tap) is None:
            return self._outdated(tap, None, action)
        self._remember(tap)
        paused, result = _PAUSE[action]
        self._db.execute(
            "UPDATE runtime_state SET paused = %s, pause_reason = %s",
            (paused, "owner" if paused else None),
        )
        self._note(f"tap_{result.value}", tap, None)
        return Tapped(result)

    def _seen(self, cause: Tap | Answer) -> bool:
        """Whether an event of the same kind counted under this number. An answer needs no
        secret, so one that was forged may not make a tap look like a repetition."""
        seen = "SELECT 1 FROM telegram_updates WHERE update_id = %s AND kind = %s"
        return self._db.execute(seen, (cause.update_id, _kind(cause))).fetchone() is not None

    def _remember(self, cause: Tap | Answer) -> None:
        """Called only once the event counts: update ids count up, so a forged event or an
        old button could otherwise use up the id of the owner's next tap, which would
        then be taken for a repetition. A number that the other kind has used stays as
        it is; the spent token or the closed prompt stops a second delivery then."""
        self._db.execute(
            "INSERT INTO telegram_updates (update_id, kind) VALUES (%s, %s) ON CONFLICT DO NOTHING",
            (cause.update_id, _kind(cause)),
        )

    def _take_token(self, tap: Tap) -> tuple[int | None, str | None] | None:
        """Spend the token; None when it is spent already or too old."""
        return self._db.execute(
            "UPDATE approval_tokens SET used_at = clock_timestamp() WHERE token_hash = %s"
            " AND used_at IS NULL AND expires_at > clock_timestamp()"
            " RETURNING rev, content_hash",
            (tap.token_hash,),
        ).fetchone()

    def _finish(self, draft_id: str, status: DraftStatus, reason: Reason) -> None:
        # The caller stored the approval for the current revision and its hash.
        context = TransitionContext(
            unknown_recoveries=0, approval_valid=reason is Reason.OWNER_APPROVED
        )
        check_transition(DraftStatus.AWAITING_APPROVAL, status, reason, context)
        self._db.execute("UPDATE drafts SET status = %s WHERE id = %s", (status.value, draft_id))
        self._close_card(draft_id)

    def _close_card(self, draft_id: str) -> None:
        """No button of the card shown now works any more, and no prompt is open."""
        self._db.execute(
            "UPDATE pending_prompts SET consumed_at = clock_timestamp()"
            " WHERE draft_id = %s AND consumed_at IS NULL",
            (draft_id,),
        )
        self._db.execute(
            "UPDATE approval_tokens SET used_at = clock_timestamp()"
            " WHERE draft_id = %s AND used_at IS NULL",
            (draft_id,),
        )

    def _outdated(self, tap: Tap, draft_id: str | None, action: str) -> Tapped:
        # The same update may have been ahead in the queue and have spent the token.
        if self._seen(tap):
            return Tapped(TapResult.DUPLICATE)
        self._note("tap_outdated", tap, draft_id, action=action)
        return Tapped(TapResult.OUTDATED, draft_id)

    def _note(
        self, event: str, cause: Tap | Answer, draft_id: str | None, **details: object
    ) -> None:
        ids = {"update_id": cause.update_id, "github_run_id": cause.github_run_id}
        self._insert_audit(event, draft_id, None, None, ids | details)
