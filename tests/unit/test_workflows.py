"""The workflow files hand over every setting that the commands read. Nothing else would
notice a wrong name before the first scheduled run."""

from __future__ import annotations

import os
import re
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


TELL = {"FA_OWNER_CHAT_ID", "FA_TELEGRAM_BOT_TOKEN"}
SWITCHES = {"AGENT_ENABLED", "SUBMIT_ENABLED", "DRY_RUN"}
JOB_TOKEN = {"FA_GITHUB_TOKEN": "${{ github.token }}"}
EVENT = "telegram-event"
LATER = "mcp-dispatch"
DIGEST = "digest"
# Every job that holds secrets: its workflow, its name, its command and its environment.
SECRET_JOBS = [
    ("hourly", "run", "hourly", "runner"),
    (EVENT, "decide", "telegram_event", "approver"),
    (EVENT, "submit", "submit", "runner"),
    (LATER, "submit", "submit", "runner"),
    (LATER, "send_cards", "send_cards", "runner"),
    (DIGEST, "digest", "digest", "runner"),
]
every_secret_job = pytest.mark.parametrize(
    ("workflow", "name", "command", "environment"), SECRET_JOBS, ids=str
)


def text_of(workflow: str) -> str:
    return Path(f".github/workflows/{workflow}.yml").read_text(encoding="utf-8")


def jobs(workflow: str) -> dict[str, dict[str, Any]]:
    return yaml.safe_load(text_of(workflow))["jobs"]


def step(of: dict[str, Any], command: str) -> dict[str, Any]:
    (found,) = [one for one in of["steps"] if one.get("run", "").endswith(f"runner {command}")]
    return found


def given(workflow: str, name: str, command: str) -> dict[str, str]:
    return jobs(workflow)[name]["env"] | step(jobs(workflow)[name], command)["env"]


def expected(secrets: set[str], variables: set[str], **others: str) -> dict[str, str]:
    return {
        **{name: f"${{{{ secrets.{name} }}}}" for name in secrets},
        **{name: f"${{{{ vars.{name} }}}}" for name in variables},
        "PYTHONPATH": "src",
        **others,
    }


def test_the_hourly_job_passes_every_setting_under_its_own_name() -> None:
    models = {"FA_ANTHROPIC_API_KEY", "FA_OPENAI_API_KEY", "FA_GEMINI_API_KEY"}
    secrets = TELL | models | {"FA_DATABASE_URL", "FA_FREELANCER_TOKEN", "FA_HEARTBEAT_URL"}
    assert given("hourly", "run", "hourly") == expected(secrets, SWITCHES, **JOB_TOKEN)


def test_the_decide_job_gets_nothing_that_could_place_a_bid() -> None:
    assert given(EVENT, "decide", "telegram_event") == expected(
        TELL | {"FA_DATABASE_URL"},
        SWITCHES | {"RELAY_ACTOR"},
        **JOB_TOKEN,
    )


def test_the_submit_job_gets_only_the_id_of_the_draft() -> None:
    assert given(EVENT, "submit", "submit") == expected(
        TELL | {"FA_DATABASE_URL", "FA_FREELANCER_TOKEN"},
        SWITCHES,
        DRAFT_ID="${{ needs.decide.outputs.draft_id }}",
    )
    outputs = jobs(EVENT)["decide"]["outputs"]
    assert outputs == {"draft_id": "${{ steps.run.outputs.draft_id }}"}


def test_the_cards_job_gets_nothing_that_could_place_a_bid() -> None:
    assert given(LATER, "send_cards", "send_cards") == expected(
        TELL | {"FA_DATABASE_URL"}, {"AGENT_ENABLED", "DRY_RUN"}
    )


def test_the_digest_job_gets_nothing_that_could_place_a_bid_or_ask_a_model() -> None:
    secrets = {*TELL, "FA_DATABASE_URL", "FA_FREELANCER_TOKEN"}
    assert given(DIGEST, "digest", "digest") == expected(secrets, {"AGENT_ENABLED"})


def test_the_digest_comes_right_before_the_first_hourly_run() -> None:
    (digest,) = yaml.safe_load(text_of(DIGEST))[True]["schedule"]
    (hourly,) = yaml.safe_load(text_of("hourly"))[True]["schedule"]
    minute, first = hourly["cron"].split()[0], hourly["cron"].split()[1].partition("-")[0]
    assert digest["cron"].split()[1] == first
    assert int(digest["cron"].split()[0]) < int(minute)
    assert digest["timezone"] == hourly["timezone"]


def test_the_event_is_put_nowhere_that_is_printed() -> None:
    """The log is public, and an expression inside a command would run what it says."""
    workflow = yaml.safe_load(text_of(EVENT))
    assert list(workflow[True]) == ["workflow_dispatch"]  # YAML reads the key "on" as true.
    assert list(workflow[True]["workflow_dispatch"]["inputs"]) == ["event"]
    assert "run-name" not in workflow
    # Every expression, since there are many ways to write one that holds the event.
    allowed = re.compile(
        r"\$\{\{ (?:(?:secrets|vars)\.[A-Z_]+|github\.token"
        r"|steps\.run\.outputs\.draft_id|needs\.decide\.outputs\.draft_id) \}\}"
    )
    assert "${{" not in allowed.sub("", str(workflow))
    for one in jobs(EVENT).values():
        assert all("${{" not in s.get("run", "") + s.get("name", "") for s in one["steps"])
        # A condition needs no such marks. Those of the jobs and of the last two steps are
        # compared word by word in other tests.
        assert not [s for s in one["steps"][:-2] if "if" in s]


def test_only_main_reaches_the_secrets_and_only_the_switch_starts_a_submit() -> None:
    conditions = [jobs(w)[name]["if"] for w, name, *_ in SECRET_JOBS]
    run, decide, submit, later, cards, digest = conditions
    main, on = "github.ref == 'refs/heads/main'", "vars.AGENT_ENABLED == 'true'"
    assert run == digest == f"{main} && {on}"
    assert later == f"{main} && {on} && inputs.task == 'submit'"
    assert cards == f"{main} && {on} && inputs.task == 'send_cards'"
    assert decide == main
    assert submit == f"!cancelled() && {main} && {on} && needs.decide.outputs.draft_id != ''"
    assert jobs(EVENT)["submit"]["needs"] == "decide"


def test_every_job_may_do_only_what_it_needs() -> None:
    for workflow in ("hourly", EVENT, LATER, DIGEST):
        assert yaml.safe_load(text_of(workflow))["permissions"] == {}
    read = {"contents": "read"}
    starts = read | {"actions": "write"}
    given = [jobs(workflow)[name]["permissions"] for workflow, name, *_ in SECRET_JOBS]
    assert given == [starts, starts, read, read, read, read]


def test_a_bid_that_waited_goes_out_exactly_like_one_that_did_not() -> None:
    at_once, later = jobs(EVENT)["submit"], jobs(LATER)["submit"]
    for only_there in ("needs", "if"):
        del at_once[only_there]
    del later["if"]
    assert later == yaml.safe_load(
        yaml.safe_dump(at_once).replace("needs.decide.outputs.draft_id", "inputs.draft_id")
    )


def test_no_event_of_the_owner_and_no_submit_is_ever_replaced_by_a_newer_one() -> None:
    assert "concurrency" not in yaml.safe_load(text_of(EVENT))
    assert "concurrency" not in jobs(EVENT)["decide"]
    assert jobs(EVENT)["submit"]["concurrency"] == {
        "group": "submit-${{ needs.decide.outputs.draft_id }}",
        "cancel-in-progress": False,
    }


def test_two_runs_never_draw_the_same_card() -> None:
    """Both would end the buttons of the other. One that still waits may be replaced."""
    assert jobs(LATER)["send_cards"]["concurrency"] == {
        "group": "cards",
        "cancel-in-progress": False,
    }


def test_a_submit_ends_long_before_its_draft_can_be_claimed_again() -> None:
    assert step(jobs(EVENT)["submit"], "submit")["timeout-minutes"] == 5


@every_secret_job
def test_no_secret_is_in_reach_of_what_installs_the_packages(
    workflow: str, name: str, command: str, environment: str
) -> None:
    one = jobs(workflow)[name]
    assert one["environment"] == environment
    assert [s.get("name") for s in one["steps"]] == [None, None, "Install", *USE_SECRETS]
    assert "secrets." not in str([one["env"], one["steps"][:3]])
    assert "--no-build" in one["steps"][2]["run"]
    assert one["steps"][3] is step(one, command)
    assert one["steps"][0]["with"] == {"persist-credentials": False}


def test_every_job_installs_the_same_checked_uv() -> None:
    pins: set[tuple[str, str]] = set()
    for one in [one for w in ("ci", "hourly", EVENT, LATER, DIGEST) for one in jobs(w).values()]:
        (setup,) = [s["with"] for s in one["steps"] if "setup-uv@" in s.get("uses", "")]
        pins.add((setup["version"], setup["checksum"]))
    assert len(pins) == 1


@every_secret_job
def test_the_owner_can_still_be_told_after_any_step_was_killed(
    workflow: str, name: str, command: str, environment: str
) -> None:
    one = jobs(workflow)[name]
    installed, bare = one["steps"][-2:]
    assert installed is step(one, "failed")
    # Nothing else: neither needs it, and no other test looks at these two steps.
    assert bare["env"] == {secret: f"${{{{ secrets.{secret} }}}}" for secret in TELL}
    assert installed["env"] == {"FAILED_COMMAND": command, **bare["env"]}
    assert "env" not in yaml.safe_load(text_of(workflow))  # Every step would inherit it.
    ended = "(failure() || cancelled()) && steps.install.outcome"
    assert installed["if"] == f"{ended} == 'success' && steps.run.outputs.alerted != 'true'"
    assert bare["if"] == f"{ended} != 'success'"
    assert [s.get("id") for s in one["steps"]] == [None, None, "install", "run", None, None]
    assert sum(s["timeout-minutes"] for s in one["steps"]) < one["timeout-minutes"]


@pytest.mark.parametrize("refused", [False, True])
@pytest.mark.parametrize(
    ("workflow", "name", "says"),
    [
        ("hourly", "run", "Hourly run failed: setup"),
        (EVENT, "decide", "Your tap or message was not carried out: setup. Please send it again."),
        (EVENT, "submit", "An approved bid was not sent yet: setup. It is tried again soon."),
        (
            LATER,
            "send_cards",
            "The card of a new draft may be missing: setup."
            " If the draft still waits, the next hourly run in your active hours sends it.",
        ),
        (DIGEST, "digest", "The daily summary could not be made: setup."),
    ],
    ids=["hourly", "decide", "submit", "send_cards", "digest"],
)
def test_a_failed_setup_is_told_with_nothing_but_curl(  # noqa: PLR0913, PLR0917
    telegram_stub: StubTelegram, tmp_path: Path, workflow: str, name: str, says: str, refused: bool
) -> None:
    script = jobs(workflow)[name]["steps"][-1]["run"]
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
    assert call.body == {"chat_id": 42, "text": f"{says}\nRun: {link}"}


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
    text = text_of("hourly")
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
