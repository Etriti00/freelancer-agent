"""The workflow files hand over every setting that the commands read. Nothing else would
notice a wrong name before the first scheduled run."""

from __future__ import annotations

import os
import shutil
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
import yaml

from freelancer_agent.config import load_config
from freelancer_agent.domain.schedule import within_active_hours
from freelancer_agent.telegram.client import API_BASE_URL as TELEGRAM_URL
from tests.fixtures.telegram_stub import BOT_TOKEN, StubTelegram, api_error, telegram_stub

__all__ = ["telegram_stub"]

USE_SECRETS = ("Run", "Tell the owner", "Tell the owner without the package")


def jobs(workflow: str) -> list[dict[str, Any]]:
    text = Path(f".github/workflows/{workflow}.yml").read_text(encoding="utf-8")
    return list(yaml.safe_load(text)["jobs"].values())


def job(workflow: str) -> dict[str, Any]:
    (only,) = jobs(workflow)
    return only


def step(of: dict[str, Any], command: str) -> dict[str, Any]:
    (found,) = [one for one in of["steps"] if one.get("run", "").endswith(command)]
    return found


def test_the_hourly_job_passes_every_setting_under_its_own_name() -> None:
    hourly = job("hourly")
    given = hourly["env"] | step(hourly, "runner hourly")["env"]
    secrets = (
        "FA_OWNER_CHAT_ID",
        "FA_TELEGRAM_BOT_TOKEN",
        "FA_DATABASE_URL",
        "FA_FREELANCER_TOKEN",
        "FA_ANTHROPIC_API_KEY",
        "FA_OPENAI_API_KEY",
        "FA_GEMINI_API_KEY",
        "FA_HEARTBEAT_URL",
    )
    variables = ("AGENT_ENABLED", "SUBMIT_ENABLED", "DRY_RUN")
    assert given == {
        **{name: f"${{{{ secrets.{name} }}}}" for name in secrets},
        **{name: f"${{{{ vars.{name} }}}}" for name in variables},
        "FA_GITHUB_TOKEN": "${{ github.token }}",
        "PYTHONPATH": "src",
    }
    told = hourly["env"] | step(hourly, "runner failed")["env"]
    assert {"FA_OWNER_CHAT_ID", "FA_TELEGRAM_BOT_TOKEN"} <= told.keys()


def test_no_secret_is_in_reach_of_what_installs_the_packages() -> None:
    hourly = job("hourly")
    names = [one.get("name") for one in hourly["steps"]]
    assert names == [None, None, "Install", *USE_SECRETS]
    assert "secrets." not in str([hourly["env"], hourly["steps"][:3]])
    assert "--no-build" in hourly["steps"][2]["run"]


def test_every_job_installs_the_same_checked_uv() -> None:
    pins: set[tuple[str, str]] = set()
    for one in jobs("ci") + jobs("hourly"):
        (setup,) = [s["with"] for s in one["steps"] if "setup-uv@" in s.get("uses", "")]
        pins.add((setup["version"], setup["checksum"]))
    assert len(pins) == 1


def test_the_owner_can_still_be_told_after_any_step_was_killed() -> None:
    hourly = job("hourly")
    installed, bare = hourly["steps"][-2:]
    assert installed is step(hourly, "runner failed")
    ended = "(failure() || cancelled()) && steps.install.outcome"
    assert installed["if"] == f"{ended} == 'success' && steps.run.outputs.alerted != 'true'"
    assert bare["if"] == f"{ended} != 'success'"
    assert [one.get("id") for one in hourly["steps"]] == [None, None, "install", "run", None, None]
    assert sum(one["timeout-minutes"] for one in hourly["steps"]) < hourly["timeout-minutes"]


@pytest.mark.parametrize("refused", [False, True])
def test_a_failed_setup_is_told_with_nothing_but_curl(
    telegram_stub: StubTelegram, tmp_path: Path, refused: bool
) -> None:
    script = job("hourly")["steps"][-1]["run"]
    assert script.count(TELEGRAM_URL) == 1
    if refused:
        telegram_stub.queue("sendMessage", api_error(403, "Forbidden"))
    file = tmp_path / "step.sh"  # GitHub runs a step from a file, too.
    file.write_text(script.replace(TELEGRAM_URL, telegram_stub.base_url), newline="\n")
    done = subprocess.run(  # noqa: S603
        [bash(), "-e", file.as_posix()],
        env={
            **os.environ,
            "FA_OWNER_CHAT_ID": "42",
            "FA_TELEGRAM_BOT_TOKEN": BOT_TOKEN,
            "GITHUB_SERVER_URL": "https://github.com",
            "GITHUB_REPOSITORY": "owner/repo",
            "GITHUB_RUN_ID": "77",
        },
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert (done.returncode != 0) == refused
    assert BOT_TOKEN not in done.stdout + done.stderr
    (call,) = telegram_stub.calls
    assert call.path == f"/bot{BOT_TOKEN}/sendMessage"
    link = "https://github.com/owner/repo/actions/runs/77"
    assert call.body == {"chat_id": 42, "text": f"Hourly run failed: setup\nRun: {link}"}


def bash() -> str:
    """The shell of the workflow; on Windows the one of Git, since the first in the path
    can be the one of the Linux subsystem."""
    git = shutil.which("git")
    if os.name == "nt" and git is not None:
        return str(Path(git).parents[1] / "bin" / "bash.exe")
    return "bash"


def test_the_schedule_starts_a_run_in_every_active_hour() -> None:
    """Compared on the owner's clock, so the change to summer time makes no difference."""
    config = load_config(Path("config/config.yaml"))
    text = Path(".github/workflows/hourly.yml").read_text(encoding="utf-8")
    # YAML reads the key "on" as true.
    ((schedule,),) = [
        value["schedule"] for key, value in yaml.safe_load(text).items() if key is True
    ]
    minute, hours, *days = schedule["cron"].split(" ")
    first, last = (int(hour) for hour in hours.split("-"))
    assert (schedule["timezone"], days) == (config.timezone, ["*", "*", "*"])
    zone = ZoneInfo(config.timezone)
    active = [
        hour
        for hour in range(24)
        if within_active_hours(datetime(2026, 7, 1, hour, int(minute), tzinfo=zone), config)
    ]
    assert list(range(first, last + 1)) == active
