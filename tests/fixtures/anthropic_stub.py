"""A real local HTTP server standing in for the Anthropic Messages API in E2E tests.

The official SDK talks real HTTP to it, so request shape, headers, timeouts and
error mapping are exercised for real; only the third party is replaced. Replies
are queued per model, so a role and its fallback can be scripted separately.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, cast

import pytest


@dataclass(frozen=True)
class Reply:
    status: int = 200
    body: object = None
    headers: dict[str, str] = field(default_factory=dict[str, str])
    delay_s: float = 0.0
    # Bytes sent as is instead of ``body`` as JSON (a gateway's HTML page).
    raw: bytes | None = None


@dataclass(frozen=True)
class Received:
    path: str
    headers: dict[str, str]
    body: dict[str, Any]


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


def api_error(status: int, kind: str) -> Reply:
    return Reply(
        status=status,
        body={"type": "error", "error": {"type": kind, "message": "stub error"}},
    )


class StubAnthropic:
    def __init__(self) -> None:
        self._replies: dict[str, list[Reply]] = {}
        self.requests: list[Received] = []
        self._lock = threading.Lock()
        self.base_url = ""

    def reply(self, model: str, *replies: Reply) -> None:
        """Queue replies for ``model``; the last one repeats once the queue drains."""
        self._replies[model] = list(replies)

    def text(self, model: str, *texts: str) -> None:
        self.reply(model, *(Reply(body=message(text, model=model)) for text in texts))

    def requests_for(self, model: str) -> list[Received]:
        return [request for request in self.requests if request.body.get("model") == model]

    def next_reply(self, path: str, headers: dict[str, str], body: dict[str, Any]) -> Reply:
        with self._lock:
            self.requests.append(Received(path, headers, body))
            queue = self._replies.get(str(body.get("model")))
            if not queue:
                return api_error(404, "not_found_error")
            return queue.pop(0) if len(queue) > 1 else queue[0]


class _Handler(BaseHTTPRequestHandler):
    stub: StubAnthropic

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
            self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            return  # the client timed out and closed, which timeout tests expect

    def log_message(self, format: str, *args: Any) -> None:
        return  # keep test output quiet


@pytest.fixture
def anthropic_stub() -> Iterator[StubAnthropic]:
    stub = StubAnthropic()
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
