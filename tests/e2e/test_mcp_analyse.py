"""``analyse_project`` as Claude Code uses it: the models of the hourly run, the owner's
limits and the budget of the day, for a project that is stored."""

from __future__ import annotations

import itertools
import json
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import psycopg
import pytest

from tests.e2e.test_mcp_propose import db, project
from tests.e2e.test_mcp_server import BAIT, ask, laptop
from tests.e2e.test_pipeline_propose import ANALYST, TRIAGE, rating, value
from tests.fixtures.llm_stub import (
    Reply,
    StubLLM,
    anthropic_stub,
    api_error,
    message,
    openai_error,
    openai_stub,
)

__all__ = ["anthropic_stub", "db", "laptop", "openai_stub"]

NUMBERS = itertools.count(400)
FALLBACK = "gpt-6.1-sol"


def analyse(project_id: int) -> tuple[str, dict[str, Any]]:
    return "analyse_project", {"project_id": project_id}


def models(claude: StubLLM, openai: StubLLM | None = None) -> dict[str, str]:
    urls = {"anthropic": claude.base_url, "openai": (openai or claude).base_url}
    return {
        "FA_LOCAL_ENDPOINTS": json.dumps(urls),
        "FA_ANTHROPIC_API_KEY": "secret-anthropic",
        "FA_OPENAI_API_KEY": "secret-openai",
    }


def rows(db: psycopg.Connection[Any], table: str, number: int) -> int:
    query = f"SELECT count(*) FROM {table} WHERE project_id = %s"  # noqa: S608
    row = db.execute(query, (number,)).fetchone()  # pyright: ignore[reportArgumentType]
    assert row is not None
    return row[0]


def test_a_project_is_rated_priced_and_stored(
    laptop: str, db: psycopg.Connection[Any], anthropic_stub: StubLLM
) -> None:
    number = project(db, next(NUMBERS), description=f"Scrape a shop. {BAIT}", skill_ids=[13, 9999])
    anthropic_stub.text(TRIAGE, rating(90))
    anthropic_stub.text(ANALYST, value("150"))
    ((failed, made), (_, seen)) = ask(
        laptop, analyse(number), ("get_project", {"project_id": number}), **models(anthropic_stub)
    )
    assert not failed, made
    price = made["price"]
    assert price["lowest_minor"] <= price["amount_minor"] <= price["highest_minor"]
    assert (price["currency"], price["period_days"]) == ("USD", 5)
    assert (made["est_hours_low"], made["est_hours_high"]) == ("3", "6")
    # What the models wrote is marked like the words of the client they read.
    assert made["untrusted"]["reasons"] == "python"
    assert made["untrusted"]["price_rationale"] == "Within budget."
    assert seen["analysis"]["fit_score"] == made["fit_score"]
    calls = db.execute(
        "SELECT role, outcome, cost_usd_micros > 0 FROM llm_calls WHERE project_id = %s"
        " ORDER BY id",
        (number,),
    ).fetchall()
    assert calls == [("triage", "ok", True), ("analyst", "ok", True)]
    # The names of the skills are not stored, so the models get their numbers.
    (asked,) = anthropic_stub.requests_for(TRIAGE)
    prompt = json.dumps(asked.body)
    assert "the developer has: skill 13; required skills the developer lacks: skill 9999" in prompt


@pytest.mark.parametrize(
    ("columns", "message"),
    [
        ({"status": "closed"}, "not open for bids"),
        ({"budget_max_minor": None}, "no maximum budget"),
        ({"budget_min_minor": 100, "budget_max_minor": 500}, "below the owner's minimum"),
        ({"purged_at": "2026-12-01T00:00Z"}, "no such project is stored"),
    ],
)
def test_no_model_is_asked_about_a_project_nobody_can_bid_on(
    laptop: str,
    db: psycopg.Connection[Any],
    anthropic_stub: StubLLM,
    columns: dict[str, object],
    message: str,
) -> None:
    number = project(db, next(NUMBERS), **columns)
    ((failed, why),) = ask(laptop, analyse(number), **models(anthropic_stub))
    assert (failed, message in why) == (True, True), why
    assert anthropic_stub.requests == []


def test_the_budget_of_the_day_is_shared_with_the_hourly_run(
    laptop: str, db: psycopg.Connection[Any], anthropic_stub: StubLLM
) -> None:
    number = project(db, next(NUMBERS))
    db.execute(
        "INSERT INTO llm_calls (trace_id, role, provider, model, prompt_version, input_tokens,"
        " output_tokens, latency_ms, cost_usd_micros, outcome)"
        " VALUES ('runner', 'triage', 'anthropic', 'm', 'v', 1, 1, 1, 2000000, 'ok')"
    )
    try:
        ((failed, why),) = ask(laptop, analyse(number), **models(anthropic_stub))
    finally:
        db.execute("UPDATE llm_calls SET cost_usd_micros = 0 WHERE trace_id = 'runner'")
    assert (failed, "used up until midnight UTC" in why) == (True, True), why
    assert anthropic_stub.requests == []


def test_this_computer_leaves_the_hourly_run_half_of_the_budget(
    laptop: str, db: psycopg.Connection[Any], anthropic_stub: StubLLM
) -> None:
    number = project(db, next(NUMBERS))
    db.execute(
        "INSERT INTO llm_calls (trace_id, role, provider, model, prompt_version, input_tokens,"
        " output_tokens, latency_ms, cost_usd_micros, outcome)"
        " VALUES ('mcp-before', 'triage', 'anthropic', 'm', 'v', 1, 1, 1, 1000000, 'ok')"
    )
    try:
        ((failed, why),) = ask(laptop, analyse(number), **models(anthropic_stub))
    finally:
        db.execute("UPDATE llm_calls SET cost_usd_micros = 0 WHERE trace_id = 'mcp-before'")
    assert (failed, "this computer used its half" in why) == (True, True), why
    assert anthropic_stub.requests == []


def test_text_that_cannot_be_stored_is_told_in_words(
    laptop: str, db: psycopg.Connection[Any], anthropic_stub: StubLLM
) -> None:
    number = project(db, next(NUMBERS))
    anthropic_stub.text(TRIAGE, rating(90))
    anthropic_stub.text(ANALYST, json.dumps(json.loads(value("150")) | {"scope_risks": ["a\0b"]}))
    ((failed, why),) = ask(laptop, analyse(number), **models(anthropic_stub))
    assert (failed, "characters that cannot be stored" in why) == (True, True), why
    assert rows(db, "project_analyses", number) == 0


def test_models_that_are_down_leave_nothing_behind(
    laptop: str, db: psycopg.Connection[Any], anthropic_stub: StubLLM, openai_stub: StubLLM
) -> None:
    number = project(db, next(NUMBERS))
    anthropic_stub.reply(TRIAGE, api_error(400, "invalid_request_error"))
    openai_stub.reply(FALLBACK, openai_error(400, "invalid_request_error"))
    ((failed, why),) = ask(laptop, analyse(number), **models(anthropic_stub, openai_stub))
    assert (failed, "the models gave no usable answer" in why) == (True, True), why
    assert "secret" not in why
    assert rows(db, "project_analyses", number) == 0


def test_a_missing_key_is_named(laptop: str, db: psycopg.Connection[Any]) -> None:
    ((failed, why),) = ask(laptop, analyse(project(db, next(NUMBERS))))
    assert (failed, "anthropic_api_key" in why) == (True, True), why


def test_nothing_is_kept_about_a_project_purged_meanwhile(
    laptop: str, db: psycopg.Connection[Any], anthropic_stub: StubLLM
) -> None:
    number = project(db, next(NUMBERS))
    anthropic_stub.text(TRIAGE, rating(90))
    answer = message(value("150"), model=ANALYST)
    anthropic_stub.reply(ANALYST, Reply(body=answer, delay_s=2))
    with ThreadPoolExecutor(1) as pool:
        asked = pool.submit(ask, laptop, analyse(number), **models(anthropic_stub))
        deadline = time.monotonic() + 30
        while not anthropic_stub.requests_for(ANALYST):
            assert time.monotonic() < deadline
            time.sleep(0.01)
        db.execute("UPDATE projects SET purged_at = now() WHERE id = %s", (number,))
        ((failed, why),) = asked.result(timeout=30)
    assert (failed, "just changed" in why) == (True, True), why
    assert rows(db, "project_analyses", number) == 0
