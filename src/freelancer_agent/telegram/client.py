"""Telegram Bot API client for the owner's approval cards (Bot API 10.5).

One attempt per call: the cards service decides about retries, because a send
that timed out may still have been delivered. Messages go only to the owner's
chat: the chat id is fixed at construction and every reply must name it. The
bot token is part of the request URL, as the Bot API requires, so this module
never puts a URL, a response body or a transport exception into an error or a
log: errors carry short codes only, and the HTTP library's loggers are quieted.
"""

from __future__ import annotations

import logging
import re
from typing import Any

import httpx2
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, ValidationError

from freelancer_agent.config import ConfigError
from freelancer_agent.llm.transport import isolated_transport
from freelancer_agent.telegram.prompts import Prompt
from freelancer_agent.telegram.render import Card

API_BASE_URL = "https://api.telegram.org"
TIMEOUT_S = 15.0
# A reply to sendMessage or editMessageText is a few kilobytes at most.
MAX_RESPONSE_BYTES = 1024 * 1024
_TOKEN = re.compile(r"^[0-9]{1,20}:[A-Za-z0-9_-]{20,100}$")
_QUIET_LOGGERS = ("httpx2", "httpcore2")
# The error code for editing a message to the content it already has.
NOT_MODIFIED = "api_400_not_modified"
_NOT_MODIFIED = "message is not modified"


class TelegramError(Exception):
    """A failed call, as a short code (``connect``, ``timeout``, ``http_429``, ...).

    ``delivered_maybe`` is true when the request may have reached Telegram (a
    timeout or a dropped connection after sending), so a resend could duplicate
    the card. ``retry_after_s`` is Telegram's flood control wait, if it sent one.
    """

    def __init__(
        self, code: str, *, delivered_maybe: bool = False, retry_after_s: float | None = None
    ) -> None:
        super().__init__(code)
        self.code = code
        self.delivered_maybe = delivered_maybe
        self.retry_after_s = retry_after_s


class _Wire(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True)


class _Chat(_Wire):
    id: StrictInt


class _Message(_Wire):
    message_id: StrictInt = Field(gt=0)
    chat: _Chat


class _Parameters(_Wire):
    retry_after: StrictInt | None = Field(default=None, ge=0, le=86_400)


class _Envelope(_Wire):
    ok: StrictBool
    result: Any = None
    error_code: StrictInt | None = None
    # Read only to recognise NOT_MODIFIED; never copied into an error.
    description: str | None = None
    parameters: _Parameters | None = None


class TelegramClient:
    def __init__(
        self,
        bot_token: str,
        owner_chat_id: int,
        *,
        base_url: str = API_BASE_URL,
        timeout_s: float = TIMEOUT_S,
    ) -> None:
        token = bot_token.strip()
        if not _TOKEN.fullmatch(token):
            # The value is never echoed: it is a credential.
            raise ConfigError("secret 'telegram_bot_token' is malformed")
        if owner_chat_id <= 0:
            raise ConfigError("the owner's chat id must be a positive user id")
        for name in _QUIET_LOGGERS:
            # Request logs include the URL, and the URL includes the token.
            logging.getLogger(name).setLevel(logging.WARNING)
        self._chat_id = owner_chat_id
        self._client = httpx2.Client(
            base_url=f"{base_url}/bot{token}/",
            timeout=timeout_s,
            follow_redirects=False,
            transport=isolated_transport(),
            trust_env=False,
        )

    @property
    def owner_chat_id(self) -> int:
        """The only chat this client sends to (and accepts replies from)."""
        return self._chat_id

    def send_card(self, card: Card) -> int:
        """Send ``card`` to the owner; returns the new message id."""
        message = self._call("sendMessage", {"chat_id": self._chat_id, **_content(card)})
        return message.message_id

    def ask(self, prompt: Prompt) -> int:
        """Ask the owner something they answer by replying; returns the message id."""
        markup = {"force_reply": True, "input_field_placeholder": prompt.example}
        message = self._call(
            "sendMessage",
            {
                "chat_id": self._chat_id,
                "text": prompt.text,
                "link_preview_options": {"is_disabled": True},
                "reply_markup": markup,
            },
        )
        return message.message_id

    def edit_card(self, message_id: int, card: Card) -> None:
        """Replace a card's text and buttons; a card without buttons loses its keyboard.

        Telegram refuses an edit to the content the message already shows (as
        after a repeated edit whose first attempt timed out but was applied);
        that is the requested state, so it counts as done.
        """
        try:
            self._call(
                "editMessageText",
                {"chat_id": self._chat_id, "message_id": message_id, **_content(card)},
            )
        except TelegramError as error:
            if error.code != NOT_MODIFIED:
                raise

    def _call(self, method: str, body: dict[str, Any]) -> _Message:
        outcome = self._post(method, body)
        if isinstance(outcome, TelegramError):
            # Raised here, outside any except clause, so nothing is chained.
            raise outcome
        return outcome

    def _post(self, method: str, body: dict[str, Any]) -> _Message | TelegramError:
        try:
            with self._client.stream("POST", method, json=body) as response:
                raw = _read_capped(response)
                status = response.status_code
        except (httpx2.ConnectError, httpx2.ConnectTimeout):
            return TelegramError("connect")
        except httpx2.TimeoutException:
            return TelegramError("timeout", delivered_maybe=True)
        except httpx2.HTTPError:
            return TelegramError("connection", delivered_maybe=True)
        if raw is None:
            return TelegramError("bad_response", delivered_maybe=True)
        return self._result(status, raw)

    def _result(self, status: int, raw: bytes) -> _Message | TelegramError:
        try:
            envelope = _Envelope.model_validate_json(raw)
        except ValidationError:
            # Not the Bot API's envelope (a proxy page, a broken body): only a
            # success status means the request may have been applied; a redirect
            # is not followed, so it delivered nothing.
            return TelegramError(f"http_{status}", delivered_maybe=200 <= status < 300)
        if not envelope.ok:
            retry = envelope.parameters.retry_after if envelope.parameters else None
            code = envelope.error_code if envelope.error_code is not None else status
            if code == 400 and _NOT_MODIFIED in (envelope.description or "").casefold():
                # An edit to the content the message already has: it is applied.
                return TelegramError(NOT_MODIFIED)
            return TelegramError(
                f"api_{code}" if 0 < code < 1000 else "api_other",
                retry_after_s=None if retry is None else float(retry),
            )
        try:
            message = _Message.model_validate(envelope.result)
        except ValidationError:
            return TelegramError("bad_response", delivered_maybe=True)
        if message.chat.id != self._chat_id:
            return TelegramError("wrong_chat", delivered_maybe=True)
        return message


def _content(card: Card) -> dict[str, Any]:
    keyboard = [
        [{"text": label, "callback_data": data} for label, data in row] for row in card.buttons
    ]
    return {
        "text": card.text,
        # No parse_mode: plain text, so client text can never become markup.
        "link_preview_options": {"is_disabled": True},
        # An explicit empty keyboard removes old buttons when a card is edited.
        "reply_markup": {"inline_keyboard": keyboard},
    }


def _read_capped(response: httpx2.Response) -> bytes | None:
    chunks: list[bytes] = []
    size = 0
    try:
        for chunk in response.iter_bytes():
            size += len(chunk)
            if size > MAX_RESPONSE_BYTES:
                return None
            chunks.append(chunk)
    except httpx2.DecodingError:
        return None
    return b"".join(chunks)
