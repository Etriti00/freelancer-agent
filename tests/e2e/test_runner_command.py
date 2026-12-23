"""The real start command as the workflow runs it: its own process, the settings from
the environment, the shipped config, and only stub servers and PostgreSQL around it."""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, NoReturn

import keyring
import pytest
import yaml

from freelancer_agent.runner.__main__ import main
from freelancer_agent.telegram.render import TEST_NOTICE
from tests.e2e.test_pipeline_propose import ANALYST, CRITIC, GENERATOR, TRIAGE, path, rating
from tests.fixtures.drafts import insert_open_draft
from tests.fixtures.freelancer_stub import project_json, self_json
from tests.fixtures.hourly_world import DOWN, SEARCH, SELF, World, events, server, world
from tests.fixtures.llm_stub import Reply, message
from tests.fixtures.telegram_stub import TelegramReply

__all__ = ["server", "world"]

type Inside = Callable[..., tuple[int, str]]
RUN_LINK = "https://github.com/owner/repo/actions/runs/77"


@pytest.fixture
def config(tmp_path: Path) -> Path:
    """The shipped config, open all day, with one model name per role for the stubs."""
    raw: dict[str, Any] = yaml.safe_load(Path("config/config.yaml").read_text(encoding="utf-8"))
    # Where it is noon now, so no test ever starts outside the active hours.
    ahead = 12 - datetime.now(UTC).hour
    raw["timezone"] = f"Etc/GMT{-ahead:+d}"  # POSIX counts the other way round.
    names = {"triage": TRIAGE, "analyst": ANALYST, "generator": GENERATOR, "critic": CRITIC}
    for role, model in names.items():
        raw["llm"][role]["model"] = model
    file = tmp_path / "config.yaml"
    file.write_text(yaml.safe_dump(raw), encoding="utf-8")
    return file


def test_a_dry_run_shows_inert_cards_and_reports_success(world: World, config: Path) -> None:
    world.post(1, 2, 3)
    done = world.command("hourly", config)
    assert (done.code, events(done.printed)) == (
        0,
        [{"event": "run_finished", "outcome": "ok"}],
    )
    assert world.projects() == {1: "drafted", 2: "drafted", 3: "new"}
    cards = world.cards()
    assert len(cards) == 2
    assert all(card["text"].startswith(TEST_NOTICE) for card in cards)
    assert set(callbacks(cards)) == {"test"}
    assert [request.path for request in world.http.requests] == ["/ping/secret-heartbeat"]
    assert world.nothing_was_submitted()
    assert world.rows("SELECT github_run_id, outcome FROM runs") == [(77, "ok")]


def callbacks(cards: list[dict[str, Any]]) -> list[str]:
    rows = [row for card in cards for row in card["reply_markup"]["inline_keyboard"]]
    return [button["callback_data"] for row in rows for button in row]


@pytest.fixture
def inside(
    world: World, config: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> Inside:
    """The same command in this process, which starts faster; for settings only."""

    def no_secret(service: str, name: str) -> None:
        """The credential store of this computer must not fill a gap."""

    def run(command: str = "hourly", **changes: str | None) -> tuple[int, str]:
        settings = world.settings(config, **changes)
        with monkeypatch.context() as patch:
            for name in [name for name in os.environ if name.startswith(("FA_", "GITHUB_"))]:
                patch.delenv(name)
            for name, value in settings.items():
                patch.setenv(name, value)
            patch.setattr(keyring, "get_password", no_secret)
            root = logging.getLogger()
            patch.setattr(root, "handlers", root.handlers)
            patch.setattr(root, "level", root.level)
            code = main([command], settings)
        captured = capsys.readouterr()
        return code, captured.out + captured.err

    return run


@pytest.mark.parametrize("value", [None, "", "1", "True", "false"])
def test_nothing_happens_unless_the_agent_is_enabled(
    world: World, inside: Inside, value: str | None
) -> None:
    # Not even its secrets are read.
    code, printed = inside(AGENT_ENABLED=value, FA_DATABASE_URL=None)
    quiet = [{"event": "nothing_to_do", "reason": "agent_disabled"}]
    assert (code, events(printed)) == (0, quiet)
    assert (world.api.requests, world.telegram.calls, world.http.requests) == ([], [], [])


def test_a_pause_is_a_quiet_success_without_a_ping(world: World, inside: Inside) -> None:
    world.admin.execute("UPDATE runtime_state SET paused = true")
    code, printed = inside()
    assert (code, events(printed)) == (0, [{"event": "nothing_to_do", "reason": "paused"}])
    assert (world.api.requests, world.http.requests) == ([], [])


@pytest.mark.parametrize(
    ("dry_run", "submit", "started"),
    [("false", "true", 1), (None, "true", 0), ("no", "true", 0), ("false", None, 0)],
)
def test_a_submit_is_started_only_with_every_switch_on(
    world: World, inside: Inside, dry_run: str | None, submit: str | None, started: int
) -> None:
    world.post()
    world.api.success(path(7), project_json(id=7))
    with world.admin.transaction():
        draft = insert_open_draft(world.admin, 7, "approved", approved_ago=timedelta(minutes=6))
    code, _ = inside(DRY_RUN=dry_run, SUBMIT_ENABLED=submit)
    assert code == 0
    posts = [request for request in world.http.requests if request.method == "POST"]
    assert len(posts) == started
    for post in posts:
        assert json.loads(post.body)["inputs"] == {"task": "submit", "draft_id": draft}
    assert all(request.method == "GET" for request in world.api.requests)


def test_a_live_run_shows_real_buttons(world: World, config: Path) -> None:
    world.post(1)
    assert world.command("hourly", config, DRY_RUN="false").code == 0
    (card,) = world.cards()
    assert TEST_NOTICE not in card["text"]
    assert "test" not in callbacks([card])


def test_a_failed_run_tells_the_owner_once_and_is_no_sign_of_life(
    world: World, config: Path
) -> None:
    world.api.reply(SEARCH, DOWN)
    done = world.command("hourly", config)
    assert (done.code, done.github_output) == (1, "alerted=true\n")
    (alert,) = world.cards()
    assert alert["text"] == f"Hourly run failed: discover:freelancer:503\nRun: {RUN_LINK}"
    assert world.http.requests == []


def test_an_unreachable_database_is_reported(world: World, inside: Inside) -> None:
    url = "postgresql://runner:throwaway@127.0.0.1:9/app"
    code, _ = inside(FA_DATABASE_URL=url)
    assert code == 1
    assert world.cards()[0]["text"].startswith("Hourly run failed: start:store:")


def test_an_alert_that_was_not_delivered_fails_the_run(
    world: World, inside: Inside, config: Path
) -> None:
    world.api.reply(SEARCH, DOWN)
    refused = TelegramReply(status=403, body={"ok": False, "error_code": 403})
    world.telegram.queue("sendMessage", refused)
    code, _ = inside()
    assert (code, config.with_name("github_output").exists()) == (1, False)


def test_a_good_run_fails_when_the_owner_could_not_be_told_something(
    world: World, inside: Inside
) -> None:
    world.post()
    world.api.success(SELF, self_json() | {"membership_package": None})
    refused = TelegramReply(status=403, body={"ok": False, "error_code": 403})
    world.telegram.queue("sendMessage", refused)
    code, printed = inside()
    assert code == 1
    assert {"event": "run_finished", "outcome": "ok"} in events(printed)
    assert {"event": "alert_not_sent", "code": "api_403"} in events(printed)
    assert world.http.requests == []


def test_the_budget_alert_counts_as_told_only_when_it_arrived(
    world: World, inside: Inside, config: Path
) -> None:
    world.post(1, 2)
    refused = TelegramReply(status=403, body={"ok": False, "error_code": 403})
    world.telegram.queue("sendMessage", refused)
    told = "SELECT count(*) FROM audit_log WHERE event = 'budget_reached'"
    raw = yaml.safe_load(config.read_text(encoding="utf-8"))
    raw["caps"] |= {"daily_llm_budget_usd": 0.01, "run_llm_budget_usd": 0.01}
    config.write_text(yaml.safe_dump(raw), encoding="utf-8")
    # This one rating costs 0.02 USD, more than the whole day may.
    dear = Reply(body=message(rating(), model=TRIAGE, usage=(200_000, 200)))
    world.claude.reply(TRIAGE, dear)
    assert (inside()[0], world.rows(told)) == (1, [(0,)])
    assert (inside()[0], world.rows(told)) == (0, [(1,)])
    assert (inside()[0], world.rows(told)) == (0, [(1,)])
    assert sum("Daily LLM budget reached" in card["text"] for card in world.cards()) == 2


def test_a_killed_run_is_reported_by_the_second_command(world: World, config: Path) -> None:
    # Whatever else is missing or broken may be why the run died.
    done = world.command("failed", config, FA_DATABASE_URL=None, FA_CONFIG="missing.yaml")
    assert done.code == 0
    assert world.cards()[0]["text"] == f"Hourly run failed: run_died\nRun: {RUN_LINK}"


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("FA_DATABASE_URL", None),
        ("FA_DATABASE_URL", "not an address"),
        ("FA_FREELANCER_TOKEN", ""),
        ("FA_OWNER_CHAT_ID", "@someone"),
        ("FA_CONFIG", "missing.yaml"),
        ("FA_LOCAL_ENDPOINTS", '{"freelancer": "https://evil.example/"}'),
        ("FA_LOCAL_ENDPOINTS", '{"other": "http://127.0.0.1:1"}'),
        ("FA_LOCAL_ENDPOINTS", "[]"),
        ("FA_LOCAL_ENDPOINTS", "{"),
    ],
)
def test_a_bad_setting_stops_the_run_before_it_starts(
    world: World, inside: Inside, name: str, value: str | None
) -> None:
    code, printed = inside(**{name: value})
    assert (code, printed.startswith("configuration: ")) == (2, True)
    assert (world.api.requests, world.telegram.calls) == ([], [])


@pytest.mark.parametrize("name", ["FA_HEARTBEAT_URL", "FA_GITHUB_TOKEN", "GITHUB_REPOSITORY"])
def test_a_live_run_needs_what_a_dry_run_can_do_without(
    world: World, inside: Inside, name: str
) -> None:
    world.post()
    assert inside(**{name: None})[0] == 0
    assert inside(DRY_RUN="false", SUBMIT_ENABLED="true", **{name: None})[0] == 2


def test_a_cancelled_run_prints_no_traceback(capsys: pytest.CaptureFixture[str]) -> None:
    class Cancelled(dict[str, str]):
        def get(self, *_: object) -> NoReturn:
            raise KeyboardInterrupt("secret")

    root = logging.getLogger()
    before = (root.handlers, root.level)
    try:
        assert main(["hourly"], Cancelled()) == 1
    finally:
        root.handlers, root.level = before
    captured = capsys.readouterr()
    assert events(captured.out + captured.err) == [{"event": "cancelled"}]


def test_an_unknown_command_is_refused(world: World, inside: Inside) -> None:
    code, printed = inside("submit_everything")
    assert (code, printed.strip()) == (
        2,
        "usage: python -m freelancer_agent.runner {hourly,failed}",
    )
