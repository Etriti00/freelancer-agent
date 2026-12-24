"""A real local HTTP server standing in for the Freelancer API in E2E tests.

The client under test talks real HTTP to it, so retries, headers, timeouts and
redirect handling are exercised for real; only the third party is replaced.
Response bodies mirror shapes verified against the live API on 2026-11-09.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import pytest

API_PREFIX = "/api/"


@dataclass(frozen=True)
class Reply:
    status: int = 200
    body: object = None
    headers: dict[str, str] = field(default_factory=dict[str, str])
    delay_s: float = 0.0
    # Seconds between body bytes: a slow trickle that defeats per read timeouts.
    trickle_s: float = 0.0
    # Content-Length to announce instead of the real one (truncated bodies).
    declared_length: int | None = None
    # Seconds to hold the connection open after the body before closing it.
    stall_s: float = 0.0


@dataclass(frozen=True)
class Recorded:
    method: str
    path: str
    query: list[tuple[str, str]]
    headers: dict[str, str]
    body: bytes = field(default=b"", repr=False)


class StubFreelancer:
    def __init__(self) -> None:
        self._replies: dict[str, list[Reply]] = {}
        self.requests: list[Recorded] = []
        self._lock = threading.Lock()
        self.base_url = ""

    def reply(self, path: str, *replies: Reply) -> None:
        """Queue replies for ``path``; the last one repeats once the queue drains.

        ``POST <path>`` answers only that method.
        """
        self._replies[path] = list(replies)

    def success(self, path: str, result: object) -> None:
        self.reply(path, Reply(body={"status": "success", "result": result}))

    def next_reply(
        self, method: str, raw_path: str, headers: dict[str, str], body: bytes = b""
    ) -> Reply:
        parts = urlsplit(raw_path)
        path = parts.path.removeprefix(API_PREFIX)
        with self._lock:
            self.requests.append(Recorded(method, path, parse_qsl(parts.query), headers, body))
            queue = self._replies.get(f"{method} {path}") or self._replies.get(path)
            if not queue:
                return Reply(status=404, body="")
            return queue.pop(0) if len(queue) > 1 else queue[0]


class _Handler(BaseHTTPRequestHandler):
    stub: StubFreelancer

    def do_GET(self) -> None:
        self._serve("GET")

    def do_POST(self) -> None:
        self._serve("POST")

    def _serve(self, method: str) -> None:
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        reply = self.stub.next_reply(method, self.path, dict(self.headers.items()), body)
        if reply.delay_s:
            time.sleep(reply.delay_s)
        if isinstance(reply.body, bytes):
            payload = reply.body
        elif isinstance(reply.body, str):
            payload = reply.body.encode("utf-8")
        else:
            payload = json.dumps(reply.body).encode("utf-8")
        self.send_response(reply.status)
        for name, value in reply.headers.items():
            self.send_header(name, value)
        length = reply.declared_length if reply.declared_length is not None else len(payload)
        self.send_header("Content-Length", str(length))
        self.end_headers()
        try:
            if reply.trickle_s:
                for index in range(len(payload)):
                    self.wfile.write(payload[index : index + 1])
                    self.wfile.flush()
                    time.sleep(reply.trickle_s)
            else:
                self.wfile.write(payload)
            if reply.stall_s:
                self.wfile.flush()
                time.sleep(reply.stall_s)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            return  # the client gave up, which is what deadline tests expect

    def log_message(self, format: str, *args: Any) -> None:
        return  # keep test output quiet


@pytest.fixture
def freelancer_stub() -> Iterator[StubFreelancer]:
    stub = StubFreelancer()
    handler = type("Handler", (_Handler,), {"stub": stub})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    # A short poll interval keeps shutdown fast; the default 0.5 s added up per test.
    thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
    thread.start()
    stub.base_url = f"http://127.0.0.1:{server.server_address[1]}{API_PREFIX}"
    try:
        yield stub
    finally:
        server.shutdown()
        server.server_close()


def project_json(**changes: Any) -> dict[str, Any]:
    """A project shaped like the live API response (many unused fields omitted)."""
    base: dict[str, Any] = {
        "id": 40810453,
        "title": "Python scraper for product pages",
        "status": "active",
        "seo_url": "python/scraper",
        "type": "fixed",
        "currency": {"id": 11, "code": "INR", "exchange_rate": 0.010684, "sign": "Rs"},
        "budget": {"minimum": 1500.0, "maximum": 12500.0},
        "bid_stats": {"bid_count": 3, "bid_avg": 1050.0},
        "jobs": [{"id": 13, "name": "Python"}, {"id": 95, "name": "Web Scraping"}],
        "language": "en",
        "time_submitted": 1794254798,
        "description": "Scrape 500 product pages into CSV.",
        "upgrades": {"featured": False},
        "hidebids": False,
    }
    base.update(changes)
    return base


def self_json() -> dict[str, Any]:
    return {
        "id": 76352507,
        "username": "owner",
        "hourly_rate": 35.0,
        "membership_package": {
            "id": 1,
            "name": "free",
            "bid_limit": 6,
            "bid_refresh_rate": 1.0,
            "job_limit": 20,
        },
    }


def bid_json(project_id: int, *, retracted: bool = False) -> dict[str, Any]:
    return {
        "id": project_id + 1,
        "bidder_id": 76352507,
        "project_id": project_id,
        "retracted": retracted,
        "amount": 30.0,
        "period": 3,
        "description": "sample",
        "time_submitted": 1782934739,
        "highlighted": False,
        "sealed": False,
    }


def client_json(**changes: Any) -> dict[str, Any]:
    """A client profile shaped like the live API response (many unused fields omitted)."""
    base: dict[str, Any] = {
        "id": 555,
        "username": "acme",
        "location": {"country": {"code": "in"}},
        "employer_reputation": {"entire_history": {"overall": 4.87, "reviews": 23}},
        "status": {"payment_verified": True},
    }
    base.update(changes)
    return base
