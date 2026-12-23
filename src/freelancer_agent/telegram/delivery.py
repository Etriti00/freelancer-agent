"""Call Telegram with bounded retries that can never deliver a message twice."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Final

from freelancer_agent.telegram.client import TelegramError

MAX_ATTEMPTS: Final = 3
BACKOFF_S: Final = 1.0
# A flood control wait longer than this is left to the next run.
MAX_WAIT_S: Final = 10.0
# Telegram itself refused (nothing applied), or asked us to slow down.
_REFUSED_RETRYABLE: Final = frozenset({"connect", "api_429"})
# The call may have been applied and the failure may pass: a timeout, a dropped
# connection, an unreadable reply; also an http_5xx error page from a gateway in
# front of Telegram (matched by prefix).
_UNCERTAIN: Final = frozenset({"timeout", "connection", "bad_response"})
UNREACHABLE: Final = _REFUSED_RETRYABLE | _UNCERTAIN


@dataclass(frozen=True, slots=True)
class Failure:
    """A call that never succeeded: its last error, and whether any attempt may have applied."""

    error: TelegramError
    uncertain: bool


def attempt[T](
    call: Callable[[], T], *, repeatable: bool, sleep: Callable[[float], None]
) -> T | Failure:
    """``call`` with bounded retries.

    A failure Telegram itself reported (or a refused connection) is retried.
    A failure that may have been applied is retried only for a ``repeatable``
    call (an edit); a send stops there, so it can never duplicate a message.
    """
    uncertain = False
    error = TelegramError("not_attempted")
    for number in range(1, MAX_ATTEMPTS + 1):
        try:
            return call()
        except TelegramError as failure:
            error = failure
        transient = error.code in _UNCERTAIN or error.code.startswith("http_5")
        uncertain = uncertain or error.delivered_maybe or transient
        refused = error.code in _REFUSED_RETRYABLE or error.code.startswith("api_5")
        if not (refused or (repeatable and transient)) or number == MAX_ATTEMPTS:
            break
        wait = error.retry_after_s
        if wait is None:
            wait = BACKOFF_S * 2 ** (number - 1)
        if wait > MAX_WAIT_S:
            break
        sleep(wait)
    return Failure(error, uncertain)
