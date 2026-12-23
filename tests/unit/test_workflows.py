"""The workflow files hand over every setting that the commands read. Nothing else would
notice a wrong name before the first scheduled run."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml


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
    commands = ("runner hourly", "runner failed")
    others = [one for one in hourly["steps"] if not one.get("run", "").endswith(commands)]
    assert len(others) == len(hourly["steps"]) - 2
    assert "secrets." not in str([hourly["env"], others])
    assert "--no-build" in step(hourly, "--no-build")["run"]


def test_every_job_installs_the_same_checked_uv() -> None:
    pins: set[tuple[str, str]] = set()
    for one in jobs("ci") + jobs("hourly"):
        (setup,) = [s["with"] for s in one["steps"] if "setup-uv@" in s.get("uses", "")]
        pins.add((setup["version"], setup["checksum"]))
    assert len(pins) == 1


def test_the_owner_can_still_be_told_after_the_run_was_killed() -> None:
    hourly = job("hourly")
    last = hourly["steps"][-1]
    assert last is step(hourly, "runner failed")
    assert last["if"] == "(failure() || cancelled()) && steps.run.outputs.alerted != 'true'"
    limits = [one["timeout-minutes"] for one in hourly["steps"] if "timeout-minutes" in one]
    assert sum(limits) < hourly["timeout-minutes"]
