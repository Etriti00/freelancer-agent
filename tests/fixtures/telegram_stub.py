"""A real local HTTP server standing in for the Telegram Bot API in E2E tests.

It serves ``/bot<token>/<method>`` like the real API. By default every call
succeeds with an increasing message id in the chat the request named; replies
can be queued per method to script errors.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, cast

import pytest

BOT_TOKEN = "123456:ABCdefGHIjklMNOpqrSTUvwxYZ012345678"  # noqa: S105  # a fake for the stub
OWNER_CHAT_ID = 424242


@dataclass(frozen=True)
class TelegramReply:
    status: int = 200
    body: object = None
    raw: bytes | None = None
    headers: dict[str, str] = field(default_factory=dict[str, str])
    delay_s: float = 0.0


@dataclass(frozen=True)
class Call:
    path: str
    method: str
    body: dict[str, Any]


def api_error(code: int, description: str, retry_after: int | None = None) -> TelegramReply:
    body: dict[str, Any] = {"ok": False, "error_code": code, "description": description}
    if retry_after is not None:
        body["parameters"] = {"retry_after": retry_after}
    return TelegramReply(status=code, body=body)


class StubTelegram:
    def __init__(self) -> None:
        self.calls: list[Call] = []
        self._queued: dict[str, list[TelegramReply]] = {}
        self._next_id = 100
        self._lock = threading.Lock()
        self.base_url = ""
        # What a test looks at during each call, before the answer leaves.
        self.look: Callable[[], object] | None = None
        self.seen: list[object] = []

    def queue(self, method: str, *replies: TelegramReply) -> None:
        """Replies for ``method``, used in order; afterwards calls succeed again."""
        self._queued[method] = list(replies)

    def next_reply(self, path: str, body: dict[str, Any]) -> TelegramReply:
        method = path.rsplit("/", 1)[-1]
        with self._lock:
            self.calls.append(Call(path, method, body))
            if self.look is not None:
                self.seen.append(self.look())
            queued = self._queued.get(method)
            if queued:
                return queued.pop(0)
            self._next_id += 1
            message_id = body.get("message_id", self._next_id)
            result = {
                "message_id": message_id,
                "date": 1,
                "chat": {"id": body.get("chat_id"), "type": "private"},
                "text": body.get("text"),
            }
            return TelegramReply(body={"ok": True, "result": result})


class _Handler(BaseHTTPRequestHandler):
    stub: StubTelegram

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        body = cast(dict[str, Any], json.loads(self.rfile.read(length) or b"{}"))
        reply = self.stub.next_reply(self.path, body)
        if reply.delay_s:
            time.sleep(reply.delay_s)
        payload = reply.raw if reply.raw is not None else json.dumps(reply.body).encode()
        self.send_response(reply.status)
        self.send_header("Content-Type", "application/json")
        for name, value in reply.headers.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        try:
            self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            return

    def log_message(self, format: str, *args: Any) -> None:
        return


@pytest.fixture
def telegram_stub() -> Iterator[StubTelegram]:
    stub = StubTelegram()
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
