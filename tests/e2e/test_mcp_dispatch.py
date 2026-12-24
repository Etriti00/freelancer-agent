"""What the owner's computer asks GitHub for: the card of a new draft, and the bid of an
approved one. It can do neither itself."""

from __future__ import annotations

import itertools
import json
from typing import Any

import psycopg
import pytest

from tests.e2e.test_mcp_propose import bid, db, project, stored
from tests.e2e.test_mcp_server import ask, laptop
from tests.fixtures.drafts import insert_open_draft
from tests.fixtures.http_stub import StubHttp, http_stub

__all__ = ["db", "http_stub", "laptop"]

NUMBERS = itertools.count(310)
TOKEN = "fake-token-of-the-laptop"  # noqa: S105


def github(stub: StubHttp) -> dict[str, str]:
    return {
        "FA_GITHUB_REPOSITORY": "owner/repo",
        "FA_GITHUB_TOKEN": TOKEN,
        "FA_LOCAL_ENDPOINTS": json.dumps({"github": stub.base_url}),
    }


def inputs(stub: StubHttp) -> list[dict[str, str]]:
    return [json.loads(request.body)["inputs"] for request in stub.requests]


def test_the_card_of_a_new_draft_is_asked_for_at_once(
    laptop: str, db: psycopg.Connection[Any], http_stub: StubHttp
) -> None:
    http_stub.status = 204
    ((failed, made),) = ask(laptop, bid(project(db, 301)), **github(http_stub))
    assert (failed, made["card"]) == (
        False,
        "asked for; it comes in some minutes, unless the agent is off or paused",
    )
    assert inputs(http_stub) == [{"task": "send_cards"}]
    (request,) = http_stub.requests
    assert request.path == "/repos/owner/repo/actions/workflows/mcp-dispatch.yml/dispatches"
    assert request.headers["authorization"] == f"Bearer {TOKEN}"


def test_a_refused_bid_asks_for_nothing(
    laptop: str, db: psycopg.Connection[Any], http_stub: StubHttp
) -> None:
    ((failed, _),) = ask(laptop, bid(project(db, 302), amount_minor=1), **github(http_stub))
    assert (failed, http_stub.requests) == (True, [])


def test_the_draft_stays_when_the_card_could_not_be_asked_for(
    laptop: str, db: psycopg.Connection[Any], http_stub: StubHttp
) -> None:
    http_stub.status = 401
    ((failed, made),) = ask(laptop, bid(project(db, 303)), **github(http_stub))
    assert (failed, stored(db, 303)) == (False, 1)
    assert "next hourly run" in made["card"]
    assert "http_401" in made["card"]
    ((failed, made),) = ask(laptop, bid(project(db, 304)))
    assert (failed, "FA_GITHUB_REPOSITORY" in made["card"]) == (False, True)


def test_an_approved_bid_is_handed_to_the_job(
    laptop: str, db: psycopg.Connection[Any], http_stub: StubHttp
) -> None:
    http_stub.status = 204
    with db.transaction():
        draft = insert_open_draft(db, 305, "approved")
    ((failed, answer),) = ask(
        laptop, ("submit_approved_draft", {"draft_id": draft}), **github(http_stub)
    )
    assert (failed, answer) == (False, {"dispatched": True})
    assert inputs(http_stub) == [{"task": "submit", "draft_id": draft}]


def test_nothing_else_is_handed_over(
    laptop: str, db: psycopg.Connection[Any], http_stub: StubHttp
) -> None:
    with db.transaction():
        waiting = insert_open_draft(db, 306, "awaiting_approval", source="mcp")
    drafts = (waiting, "00000000-0000-0000-0000-000000000000", "not-an-id")
    calls = [("submit_approved_draft", {"draft_id": one}) for one in drafts]
    answers = ask(laptop, *calls, **github(http_stub))
    assert [failed for failed, _ in answers] == [True] * 3
    assert "a bid that is awaiting_approval" in answers[0][1]
    assert "no such draft" in answers[1][1]
    assert http_stub.requests == []


@pytest.mark.parametrize(
    ("changes", "why"),
    [
        ({"FA_GITHUB_REPOSITORY": ""}, "FA_GITHUB_REPOSITORY"),
        ({"FA_GITHUB_REPOSITORY": "no name"}, "owner/name"),
        ({"FA_GITHUB_TOKEN": ""}, "github_token"),
        (
            {"FA_LOCAL_ENDPOINTS": json.dumps({"github": "https://evil.example"})},
            "FA_LOCAL_ENDPOINTS",
        ),
        ({}, "http_403"),
    ],
)
def test_a_job_that_was_not_started_is_told(
    laptop: str,
    db: psycopg.Connection[Any],
    http_stub: StubHttp,
    changes: dict[str, str],
    why: str,
) -> None:
    http_stub.status = 403
    with db.transaction():
        draft = insert_open_draft(db, next(NUMBERS), "approved")
    ((failed, told),) = ask(
        laptop, ("submit_approved_draft", {"draft_id": draft}), **(github(http_stub) | changes)
    )
    assert (failed, why in told, TOKEN in told) == (True, True, False), told
    assert len(http_stub.requests) == (0 if changes else 1)
