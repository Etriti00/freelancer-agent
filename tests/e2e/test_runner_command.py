"""The real start command as the workflow runs it: its own process, the settings from
the environment, the shipped config, and only stub servers and PostgreSQL around it."""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, NoReturn

import keyring
import pytest
import yaml

from freelancer_agent.runner.__main__ import main
from freelancer_agent.telegram.render import TEST_NOTICE
from tests.e2e.test_hourly import two_days_of_runs
from tests.e2e.test_pipeline_propose import ANALYST, CRITIC, GENERATOR, TRIAGE, path, rating
from tests.fixtures.drafts import insert_open_draft
from tests.fixtures.freelancer_stub import project_json, self_json
from tests.fixtures.hourly_world import DOWN, SEARCH, SELF, World, events, server, world
from tests.fixtures.llm_stub import Reply, api_error, message
from tests.fixtures.logs import logging_restored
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
            with logging_restored():
                code = main([command], settings)
        captured = capsys.readouterr()
        return code, captured.out + captured.err

    return run


@pytest.mark.parametrize("value", [None, "", "false"])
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
    [
        ("false", "true", 1),
        (None, "true", 0),
        ("", "true", 0),
        ("true", "true", 0),
        ("false", None, 0),
    ],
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
    assert (code, config.with_name("github_output").read_text(encoding="utf-8")) == (1, "")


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


def test_the_budget_alert_is_sent_once_even_if_that_cannot_be_noted(
    world: World, inside: Inside, config: Path
) -> None:
    world.post(1, 2)
    raw = yaml.safe_load(config.read_text(encoding="utf-8"))
    raw["caps"] |= {"daily_llm_budget_usd": 0.01, "run_llm_budget_usd": 0.01}
    config.write_text(yaml.safe_dump(raw), encoding="utf-8")
    dear = Reply(body=message(rating(), model=TRIAGE, usage=(200_000, 200)))
    world.claude.reply(TRIAGE, dear)
    world.admin.execute(
        "CREATE FUNCTION refuse_note() RETURNS trigger LANGUAGE plpgsql AS"
        " $$ BEGIN RAISE EXCEPTION 'no'; END $$"
    )
    world.admin.execute(
        "CREATE TRIGGER refuse_note BEFORE INSERT ON audit_log FOR EACH ROW"
        " WHEN (NEW.event = 'budget_reached') EXECUTE FUNCTION refuse_note()"
    )
    try:
        code, printed = inside()
    finally:
        world.admin.execute("DROP FUNCTION refuse_note CASCADE")
    names = [event["event"] for event in events(printed)]
    assert (code, "not_remembered" in names) == (0, True)
    assert len(world.cards()) == 1


def test_two_days_without_a_draft_are_told_once(world: World, inside: Inside) -> None:
    world.post()
    assert (inside()[0], world.cards()) == (0, [])
    two_days_of_runs(world)
    assert [inside()[0] for _ in range(2)] == [0, 0]
    (alert,) = world.cards()
    assert alert["text"].startswith("No new draft for 48 hours")


def test_an_entry_that_cannot_be_read_is_logged_without_an_alert(
    world: World, inside: Inside
) -> None:
    world.api.success(SEARCH, {"projects": [{"id": "secret"}], "total_count": 1})
    code, printed = inside()
    assert (code, world.cards()) == (0, [])
    assert {"event": "entries_unreadable", "times": 1} in events(printed)
    assert "secret" not in printed


def test_a_missed_ping_is_no_failed_run(world: World, inside: Inside) -> None:
    world.post()
    code, printed = inside(FA_HEARTBEAT_URL="http://127.0.0.1:9/ping")
    assert (code, world.cards()) == (0, [])
    assert "heartbeat_missed" in [event["event"] for event in events(printed)]


def test_what_is_left_for_the_next_run_is_logged(world: World, inside: Inside) -> None:
    world.post(1, 2)
    world.claude.reply(TRIAGE, api_error(401, "authentication_error"))
    code, printed = inside()
    left = {"event": "left_for_next_run", "code": "llm:unavailable:http_404", "times": 2}
    assert (code, left in events(printed)) == (0, True)


def test_the_second_command_fails_when_the_owner_could_not_be_told(
    world: World, inside: Inside
) -> None:
    refused = TelegramReply(status=403, body={"ok": False, "error_code": 403})
    world.telegram.queue("sendMessage", refused)
    code, printed = inside("failed", FAILED_COMMAND="hourly")
    assert (code, events(printed)) == (1, [{"event": "alert_not_sent", "code": "api_403"}])


@pytest.mark.parametrize(
    ("command", "says"),
    [
        ("telegram_event", "A tap or message was not finished: run_died\n"),
        ("submit", "An approved bid may or may not have been sent: run_died\n"),
        ("send_cards", "The card of a new draft may be missing: run_died\n"),
    ],
)
def test_the_second_command_says_what_was_broken_off(
    world: World, inside: Inside, command: str, says: str
) -> None:
    assert inside("failed", FAILED_COMMAND=command)[0] == 0
    (alert,) = world.cards()
    assert alert["text"].startswith(says)
    assert alert["text"].endswith(f"Run: {RUN_LINK}")


@pytest.mark.parametrize("command", [None, "", "failed"])
def test_the_second_command_must_know_what_failed(
    world: World, inside: Inside, command: str | None
) -> None:
    code, printed = inside("failed", FAILED_COMMAND=command)
    assert (code, world.cards()) == (2, [])
    assert "FAILED_COMMAND" in printed


def test_an_alert_counts_as_sent_even_if_the_workflow_cannot_be_told(
    world: World, inside: Inside
) -> None:
    code, printed = inside("failed", FAILED_COMMAND="hourly", GITHUB_OUTPUT=".")
    assert (code, events(printed)) == (0, [{"event": "output_not_written"}])
    assert len(world.cards()) == 1


def test_a_killed_run_is_reported_by_the_second_command(world: World, config: Path) -> None:
    world.post(1)
    world.claude.reply(TRIAGE, Reply(body=message(rating(), model=TRIAGE), delay_s=6.0))
    process = world.start("hourly", config)
    deadline = time.monotonic() + 60
    while not world.claude.requests_for(TRIAGE):
        assert process.poll() is None
        assert time.monotonic() < deadline
        time.sleep(0.05)
    process.kill()
    process.communicate()
    assert config.with_name("github_output").read_text(encoding="utf-8") == ""
    assert world.cards() == []
    # Whatever else is missing or broken may be why the run died.
    broken = {"FA_DATABASE_URL": None, "FA_CONFIG": "missing.yaml"}
    done = world.command("failed", config, FAILED_COMMAND="hourly", **broken)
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
        ("AGENT_ENABLED", "True"),
        ("AGENT_ENABLED", "1"),
        ("DRY_RUN", "no"),
        ("SUBMIT_ENABLED", "TRUE"),
        ("GITHUB_OUTPUT", "."),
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


@pytest.mark.parametrize(
    ("error", "expected"),
    [(KeyboardInterrupt("secret"), "cancelled"), (RuntimeError("secret"), "command_failed")],
)
def test_what_ends_the_command_shows_as_a_code_and_no_traceback(
    capsys: pytest.CaptureFixture[str], error: BaseException, expected: str
) -> None:
    class Broken(dict[str, str]):
        def get(self, *_: object) -> NoReturn:
            raise error

    with logging_restored():
        try:
            code = main(["hourly"], Broken())
        except KeyboardInterrupt:  # It would end the whole test run.
            pytest.fail("the interrupt left the command")
    assert code == 1
    captured = capsys.readouterr()
    printed = captured.out + captured.err
    assert [event["event"] for event in events(printed)] == [expected]
    assert "secret" not in printed


def test_an_unknown_command_is_refused(world: World, inside: Inside) -> None:
    code, printed = inside("submit_everything")
    assert (code, printed.strip()) == (
        2,
        "usage: python -m freelancer_agent.runner {hourly,failed,telegram_event,submit,send_cards}",
    )
