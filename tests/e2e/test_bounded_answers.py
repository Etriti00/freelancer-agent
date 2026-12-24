"""No answer of a model provider or of Telegram can fill the memory."""

from __future__ import annotations

import contextlib
import gzip
import threading
import time
import tracemalloc
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import httpx2
import pytest

from freelancer_agent.llm import transport
from freelancer_agent.llm.anthropic_adapter import AnthropicAdapter
from freelancer_agent.llm.gemini_adapter import GeminiAdapter
from freelancer_agent.llm.openai_adapter import OpenAIAdapter
from freelancer_agent.llm.transport import isolated_transport
from freelancer_agent.llm.types import LLMError
from tests.fixtures.llm_service import model_config
from tests.fixtures.llm_stub import Reply, StubLLM

MODEL = "some-model"
FLOOD = Reply(raw=gzip.compress(bytes(100_000_000)), headers={"Content-Encoding": "gzip"})


def ask(stub: StubLLM, provider: str, **config: Any) -> None:
    make = {"openai": OpenAIAdapter, "anthropic": AnthropicAdapter, "gemini": GeminiAdapter}
    url = stub.base_url + ("/v1" if provider == "openai" else "")
    adapter = make[provider](
        model_config(provider, MODEL, **config), api_key="test-key", base_url=url
    )
    adapter.complete(system="s", user="u", json_schema={"type": "object"})


def post(stub: StubLLM) -> httpx2.Response:
    with httpx2.Client(transport=isolated_transport()) as client:
        return client.post(f"{stub.base_url}/v1/responses", json={"model": MODEL})


@pytest.mark.parametrize(
    ("status", "code"), [(200, "bad_response"), (302, "http_302"), (500, "http_500")]
)
@pytest.mark.parametrize("provider", ["openai", "anthropic", "gemini"])
def test_a_packed_answer_is_never_unpacked(
    request: pytest.FixtureRequest, provider: str, status: int, code: str
) -> None:
    stub: StubLLM = request.getfixturevalue(f"{provider}_stub")
    with pytest.raises(LLMError):
        ask(stub, provider)  # The first call loads the package, which is no answer.
    stub.reply(MODEL, Reply(status, raw=FLOOD.raw, headers=FLOOD.headers))
    tracemalloc.start()
    try:
        with pytest.raises(LLMError) as failure:
            ask(stub, provider)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 2_000_000
    assert failure.value.code == code
    _, sent = stub.requests
    assert sent.headers["accept-encoding"] == "identity"


@pytest.mark.parametrize("provider", ["openai", "anthropic", "gemini"])
def test_an_error_keeps_its_status_whatever_packing_it_names(
    request: pytest.FixtureRequest, provider: str
) -> None:
    stub: StubLLM = request.getfixturevalue(f"{provider}_stub")
    stub.reply(MODEL, Reply(429, raw=b"x", headers={"Content-Encoding": ", ".join(["gzip"] * 6)}))
    with pytest.raises(LLMError) as failure:
        ask(stub, provider)
    assert failure.value.code == "http_429"


@pytest.mark.parametrize("provider", ["openai", "anthropic", "gemini"])
def test_an_answer_that_trickles_in_ends_at_the_timeout(
    request: pytest.FixtureRequest, provider: str
) -> None:
    stub: StubLLM = request.getfixturevalue(f"{provider}_stub")
    stub.reply(MODEL, Reply(raw=b" " * 1600, chunk_delay_s=0.05))  # about 5 s in total
    started = time.monotonic()
    with pytest.raises(LLMError) as failure:
        ask(stub, provider, timeout_s=0.5)
    assert time.monotonic() - started < 2.5
    assert (failure.value.code, failure.value.maybe_billed) == ("timeout", True)


@pytest.mark.parametrize("provider", ["openai", "anthropic", "gemini"])
def test_an_error_that_trickles_in_keeps_its_status(
    request: pytest.FixtureRequest, provider: str
) -> None:
    stub: StubLLM = request.getfixturevalue(f"{provider}_stub")
    stub.reply(MODEL, Reply(400, raw=b" " * 1600, chunk_delay_s=0.05))
    started = time.monotonic()
    with pytest.raises(LLMError) as failure:
        ask(stub, provider, timeout_s=0.5)
    assert time.monotonic() - started < 2.5
    assert (failure.value.code, failure.value.maybe_billed) == ("http_400", False)


@pytest.mark.parametrize("status", [200, 201, 206])
def test_an_endless_answer_is_cut_off(
    openai_stub: StubLLM, monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    monkeypatch.setattr(transport, "MAX_ANSWER_BYTES", 100)
    openai_stub.reply(MODEL, Reply(status, raw=b"x" * 100), Reply(status, raw=b"x" * 101))
    assert post(openai_stub).content == b"x" * 100
    with pytest.raises(httpx2.DecodingError, match="larger"):
        post(openai_stub)


def test_a_long_error_keeps_its_status(
    openai_stub: StubLLM, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(transport, "MAX_ANSWER_BYTES", 100)
    openai_stub.reply(MODEL, Reply(429, raw=b"x" * 101))
    assert post(openai_stub).status_code == 429


@pytest.mark.parametrize("named", ["", "Identity"])
def test_an_answer_that_names_no_packing_is_read(openai_stub: StubLLM, named: str) -> None:
    openai_stub.reply(MODEL, Reply(raw=b"{}", headers={"Content-Encoding": named}))
    assert post(openai_stub).content == b"{}"


class _Odd(BaseHTTPRequestHandler):
    """/<status>/broken breaks off, /<status>/late ends half a second after its only part."""

    protocol_version = "HTTP/1.1"

    def do_GET(self) -> None:
        _, status, how = self.path.split("/")
        self.send_response(int(status))
        # Announced, or the client may use the connection again while it is being closed.
        self.send_header("Connection", "close")
        if how == "broken":
            self.send_header("Content-Length", "100")
            self.end_headers()
            self.wfile.write(b"{}")
            return
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        self.wfile.write(b"2\r\n{}\r\n")
        time.sleep(0.5)
        with contextlib.suppress(OSError):  # The client may be gone by now.
            self.wfile.write(b"0\r\n\r\n")

    def log_message(self, format: str, *args: Any) -> None:
        return


@pytest.fixture
def odd() -> Iterator[httpx2.Client]:
    """Each read may take longer than the late end, but not the read before it as well."""
    with ThreadingHTTPServer(("127.0.0.1", 0), _Odd) as server:
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{server.server_port}"
        with httpx2.Client(transport=isolated_transport(), base_url=url) as client:
            yield client
        server.shutdown()


def test_an_answer_that_breaks_off_is_refused_but_an_error_keeps_its_status(
    odd: httpx2.Client,
) -> None:
    with pytest.raises(httpx2.RemoteProtocolError):
        odd.get("/200/broken")
    assert odd.get("/503/broken").status_code == 503


def test_an_answer_that_ends_late_is_refused_but_an_error_keeps_its_status(
    odd: httpx2.Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(transport, "time", _Hurried())
    with pytest.raises(httpx2.ReadTimeout, match="whole answer"):
        odd.get("/200/late", timeout=2)
    assert odd.get("/503/late", timeout=2).status_code == 503


class _Hurried:
    """A clock that goes ten times as fast, so that no single read takes too long."""

    @staticmethod
    def monotonic() -> float:
        return time.monotonic() * 10


class _KeptOpen(BaseHTTPRequestHandler):
    """Answers with 100 bytes, or 101 for /long, and names the caller's connection."""

    protocol_version = "HTTP/1.1"

    def do_GET(self) -> None:
        body = b"x" * (101 if self.path == "/long" else 100)
        self.send_response(200)
        self.send_header("Connection-Id", str(self.client_address[1]))
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:
        return


@pytest.fixture
def kept_open() -> Iterator[str]:
    with ThreadingHTTPServer(("127.0.0.1", 0), _KeptOpen) as server:
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        yield f"http://127.0.0.1:{server.server_port}"
        server.shutdown()


def test_a_connection_is_used_again_unless_its_answer_was_refused(
    kept_open: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(transport, "MAX_ANSWER_BYTES", 100)
    with httpx2.Client(transport=isolated_transport()) as client:
        first, second = (client.get(kept_open).headers["Connection-Id"] for _ in range(2))
        with pytest.raises(httpx2.DecodingError):
            client.get(f"{kept_open}/long")
        third = client.get(kept_open).headers["Connection-Id"]
    assert first == second != third
