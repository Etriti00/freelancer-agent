"""Place one bid (spec section 5, submit protocol, steps 3 and 4). The only write call.

``BidSender.send`` makes at most one request and never repeats it, whatever comes back:
a second try could place a second bid. An answer that does not prove what happened is
``Unknown``, and the hourly run settles it by looking for the bid. A watchdog ends the
process when the call takes too long, so no request outlives its claim.
"""

from __future__ import annotations

import json
import os
import re
import threading
from collections.abc import Callable, Mapping
from contextlib import closing
from dataclasses import dataclass
from typing import Final, cast

import requests
import urllib3.exceptions
from pydantic import SecretStr, ValidationError
from requests.adapters import HTTPAdapter
from requests.utils import default_user_agent

from freelancer_agent.domain.money import from_minor
from freelancer_agent.domain.owner_edits import BidRevision
from freelancer_agent.freelancer.client import AUTH_HEADER, require_https
from freelancer_agent.freelancer.schemas import PlacedBid
from freelancer_agent.llm.transport import checked_key

BIDS_PATH: Final = "projects/0.1/bids/"
SEND_DEADLINE_S: Final = 30.0
# The exit code of a process its watchdog ended.
EXIT_CALL_TOO_LONG: Final = 4
# The whole price is asked for as one milestone.
MILESTONE_PERCENTAGE: Final = 100
_MAX_ANSWER: Final = 1_000_000
# These may also be said about a request that is still carried out.
_UNPROVEN: Final = frozenset({408, 425, 429})
_ERROR_CODE: Final = re.compile(r"[A-Za-z0-9_.]{1,100}")


@dataclass(frozen=True, slots=True)
class Placed:
    bid_id: int


@dataclass(frozen=True, slots=True)
class Refused:
    """Freelancer said no: there is no bid."""

    status: int
    # Freelancer's own short code, if it sent one.
    code: str | None


@dataclass(frozen=True, slots=True)
class Unknown:
    """The bid may or may not exist."""

    # The HTTP status, if an answer came at all.
    status: int | None


@dataclass(frozen=True, slots=True)
class NotSent:
    """The claim was lost or is too old, so nothing left this process."""


SendResult = Placed | Refused | Unknown | NotSent


def _end_process() -> None:
    os._exit(EXIT_CALL_TOO_LONG)


class BidSender:
    def __init__(
        self,
        base_url: str,
        token: SecretStr,
        *,
        deadline_s: float = SEND_DEADLINE_S,
        too_long: Callable[[], None] = _end_process,
    ) -> None:
        require_https(base_url)
        if not 0 < deadline_s <= SEND_DEADLINE_S:
            raise ValueError(f"the deadline must be positive and at most {SEND_DEADLINE_S} s")
        self._url = base_url + BIDS_PATH
        # The library quotes a header it cannot send, so a broken token must not get there.
        self._token = SecretStr(checked_key("freelancer_token", token.get_secret_value()))
        self._deadline_s = deadline_s
        self._too_long = too_long

    def __repr__(self) -> str:
        return f"BidSender(url={self._url!r})"

    def send(self, bid: BidRevision, bidder_id: int, may_send: Callable[[], bool]) -> SendResult:
        """Send ``bid`` once if ``may_send`` allows it.

        ``may_send`` is the fence on the claim. The watchdog starts before it, so a slow
        answer to the fence cannot push the request past the time the fence allows.
        """
        watchdog = threading.Timer(self._deadline_s, self._too_long)
        watchdog.daemon = True
        watchdog.start()
        try:
            return self._post(bid, bidder_id) if may_send() else NotSent()
        finally:
            watchdog.cancel()

    def _post(self, bid: BidRevision, bidder_id: int) -> SendResult:
        request = requests.Request(
            "POST",
            self._url,
            json={
                "project_id": bid.project_id,
                "bidder_id": bidder_id,
                # Exact: whole cents up to ten million survive a float.
                "amount": float(from_minor(bid.amount_minor)),
                "period": bid.period_days,
                "description": bid.text,
                "milestone_percentage": MILESTONE_PERCENTAGE,
            },
            headers={
                AUTH_HEADER: self._token.get_secret_value(),
                "User-Agent": default_user_agent(),
            },
        ).prepare()
        try:
            # The adapter without a session: a session reads and unpacks the whole body of
            # a redirect, even one it does not follow, and takes proxies, CA bundles and
            # .netrc credentials from the environment. A new adapter for each call, so no
            # kept alive connection can make the library try again.
            with (
                closing(HTTPAdapter(max_retries=0)) as adapter,
                closing(adapter.send(request, stream=True, timeout=self._deadline_s)) as response,
            ):
                return _judge(response, bid.project_id, bidder_id)
        except requests.RequestException:
            return Unknown(None)


def _judge(response: requests.Response, project_id: int, bidder_id: int) -> SendResult:
    status = response.status_code
    if 400 <= status < 500 and status not in _UNPROVEN:
        code = _answer(response).get("error_code")
        if not isinstance(code, str) or not _ERROR_CODE.fullmatch(code):
            code = None
        return Refused(status, code)
    if status not in (200, 201):
        return Unknown(status)
    answer = _answer(response)
    try:
        placed = PlacedBid.model_validate(answer.get("result"))
    except ValidationError:
        return Unknown(status)
    ours = (placed.project_id, placed.bidder_id) == (project_id, bidder_id)
    return Placed(placed.id) if ours and answer.get("status") == "success" else Unknown(status)


def _answer(response: requests.Response) -> Mapping[str, object]:
    """The JSON object of the answer; empty if it is anything else."""
    try:
        raw = response.raw.read(_MAX_ANSWER + 1, decode_content=False)
        answer: object = json.loads(raw) if len(raw) <= _MAX_ANSWER else None
    except (urllib3.exceptions.HTTPError, OSError, ValueError, RecursionError):
        return {}
    return cast("Mapping[str, object]", answer) if isinstance(answer, dict) else {}
