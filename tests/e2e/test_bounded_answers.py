"""No answer of a model provider or of Telegram can fill the memory."""

from __future__ import annotations

import gzip
import time
import tracemalloc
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
    stub.reply(MODEL, Reply(status, raw=FLOOD.raw, headers=FLOOD.headers))
    tracemalloc.start()
    try:
        with pytest.raises(LLMError) as failure:
            ask(stub, provider)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 20_000_000
    assert failure.value.code == code
    (sent,) = stub.requests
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


def test_an_endless_answer_is_cut_off(
    openai_stub: StubLLM, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(transport, "MAX_ANSWER_BYTES", 100)
    openai_stub.reply(MODEL, Reply(raw=b"x" * 100), Reply(raw=b"x" * 101))
    assert post(openai_stub).content == b"x" * 100
    with pytest.raises(httpx2.DecodingError, match="larger"):
        post(openai_stub)


def test_a_long_error_keeps_its_status(
    openai_stub: StubLLM, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(transport, "MAX_ANSWER_BYTES", 100)
    openai_stub.reply(MODEL, Reply(429, raw=b"x" * 101))
    assert post(openai_stub).status_code == 429


def test_an_answer_that_names_no_packing_is_read(openai_stub: StubLLM) -> None:
    openai_stub.reply(MODEL, Reply(raw=b"{}", headers={"Content-Encoding": "Identity"}))
    assert post(openai_stub).content == b"{}"
