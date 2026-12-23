"""Apply one tap of the owner on a card, as the approver role (fa_approver).

A tap is the only way a draft is approved (ADR 0004). Everything it changes happens in
one transaction together with the row that marks the Telegram update as seen, so a
repeated delivery finds either nothing or all of it. A tap that decides nothing (a
forged or old button) leaves no such row, only a note in the audit log for each
delivery. What Telegram has to be told afterwards is the caller's business; no message
is sent from here.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum
from typing import Final

from freelancer_agent.domain.transitions import (
    DraftStatus,
    Reason,
    TransitionContext,
    check_transition,
)
from freelancer_agent.store.repository import Repository

# How long the owner may take to answer an edit prompt; never longer than the draft.
PROMPT_TTL: Final = timedelta(hours=1)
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
        for number in (self.update_id, self.user_id, self.chat_id, self.github_run_id):
            if not 0 < number <= _MAX_BIGINT:
                raise ValueError("the ids of a tap are positive bigints")
        if not _TOKEN_HASH.fullmatch(self.token_hash):
            raise ValueError("a tap carries the SHA 256 of its token in lowercase hex")


@dataclass(frozen=True, slots=True)
class Tapped:
    result: TapResult
    draft_id: str | None = None
    rev: int | None = None
    # The prompt to send now, for the two edits.
    prompt_id: str | None = None


_PAUSE: Final = {"pause": (True, TapResult.PAUSED), "resume": (False, TapResult.RESUMED)}


class DecisionRepository(Repository):
    """The repository with what only the decide job may do."""

    def apply_tap(self, tap: Tap) -> Tapped:
        return self._run("apply a tap", lambda: self._apply(tap))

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

    def _switch(self, tap: Tap, action: str) -> Tapped:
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

    def _seen(self, tap: Tap) -> bool:
        seen = "SELECT 1 FROM telegram_updates WHERE update_id = %s"
        return self._db.execute(seen, (tap.update_id,)).fetchone() is not None

    def _remember(self, tap: Tap) -> None:
        """Called only once the tap counts: update ids count up, so a forged event or an
        old button could otherwise use up the id of the owner's next tap, which would
        then be taken for a repetition."""
        self._db.execute(
            "INSERT INTO telegram_updates (update_id, kind) VALUES (%s, 'callback')",
            (tap.update_id,),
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
        """The draft is decided, so no other button of its card may work."""
        # The caller stored the approval for the current revision and its hash.
        context = TransitionContext(
            unknown_recoveries=0, approval_valid=reason is Reason.OWNER_APPROVED
        )
        check_transition(DraftStatus.AWAITING_APPROVAL, status, reason, context)
        self._db.execute("UPDATE drafts SET status = %s WHERE id = %s", (status.value, draft_id))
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

    def _note(self, event: str, tap: Tap, draft_id: str | None, **details: object) -> None:
        ids = {"update_id": tap.update_id, "github_run_id": tap.github_run_id}
        self._insert_audit(event, draft_id, None, None, ids | details)
