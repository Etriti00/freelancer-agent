"""``draft_proposal`` as Claude Code uses it: a bid written by the models of the hourly run,
which waits for the owner like any other."""

from __future__ import annotations

import itertools
import json
from decimal import Decimal
from typing import Any

import anyio
import psycopg

from freelancer_agent.pipeline.cards import card_view
from tests.e2e.test_mcp_analyse import models
from tests.e2e.test_mcp_propose import bid, db, project, source_of, stored
from tests.e2e.test_mcp_server import BAIT, ask, client_of, laptop
from tests.e2e.test_pipeline_propose import ANALYST, CRITIC, PROPOSAL, TRIAGE, rating, review, value
from tests.fixtures.http_stub import StubHttp, http_stub
from tests.fixtures.llm_stub import Reply, StubLLM, anthropic_stub, gemini_stub, message

__all__ = ["anthropic_stub", "db", "gemini_stub", "http_stub", "laptop"]

NUMBERS = itertools.count(500)
WRITTEN = json.dumps({"text": PROPOSAL})


def draft(project_id: int) -> tuple[str, dict[str, Any]]:
    return "draft_proposal", {"project_id": project_id}


def services(claude: StubLLM, gemini: StubLLM, github: StubHttp) -> dict[str, str]:
    given = models(claude)
    urls = json.loads(given["FA_LOCAL_ENDPOINTS"])
    urls |= {"gemini": gemini.base_url, "github": github.base_url}
    return given | {
        "FA_LOCAL_ENDPOINTS": json.dumps(urls),
        "FA_GEMINI_API_KEY": "secret-gemini",
        "FA_GITHUB_REPOSITORY": "owner/repo",
        "FA_GITHUB_TOKEN": "secret-github",
    }


def test_a_written_bid_waits_for_the_owner_with_its_price_limits(
    laptop: str,
    db: psycopg.Connection[Any],
    anthropic_stub: StubLLM,
    gemini_stub: StubLLM,
    http_stub: StubHttp,
) -> None:
    number = project(db, next(NUMBERS), description=f"Scrape a shop. {BAIT}")
    http_stub.status = 204
    anthropic_stub.text(TRIAGE, rating(90))
    # The analyst and the writer are the same model.
    anthropic_stub.text(ANALYST, value("150"), WRITTEN)
    gemini_stub.reply(CRITIC, review())
    ((failed, made),) = ask(
        laptop, draft(number), **services(anthropic_stub, gemini_stub, http_stub)
    )
    assert not failed, made
    assert (made["status"], made["card"].startswith("asked for")) == ("awaiting_approval", True)
    view = card_view(source_of(db, made["draft_id"]), ())
    assert (view.text, view.period_days) == (PROPOSAL, 5)
    row = db.execute(
        "SELECT d.source, d.injection_flag, r.author, r.amount_minor, r.floor_minor,"
        " r.hours_low_clamped FROM drafts d JOIN draft_revisions r ON r.draft_id = d.id"
        " WHERE d.id = %s",
        (made["draft_id"],),
    ).fetchone()
    price = made["price"]
    assert row is not None
    # Submit makes the lower limit from these hours again.
    assert row == ("mcp", True, "mcp", price["amount_minor"], price["lowest_minor"], Decimal(3))
    audit = db.execute(
        "SELECT a.details->'adjustments' = r.policy_adjustments FROM audit_log a"
        " JOIN draft_revisions r USING (draft_id) WHERE draft_id = %s",
        (made["draft_id"],),
    ).fetchone()
    assert audit == (True,)
    # Only the card, which the job sends, brings the buttons that can approve it.
    assert db.execute("SELECT count(*) FROM approval_tokens").fetchone() == (0,)


def test_a_project_with_a_bid_costs_nothing(
    laptop: str,
    db: psycopg.Connection[Any],
    anthropic_stub: StubLLM,
    gemini_stub: StubLLM,
    http_stub: StubHttp,
) -> None:
    number = project(db, next(NUMBERS))
    ((first, _), (failed, why)) = ask(
        laptop, bid(number), draft(number), **services(anthropic_stub, gemini_stub, http_stub)
    )
    assert (first, failed, "already has a bid" in why) == (False, True, True), why
    assert anthropic_stub.requests == []


def test_two_calls_at_once_pay_only_once(
    laptop: str,
    db: psycopg.Connection[Any],
    anthropic_stub: StubLLM,
    gemini_stub: StubLLM,
    http_stub: StubHttp,
) -> None:
    number = project(db, next(NUMBERS))
    http_stub.status = 204
    anthropic_stub.reply(TRIAGE, Reply(body=message(rating(90), model=TRIAGE), delay_s=2))
    anthropic_stub.text(ANALYST, value("150"), WRITTEN)
    gemini_stub.reply(CRITIC, review())
    failed: list[bool] = []

    async def both() -> None:
        given = services(anthropic_stub, gemini_stub, http_stub)
        async with client_of(laptop, **given) as client, anyio.create_task_group() as group:

            async def call() -> None:
                failed.append(bool((await client.call_tool(*draft(number))).is_error))

            group.start_soon(call)
            group.start_soon(call)

    anyio.run(both)
    assert sorted(failed) == [False, True]
    assert (stored(db, number), len(anthropic_stub.requests_for(TRIAGE))) == (1, 1)


def test_a_text_the_critic_refuses_twice_is_not_stored(
    laptop: str,
    db: psycopg.Connection[Any],
    anthropic_stub: StubLLM,
    gemini_stub: StubLLM,
    http_stub: StubHttp,
) -> None:
    number = project(db, next(NUMBERS))
    anthropic_stub.text(TRIAGE, rating(90))
    anthropic_stub.text(ANALYST, value("150"), WRITTEN, WRITTEN)
    gemini_stub.reply(CRITIC, review("revise"), review("revise"))
    ((failed, why),) = ask(
        laptop, draft(number), **services(anthropic_stub, gemini_stub, http_stub)
    )
    assert (failed, "no text passed the review" in why) == (True, True), why
    assert (stored(db, number), http_stub.requests) == (0, [])


def test_the_limits_of_the_laptop_hold_for_written_bids_too(
    laptop: str,
    db: psycopg.Connection[Any],
    anthropic_stub: StubLLM,
    gemini_stub: StubLLM,
    http_stub: StubHttp,
) -> None:
    http_stub.status = 204
    waiting = [bid(project(db, next(NUMBERS))) for _ in range(5)]
    number = project(db, next(NUMBERS))
    *made, (failed, why) = ask(
        laptop, *waiting, draft(number), **services(anthropic_stub, gemini_stub, http_stub)
    )
    assert [bad for bad, _ in made] == [False] * 5
    assert (failed, "5 drafts of this computer already wait" in why) == (True, True), why
    assert (stored(db, number), anthropic_stub.requests) == (0, [])
