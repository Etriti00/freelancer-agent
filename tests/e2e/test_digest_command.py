"""``digest``: the owner gets one summary of the day."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from freelancer_agent.config import load_config
from freelancer_agent.runner import __main__ as runner
from tests.e2e.test_runner_command import RUN_LINK, Inside, config, inside
from tests.fixtures.drafts import insert_open_draft
from tests.fixtures.hourly_world import World, events, server, world
from tests.fixtures.telegram_stub import TelegramReply

__all__ = ["config", "inside", "server", "world"]


def test_the_summary_has_the_figures_of_the_day_before(world: World, config: Path) -> None:
    with world.admin.transaction():
        world.admin.execute("SET LOCAL session_replication_role = replica")
        for number in range(1, 6):
            insert_open_draft(world.admin, number, "awaiting_approval")
        for change in (
            "UPDATE projects SET first_seen_at = now() - interval '1 day'",
            # The fifth is of today: the summary of tomorrow has it.
            "UPDATE drafts SET created_at = now() - interval '1 day' WHERE project_id < 5",
        ):
            world.admin.execute(change)
        world.admin.execute("UPDATE runtime_state SET paused = true WHERE id = 1")
    done = world.command("digest", config, FA_ANTHROPIC_API_KEY=None, FA_GITHUB_TOKEN=None)
    assert (done.code, [one["event"] for one in events(done.printed)]) == (0, ["digest_finished"])
    (card,) = world.cards()
    text = card["text"]
    assert text.startswith("Daily summary 20")
    assert "Projects: 5 seen, 0 rated, 4 drafted\n" in text
    assert "5 waiting for you" in text
    assert "Limits reached: drafts per day" in text
    assert "Bids left: 6" in text


def test_nothing_is_sent_while_the_agent_is_off(world: World, inside: Inside) -> None:
    code, printed = inside("digest", AGENT_ENABLED=None, FA_DATABASE_URL=None)
    assert (code, events(printed)) == (0, [{"event": "nothing_to_do", "reason": "agent_disabled"}])
    assert world.telegram.calls == []


def test_the_rest_is_told_if_freelancer_does_not_answer(world: World, inside: Inside) -> None:
    away = f'{{"freelancer": "http://127.0.0.1:9/api/", "telegram": "{world.telegram.base_url}"}}'
    code, printed = inside("digest", FA_LOCAL_ENDPOINTS=away)
    assert (code, events(printed)[0]["event"]) == (0, "bids_left_unknown")
    (card,) = world.cards()
    assert "Bids left: unknown" in card["text"]


def test_a_summary_that_was_not_sent_is_a_failure(world: World, inside: Inside) -> None:
    world.telegram.queue("sendMessage", TelegramReply(status=400, body={"ok": False}))
    assert inside("digest")[0] == 1
    assert inside("failed", FAILED_COMMAND="digest")[0] == 0
    said = world.cards()[-1]["text"]
    assert said == f"The daily summary could not be made: run_died\nRun: {RUN_LINK}"


@pytest.mark.parametrize(("hours", "day"), [(-1, 29), (0, 30), (23, 30), (24, 31)])
def test_it_is_always_about_the_last_day_that_is_over(  # noqa: PLR0913, PLR0917
    world: World,
    config: Path,
    inside: Inside,
    monkeypatch: pytest.MonkeyPatch,
    hours: int,
    day: int,
) -> None:
    midnight = datetime(2026, 12, 31, tzinfo=ZoneInfo(load_config(config).timezone))

    class Clock(datetime):
        @classmethod
        def now(cls, tz: object = None) -> datetime:
            return (midnight + timedelta(hours=hours)).astimezone(UTC)

    monkeypatch.setattr(runner, "datetime", Clock)
    assert inside("digest")[0] == 0
    assert world.cards()[0]["text"].startswith(f"Daily summary 2026-12-{day}\n")
