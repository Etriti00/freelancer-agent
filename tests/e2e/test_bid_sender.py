"""Placing one bid: a real HTTP request to a local stub server, never a second one."""

from __future__ import annotations

import gzip
import json
import subprocess
import sys
import threading
import time
import tracemalloc
from typing import Any

import pytest
from pydantic import SecretStr

from freelancer_agent.config import ConfigError
from freelancer_agent.domain.owner_edits import BidRevision
from freelancer_agent.freelancer.bids import (
    BIDS_PATH,
    EXIT_CALL_TOO_LONG,
    BidSender,
    NotSent,
    Placed,
    Refused,
    SendResult,
    Unknown,
)
from freelancer_agent.freelancer.client import AUTH_HEADER
from tests.fixtures.freelancer_stub import Reply, StubFreelancer

TOKEN = "test-token-not-real-1234"  # noqa: S105 (fake token for the stub server)
OWNER = 76352507
TEXT = "Hallo, ich baue das für „Sie“ 🙂\nZeile zwei."
BID = BidRevision(7, "d", 1, 45050, "USD", 3, TEXT, 3000, 90000)


def placed(**changes: Any) -> dict[str, Any]:
    bid = {"id": 991, "project_id": 7, "bidder_id": OWNER, "amount": 450.5}
    return {"status": "success", "result": bid | changes}


def send(stub: StubFreelancer, **options: Any) -> SendResult:
    return BidSender(stub.base_url, SecretStr(TOKEN), **options).send(BID, OWNER, lambda: True)


def test_the_approved_content_is_sent_to_the_letter(freelancer_stub: StubFreelancer) -> None:
    freelancer_stub.reply(BIDS_PATH, Reply(body=placed()))
    assert send(freelancer_stub) == Placed(991)
    (request,) = freelancer_stub.requests
    assert (request.method, request.path, request.query) == ("POST", BIDS_PATH, [])
    assert request.headers[AUTH_HEADER] == TOKEN
    # Nothing packed is asked for, and the name is the one the read calls use.
    assert request.headers["Accept-Encoding"] == "identity"
    assert request.headers["User-Agent"].startswith("python-requests/")
    assert json.loads(request.body) == {
        "project_id": 7,
        "bidder_id": OWNER,
        "amount": 450.5,
        "period": 3,
        "description": TEXT,
        "milestone_percentage": 100,
    }


def test_nothing_is_sent_without_the_fence(freelancer_stub: StubFreelancer) -> None:
    sender = BidSender(freelancer_stub.base_url, SecretStr(TOKEN))
    assert sender.send(BID, OWNER, lambda: False) == NotSent()

    def broken() -> bool:
        raise RuntimeError("the database is gone")

    with pytest.raises(RuntimeError):
        sender.send(BID, OWNER, broken)
    assert freelancer_stub.requests == []


@pytest.mark.parametrize(
    ("body", "code"),
    [
        ({"status": "error", "error_code": "Codes.OUT_OF_BIDS"}, "Codes.OUT_OF_BIDS"),
        ({"status": "error", "error_code": "free text of a stranger"}, None),
        ({"status": "error", "error_code": 7}, None),
        ({"status": "error", "error_code": "C" * 100}, "C" * 100),
        ({"status": "error", "error_code": "C" * 101}, None),
        ("<html>", None),
        ([], None),
    ],
)
@pytest.mark.parametrize("status", [400, 401, 403, 404, 409, 422])
def test_a_clear_refusal_is_final(
    freelancer_stub: StubFreelancer, status: int, body: object, code: str | None
) -> None:
    freelancer_stub.reply(BIDS_PATH, Reply(status=status, body=body))
    assert send(freelancer_stub) == Refused(status, code)
    assert len(freelancer_stub.requests) == 1


@pytest.mark.parametrize("status", [302, 307, 408, 425, 429, 500, 502, 503, 504])
def test_an_unclear_answer_proves_nothing_and_is_never_repeated(
    freelancer_stub: StubFreelancer, status: int
) -> None:
    headers = {"Location": freelancer_stub.base_url + BIDS_PATH, "Retry-After": "0"}
    freelancer_stub.reply(BIDS_PATH, Reply(status=status, body=placed(), headers=headers))
    assert send(freelancer_stub) == Unknown(status)
    assert len(freelancer_stub.requests) == 1


@pytest.mark.parametrize(
    "reply",
    [
        Reply(body={"status": "error", "result": placed()["result"]}),
        Reply(body={"status": "success"}),
        Reply(body=placed(id="x")),
        Reply(body=placed(project_id=8)),
        Reply(body=placed(bidder_id=8)),
        Reply(body="<html>"),
        Reply(
            body=gzip.compress(json.dumps(placed()).encode()), headers={"Content-Encoding": "gzip"}
        ),
        Reply(body="[" * 100_000),
        Reply(body=json.dumps(placed()) + " " * 1_000_000),
        Reply(body=json.dumps(placed())[:-9], declared_length=5_000),
    ],
    ids=[
        "error",
        "empty",
        "no id",
        "project",
        "bidder",
        "html",
        "packed",
        "nested",
        "huge",
        "cut off",
    ],
)
def test_a_success_that_cannot_be_read_proves_nothing(
    freelancer_stub: StubFreelancer, reply: Reply
) -> None:
    freelancer_stub.reply(BIDS_PATH, reply)
    assert send(freelancer_stub) == Unknown(200)
    assert len(freelancer_stub.requests) == 1


def test_a_redirect_that_unpacks_to_a_flood_is_never_read(
    freelancer_stub: StubFreelancer,
) -> None:
    flood = gzip.compress(bytes(30_000_000))
    headers = {"Location": freelancer_stub.base_url + BIDS_PATH, "Content-Encoding": "gzip"}
    freelancer_stub.reply(BIDS_PATH, Reply(status=307, body=flood, headers=headers))
    tracemalloc.start()
    try:
        assert send(freelancer_stub) == Unknown(307)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 5_000_000
    assert len(freelancer_stub.requests) == 1


def test_created_is_a_success_too(freelancer_stub: StubFreelancer) -> None:
    freelancer_stub.reply(BIDS_PATH, Reply(status=201, body=placed()))
    assert send(freelancer_stub) == Placed(991)


def test_a_refusal_stands_when_its_reason_never_arrives(freelancer_stub: StubFreelancer) -> None:
    freelancer_stub.reply(BIDS_PATH, Reply(status=400, body="{", declared_length=99, stall_s=1.5))
    late = threading.Event()
    assert send(freelancer_stub, deadline_s=0.3, too_long=late.set) == Refused(400, None)


def test_an_answer_in_small_pieces_is_read_whole(freelancer_stub: StubFreelancer) -> None:
    freelancer_stub.reply(BIDS_PATH, Reply(body=placed(), trickle_s=0.002))
    assert send(freelancer_stub) == Placed(991)


def test_no_answer_proves_nothing(freelancer_stub: StubFreelancer) -> None:
    freelancer_stub.reply(BIDS_PATH, Reply(body=placed(), delay_s=1.5))
    # The timeout of the library alone: the watchdog only takes note here.
    late = threading.Event()
    assert send(freelancer_stub, deadline_s=0.3, too_long=late.set) == Unknown(None)
    assert len(freelancer_stub.requests) == 1
    # Nobody listens on port 9.
    nowhere = BidSender("http://127.0.0.1:9/api/", SecretStr(TOKEN))
    assert nowhere.send(BID, OWNER, lambda: True) == Unknown(None)


def test_the_watchdog_counts_from_before_the_fence(freelancer_stub: StubFreelancer) -> None:
    freelancer_stub.reply(BIDS_PATH, Reply(body=placed()))
    fired = threading.Event()
    sender = BidSender(
        freelancer_stub.base_url, SecretStr(TOKEN), deadline_s=0.2, too_long=fired.set
    )
    assert sender.send(BID, OWNER, lambda: fired.wait(5)) == Placed(991)
    fired.clear()
    assert sender.send(BID, OWNER, lambda: True) == Placed(991)
    assert not fired.wait(0.5), "a call that returned must not end the process"


def test_a_call_that_trickles_on_ends_the_process(freelancer_stub: StubFreelancer) -> None:
    # Every byte resets the timeout of the library, so only the watchdog can end this.
    freelancer_stub.reply(BIDS_PATH, Reply(body=placed(), trickle_s=0.2))
    code = (
        "import sys\n"
        "from pydantic import SecretStr\n"
        "from freelancer_agent.domain.owner_edits import BidRevision\n"
        "from freelancer_agent.freelancer.bids import BidSender\n"
        "bid = BidRevision(7, 'd', 1, 45050, 'USD', 3, 'x', 3000, 90000)\n"
        "sender = BidSender(sys.argv[1], SecretStr('t'), deadline_s=1)\n"
        "sender.send(bid, 1, lambda: True)\n"
        "print('returned')\n"
    )
    started = time.monotonic()
    done = subprocess.run(  # noqa: S603 (our own interpreter and code)
        [sys.executable, "-c", code, freelancer_stub.base_url],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert (done.returncode, done.stdout) == (EXIT_CALL_TOO_LONG, ""), done.stderr
    assert time.monotonic() - started < 15
    assert len(freelancer_stub.requests) == 1


def test_a_wrong_setup_is_refused(freelancer_stub: StubFreelancer) -> None:
    for url in ("http://example.com/api/", "https://user:pw@example.com/api/"):
        with pytest.raises(ValueError, match="base_url"):
            BidSender(url, SecretStr(TOKEN))
    for deadline in (0, 31):
        with pytest.raises(ValueError, match="deadline"):
            BidSender(freelancer_stub.base_url, SecretStr(TOKEN), deadline_s=deadline)
    for bad in ("", "to\nken-value", "tökén-value"):
        with pytest.raises(ConfigError, match="malformed") as caught:
            BidSender(freelancer_stub.base_url, SecretStr(bad))
        assert not bad or bad not in str(caught.value)
    assert TOKEN not in repr(BidSender(freelancer_stub.base_url, SecretStr(TOKEN)))


def test_a_proxy_of_the_environment_never_sees_the_token(
    freelancer_stub: StubFreelancer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("NO_PROXY", "")
    freelancer_stub.reply(BIDS_PATH, Reply(body=placed()))
    assert send(freelancer_stub) == Placed(991)
