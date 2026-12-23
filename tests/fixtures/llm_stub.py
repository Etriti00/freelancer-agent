"""A real local HTTP server standing in for a model provider's API in E2E tests.

The adapters talk real HTTP to it (through the official SDK for Anthropic and
OpenAI, directly for Gemini), so request shape, headers, timeouts and error
mapping are exercised for real; only the third party is replaced. Replies are
queued per model, so a role and its fallback can be scripted separately. The
model is read from the request body, or from a Gemini style path
(``/v1beta/models/{model}:generateContent``).
"""

from __future__ import annotations

import json
import re
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, cast

import pytest

_MODEL_PATH = re.compile(r"/models/([^/:]+):")


@dataclass(frozen=True)
class Reply:
    status: int = 200
    body: object = None
    headers: dict[str, str] = field(default_factory=dict[str, str])
    delay_s: float = 0.0
    # Bytes sent as is instead of ``body`` as JSON (a gateway's HTML page).
    raw: bytes | None = None
    # Sent in pieces this far apart, so a reply can trickle in slowly.
    chunk_delay_s: float = 0.0


@dataclass(frozen=True)
class Received:
    path: str
    headers: dict[str, str]
    body: dict[str, Any]


# --- Anthropic Messages API -------------------------------------------------


def message(
    text: str,
    *,
    model: str,
    stop_reason: str = "end_turn",
    usage: tuple[int, int] = (1000, 200),
    stop_details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """A Messages API response body with one text block; ``usage`` is (input, output)."""
    return {
        "id": "msg_stub",
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": [{"type": "text", "text": text}],
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "stop_details": stop_details,
        "usage": {"input_tokens": usage[0], "output_tokens": usage[1]},
    }


def api_error(status: int, kind: str, *, message: str = "stub error") -> Reply:
    return Reply(
        status=status,
        body={"type": "error", "error": {"type": kind, "message": message}},
    )


# --- OpenAI Responses API ---------------------------------------------------


def output_text(text: str) -> dict[str, Any]:
    return {"type": "output_text", "text": text, "annotations": []}


def refusal(reason: str = "I can't help with that.") -> dict[str, Any]:
    return {"type": "refusal", "refusal": reason}


def response(
    *parts: dict[str, Any],
    model: str,
    status: str = "completed",
    incomplete: str | None = None,
    usage: tuple[int, int] = (1000, 200),
) -> dict[str, Any]:
    """A Responses API body: a reasoning item, then one message holding ``parts``."""
    return {
        "id": "resp_stub",
        "object": "response",
        "created_at": 1,
        "model": model,
        "status": status,
        "incomplete_details": None if incomplete is None else {"reason": incomplete},
        "output": [
            {"type": "reasoning", "id": "rs_stub", "summary": []},
            {
                "type": "message",
                "id": "msg_stub",
                "role": "assistant",
                "status": "completed",
                "content": list(parts),
            },
        ],
        "parallel_tool_calls": False,
        "tool_choice": "auto",
        "tools": [],
        "usage": {
            "input_tokens": usage[0],
            "input_tokens_details": {"cached_tokens": 0},
            "output_tokens": usage[1],
            "output_tokens_details": {"reasoning_tokens": 0},
            "total_tokens": usage[0] + usage[1],
        },
    }


def openai_error(status: int, kind: str, *, code: str | None = None) -> Reply:
    return Reply(
        status=status,
        body={"error": {"message": "stub error", "type": kind, "param": None, "code": code}},
    )


# --- Gemini generateContent -------------------------------------------------


def generation(
    *parts: dict[str, Any],
    finish: str | None = "STOP",
    usage: tuple[int, int, int] = (1000, 150, 50),
    feedback: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """A generateContent body with one candidate; ``usage`` is (prompt, reply, thoughts)."""
    candidate: dict[str, Any] = {"content": {"role": "model", "parts": list(parts)}, "index": 0}
    if finish is not None:
        candidate["finishReason"] = finish
    body: dict[str, Any] = {
        "candidates": [candidate],
        "usageMetadata": {
            "promptTokenCount": usage[0],
            "candidatesTokenCount": usage[1],
            "thoughtsTokenCount": usage[2],
            "totalTokenCount": sum(usage),
        },
        "modelVersion": "stub",
        "responseId": "stub",
    }
    if feedback is not None:
        body["promptFeedback"] = feedback
    return body


def gemini_error(status: int, kind: str) -> Reply:
    return Reply(status=status, body={"error": {"code": status, "message": "stub", "status": kind}})


# --- The server -------------------------------------------------------------


class StubLLM:
    def __init__(self, not_found: Callable[[], Reply]) -> None:
        self._replies: dict[str, list[Reply]] = {}
        self._not_found = not_found
        self.requests: list[Received] = []
        self._lock = threading.Lock()
        self.base_url = ""

    def reply(self, model: str, *replies: Reply) -> None:
        """Queue replies for ``model``; the last one repeats once the queue drains."""
        self._replies[model] = list(replies)

    def text(self, model: str, *texts: str) -> None:
        """Queue Anthropic messages carrying ``texts``."""
        self.reply(model, *(Reply(body=message(text, model=model)) for text in texts))

    def requests_for(self, model: str) -> list[Received]:
        return [request for request in self.requests if _model(request) == model]

    def next_reply(self, path: str, headers: dict[str, str], body: dict[str, Any]) -> Reply:
        with self._lock:
            received = Received(path, headers, body)
            self.requests.append(received)
            queue = self._replies.get(_model(received))
            if not queue:
                return self._not_found()
            return queue.pop(0) if len(queue) > 1 else queue[0]


def _model(request: Received) -> str:
    match = _MODEL_PATH.search(request.path)
    return match.group(1) if match else str(request.body.get("model"))


class _Handler(BaseHTTPRequestHandler):
    stub: StubLLM

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        body = cast(dict[str, Any], json.loads(self.rfile.read(length) or b"{}"))
        # Header names are case insensitive; store them lower case for lookups.
        headers = {name.lower(): value for name, value in self.headers.items()}
        reply = self.stub.next_reply(self.path, headers, body)
        if reply.delay_s:
            time.sleep(reply.delay_s)
        payload = reply.raw if reply.raw is not None else json.dumps(reply.body).encode("utf-8")
        self.send_response(reply.status)
        if "Content-Type" not in reply.headers:
            self.send_header("Content-Type", "application/json")
        for name, value in reply.headers.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        try:
            if reply.chunk_delay_s:
                for start in range(0, len(payload), 16):
                    self.wfile.write(payload[start : start + 16])
                    self.wfile.flush()
                    time.sleep(reply.chunk_delay_s)
            else:
                self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            return  # the client timed out and closed, which timeout tests expect

    def log_message(self, format: str, *args: Any) -> None:
        return  # keep test output quiet


def _serve(not_found: Callable[[], Reply]) -> Iterator[StubLLM]:
    stub = StubLLM(not_found)
    handler = type("Handler", (_Handler,), {"stub": stub})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
    thread.start()
    stub.base_url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        yield stub
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.fixture
def anthropic_stub() -> Iterator[StubLLM]:
    yield from _serve(lambda: api_error(404, "not_found_error"))


@pytest.fixture
def openai_stub() -> Iterator[StubLLM]:
    yield from _serve(lambda: openai_error(404, "invalid_request_error"))


@pytest.fixture
def gemini_stub() -> Iterator[StubLLM]:
    yield from _serve(lambda: gemini_error(404, "NOT_FOUND"))
