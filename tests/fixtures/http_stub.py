"""A real local HTTP server that records each request and answers as told."""

from __future__ import annotations

import socket
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest


@dataclass(frozen=True)
class Request:
    method: str
    path: str
    headers: dict[str, str]
    body: bytes


@dataclass
class StubHttp:
    """Every request gets ``status`` and ``headers``, after ``delay_s``."""

    base_url: str = ""
    status: int = 200
    headers: dict[str, str] = field(default_factory=dict[str, str])
    delay_s: float = 0.0
    requests: list[Request] = field(default_factory=list[Request])


class _Handler(BaseHTTPRequestHandler):
    stub: StubHttp

    def do_GET(self) -> None:
        self._answer()

    def do_POST(self) -> None:
        self._answer()

    def _answer(self) -> None:
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        # Header names are case insensitive; tests look them up in lowercase.
        headers = {name.lower(): value for name, value in self.headers.items()}
        self.stub.requests.append(Request(self.command, self.path, headers, body))
        time.sleep(self.stub.delay_s)
        try:
            self.send_response(self.stub.status)
            for name, value in self.stub.headers.items():
                self.send_header(name, value)
            self.send_header("Content-Length", "0")
            self.end_headers()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            return  # The client gave up waiting, as a timeout test wants.

    def log_message(self, format: str, *args: Any) -> None:
        return


@pytest.fixture
def http_stub() -> Iterator[StubHttp]:
    stub = StubHttp()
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
def closed_url() -> str:
    """The URL of a local port nothing listens on."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{probe.getsockname()[1]}"
