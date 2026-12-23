"""The full dry run through the real start command, once per way it can go. Each run is
its own process, and what the next one finds is only what PostgreSQL kept."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import yaml

from tests.e2e.test_pipeline_propose import ANALYST, TRIAGE, rating, value
from tests.e2e.test_runner_command import config
from tests.fixtures.hourly_world import DOWN, SEARCH, World, events, server, world
from tests.fixtures.llm_stub import Reply, api_error, message

__all__ = ["config", "server", "world"]


def waiting(*projects: int) -> list[tuple[int, str]]:
    return [(n, "awaiting_approval") for n in projects]


def test_a_normal_run_and_one_that_finds_nothing_new(world: World, config: Path) -> None:
    world.post(1, 2)
    assert world.command("hourly", config).code == 0
    assert (world.drafts(), len(world.cards())) == (waiting(1, 2), 2)
    asked = len(world.claude.requests)
    again = world.command("hourly", config)
    assert (again.code, events(again.printed)) == (
        0,
        [{"event": "run_finished", "outcome": "ok"}],
    )
    assert (world.drafts(), len(world.cards())) == (waiting(1, 2), 2)
    assert len(world.claude.requests) == asked
    assert len(world.http.requests) == 2  # One sign of life per run.
    assert world.nothing_was_submitted()


def test_with_the_api_down_the_next_run_catches_up(world: World, config: Path) -> None:
    world.api.reply(SEARCH, DOWN)
    assert world.command("hourly", config).code == 1
    assert (world.projects(), world.claude.requests, world.http.requests) == ({}, [], [])
    world.post(1, 2)
    assert world.command("hourly", config).code == 0
    assert world.drafts() == waiting(1, 2)
    assert world.nothing_was_submitted()


def test_with_the_models_down_the_next_run_catches_up(world: World, config: Path) -> None:
    world.post(1, 2)
    world.claude.reply(TRIAGE, api_error(401, "authentication_error"))
    first = world.command("hourly", config)
    assert first.code == 0
    left = {"event": "left_for_next_run", "code": "llm:unavailable:http_404", "times": 2}
    assert left in events(first.printed)
    assert (world.projects(), world.drafts()) == ({1: "new", 2: "new"}, [])
    world.claude.text(TRIAGE, rating())
    world.post()  # Even if the search never returns them again.
    assert world.command("hourly", config).code == 0
    assert world.drafts() == waiting(1, 2)
    assert world.nothing_was_submitted()


def test_with_the_budget_used_up_the_projects_wait(world: World, config: Path) -> None:
    world.post(1, 2)
    raw: dict[str, Any] = yaml.safe_load(config.read_text(encoding="utf-8"))
    enough = config.read_text(encoding="utf-8")
    raw["caps"] |= {"daily_llm_budget_usd": 0.01, "run_llm_budget_usd": 0.01}
    config.write_text(yaml.safe_dump(raw), encoding="utf-8")
    # This one rating costs 0.02 USD, more than the whole day may.
    dear = Reply(body=message(rating(), model=TRIAGE, usage=(200_000, 200)))
    world.claude.reply(TRIAGE, dear)
    assert world.command("hourly", config).code == 0
    assert (len(world.claude.requests), world.projects()) == (1, {1: "new", 2: "new"})
    (told,) = world.cards()
    assert "Daily LLM budget reached" in told["text"]
    # The next run may not ask at all, and says nothing new.
    assert world.command("hourly", config).code == 0
    assert (len(world.claude.requests), len(world.cards())) == (1, 1)
    config.write_text(enough, encoding="utf-8")
    world.claude.text(TRIAGE, rating())
    assert world.command("hourly", config).code == 0
    assert world.drafts() == waiting(1, 2)
    assert world.nothing_was_submitted()


def test_a_process_killed_halfway_loses_nothing(world: World, config: Path) -> None:
    world.post(1, 2, 3)
    good = message(value(), model=ANALYST)
    world.claude.reply(ANALYST, Reply(body=good), Reply(body=good, delay_s=6.0))
    process = world.start("hourly", config)
    deadline = time.monotonic() + 60
    while len(world.claude.requests_for(ANALYST)) < 2:
        assert process.poll() is None
        assert time.monotonic() < deadline
        time.sleep(0.05)
    process.kill()  # While the second draft is being written.
    process.communicate()
    assert (world.drafts(), world.cards()) == (waiting(1), [])
    assert world.last_run()[-1] is False
    world.claude.text(ANALYST, value())
    world.post()
    assert world.command("hourly", config).code == 0
    assert world.drafts() == waiting(1, 2, 3)
    assert len(world.cards()) == 3
    assert world.nothing_was_submitted()
