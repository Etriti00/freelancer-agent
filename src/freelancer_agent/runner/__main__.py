"""The commands of the scheduled jobs: ``python -m freelancer_agent.runner <command>``.

Everything is off unless it is switched on: without ``AGENT_ENABLED=true`` nothing runs,
and unless ``DRY_RUN=false`` the cards carry buttons that do nothing and no submit is
started. A switch with any other value than ``true`` or ``false`` is an error. The log
holds JSON lines of codes and numbers, since the log of a public repository is public.

Each command is one short process; its end releases the HTTP clients that have no
``close`` of their own.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, fields
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, cast

from freelancer_agent.config import (
    ConfigError,
    load_config,
    require_secret,
)
from freelancer_agent.domain.proposal_checks import AllowedLink
from freelancer_agent.freelancer.client import FreelancerClient
from freelancer_agent.llm.service import BASE_URLS, LLMService, build_role_models
from freelancer_agent.llm.types import Role
from freelancer_agent.pipeline.cards import CardsService
from freelancer_agent.runner.dispatch import API_BASE_URL as GITHUB_URL
from freelancer_agent.runner.dispatch import DispatchError, WorkflowDispatcher
from freelancer_agent.runner.heartbeat import Heartbeat
from freelancer_agent.runner.hourly import (
    OK,
    HourlyParts,
    error_code,
    gate_closed,
    note_told,
    once_a_day,
    run_hourly,
)
from freelancer_agent.runner.logs import configure_logging, log
from freelancer_agent.store.connection import connect
from freelancer_agent.store.repository import Repository, StoreError
from freelancer_agent.telegram.alerts import RunReport, run_alert
from freelancer_agent.telegram.client import API_BASE_URL as TELEGRAM_URL
from freelancer_agent.telegram.client import TelegramClient, TelegramError

_LOG: Final = logging.getLogger("freelancer_agent.runner")
SUCCESS: Final = 0
FAILURE: Final = 1
BAD_CONFIG: Final = 2
_LOCAL_URL: Final = re.compile(r"http://127\.0\.0\.1:[0-9]{1,5}(/[a-z0-9/._-]*)?")
_NUMBER: Final = re.compile(r"[0-9]{1,19}")


@dataclass(frozen=True, slots=True)
class Endpoints:
    """Where the services are. ``FA_LOCAL_ENDPOINTS`` replaces them in tests."""

    freelancer: str | None = None  # The one of the configured environment.
    telegram: str = TELEGRAM_URL
    github: str = GITHUB_URL
    anthropic: str = BASE_URLS["anthropic"]
    openai: str = BASE_URLS["openai"]
    gemini: str = BASE_URLS["gemini"]

    @classmethod
    def read(cls, value: str | None) -> Endpoints:
        """``value`` is a JSON object; only this very machine may be named, so the
        setting can never send a credential anywhere."""
        if not value:
            return cls()
        problem = "FA_LOCAL_ENDPOINTS must map known services to http://127.0.0.1:<port>"
        try:
            given = json.loads(value)
        except ValueError:
            given = None
        if not isinstance(given, dict):
            raise ConfigError(problem)
        known = {one.name for one in fields(cls)}
        urls: dict[str, str] = {}
        for name, url in cast("dict[str, object]", given).items():
            if name not in known or not isinstance(url, str) or not _LOCAL_URL.fullmatch(url):
                raise ConfigError(problem)
            urls[name] = url
        return cls(**urls)


@dataclass(frozen=True, slots=True)
class Contact:
    """What it takes to tell the owner something about this run."""

    owner_chat_id: int
    repository: str | None
    run_id: int | None
    run_url: str | None
    endpoints: Endpoints

    @classmethod
    def read(cls, env: Mapping[str, str]) -> Contact:
        chat = env.get("FA_OWNER_CHAT_ID", "")
        if not _NUMBER.fullmatch(chat):
            raise ConfigError("FA_OWNER_CHAT_ID must be the owner's Telegram user id")
        repository, run_id = env.get("GITHUB_REPOSITORY"), env.get("GITHUB_RUN_ID", "")
        known = repository is not None and _NUMBER.fullmatch(run_id) is not None
        return cls(
            owner_chat_id=int(chat),
            repository=repository,
            run_id=int(run_id) if known else None,
            run_url=f"https://github.com/{repository}/actions/runs/{run_id}" if known else None,
            endpoints=Endpoints.read(env.get("FA_LOCAL_ENDPOINTS")),
        )


def hourly(env: Mapping[str, str]) -> int:
    if not _switch(env, "AGENT_ENABLED", default=False):
        log(_LOG, "nothing_to_do", reason="agent_disabled")
        return SUCCESS
    contact = Contact.read(env)
    urls = contact.endpoints
    config = load_config(Path(env.get("FA_CONFIG") or "config/config.yaml"))
    dry_run = _switch(env, "DRY_RUN", default=True)
    submits_allowed = _switch(env, "SUBMIT_ENABLED", default=False) and not dry_run
    _check_output(env)
    telegram = _telegram(contact)
    heartbeat = _heartbeat(needed=not dry_run)
    start_submit = _submitter(contact) if submits_allowed else _submits_off
    roles = [role for role in Role if getattr(config.llm, role.value) is not None]
    models = build_role_models(
        config.llm,
        roles,
        base_urls={"anthropic": urls.anthropic, "openai": urls.openai, "gemini": urls.gemini},
    )
    database_url = require_secret("database_url")
    token = require_secret("freelancer_token")
    links = tuple(AllowedLink.parse(spec) for spec in config.profile.allowed_links)
    now = datetime.now(UTC)
    try:
        with (
            connect(database_url) as connection,
            FreelancerClient(urls.freelancer or config.api_base_url, token) as reader,
        ):
            repo = Repository(connection)
            reason = gate_closed(repo, config, now)
            if reason is not None:
                log(_LOG, "nothing_to_do", reason=reason)
                return SUCCESS
            budget = int(config.caps.daily_llm_budget_usd * 1_000_000)
            parts = HourlyParts(
                repo=repo,
                reader=reader,
                llm=LLMService(models, repo, daily_budget_usd_micros=budget),
                cards=CardsService(repo, telegram, links, dry_run=dry_run),
                start_submit=start_submit,
                config=config,
            )
            # Only made here and sent below: nothing after the sending may come back to
            # the handler and tell the owner a second time.
            report = run_hourly(
                parts,
                now=now,
                submits_allowed=submits_allowed,
                github_run_id=contact.run_id,
                run_url=contact.run_url,
            )
    except ConfigError:
        raise
    except Exception as error:  # before or after the run itself
        report = RunReport(outcome=f"start:{error_code(error)}", run_url=contact.run_url)

    def remember() -> None:
        with connect(database_url) as connection:
            note_told(Repository(connection), report, started=now)

    return _report(env, telegram, heartbeat, report, remember if once_a_day(report) else None)


def failed(env: Mapping[str, str]) -> int:
    """Tell the owner about a run that could not report itself: killed, or not set up.

    Reads no config file and no other secret, since those may be what is wrong.
    """
    contact = Contact.read(env)
    report = RunReport(outcome="run_died", run_url=contact.run_url)
    return SUCCESS if _send_alert(env, _telegram(contact), report) else FAILURE


def _switch(env: Mapping[str, str], name: str, *, default: bool) -> bool:
    """Taken literally: a misspelled "on" must not look like a quiet "off"."""
    value = env.get(name) or None  # GitHub passes a variable that is not set as empty.
    if value not in (None, "true", "false"):
        raise ConfigError(f"{name} must be true or false")
    return default if value is None else value == "true"


def _check_output(env: Mapping[str, str]) -> None:
    """Before anything is sent: without this file the owner would hear a failure twice."""
    if output := env.get("GITHUB_OUTPUT"):
        try:
            Path(output).open("a", encoding="utf-8").close()
        except OSError:
            raise ConfigError("GITHUB_OUTPUT must name a file that can be written") from None


def _telegram(contact: Contact) -> TelegramClient:
    token = require_secret("telegram_bot_token").get_secret_value()
    return TelegramClient(token, contact.owner_chat_id, base_url=contact.endpoints.telegram)


def _heartbeat(*, needed: bool) -> Heartbeat | None:
    try:
        url = require_secret("heartbeat_url")
    except ConfigError:
        if needed:
            raise
        return None
    return Heartbeat(url)


def _submits_off(_: str) -> str:
    return "submits_off"


def _submitter(contact: Contact) -> Callable[[str], str | None]:
    if contact.repository is None:
        raise ConfigError("GITHUB_REPOSITORY is needed to start submit runs")
    token = require_secret("github_token")
    dispatcher = WorkflowDispatcher(contact.repository, token, base_url=contact.endpoints.github)

    def start(draft_id: str) -> str | None:
        try:
            dispatcher.submit(draft_id)
        except DispatchError as error:
            return error.code
        return None

    return start


def _report(
    env: Mapping[str, str],
    telegram: TelegramClient,
    heartbeat: Heartbeat | None,
    report: RunReport,
    remember: Callable[[], None] | None,
) -> int:
    told = _send_alert(env, telegram, report)
    if told and remember is not None:
        try:
            remember()
        except StoreError as error:  # The owner hears it once more; nothing is lost.
            log(_LOG, "not_remembered", code=error_code(error))
    log(_LOG, "run_finished", outcome=report.outcome, github_run_id=env.get("GITHUB_RUN_ID"))
    for code, times in report.faults.items():
        log(_LOG, "left_for_next_run", code=code, times=times)
    if report.unreadable:
        log(_LOG, "entries_unreadable", times=report.unreadable)
    if report.outcome != OK or not told:
        return FAILURE
    missed = None if heartbeat is None else heartbeat.ping()
    if missed is not None:
        log(_LOG, "heartbeat_missed", code=missed)  # Its monitor will ask why it stopped.
    return SUCCESS


def _send_alert(env: Mapping[str, str], telegram: TelegramClient, report: RunReport) -> bool:
    """Whether the owner knows what they have to know."""
    alert = run_alert(report)
    if alert is None:
        return True
    try:
        telegram.send_card(alert)
    except TelegramError as error:
        log(_LOG, "alert_not_sent", code=error.code)
        return False
    if output := env.get("GITHUB_OUTPUT"):
        # So that the workflow does not send a second one.
        try:
            with Path(output).open("a", encoding="utf-8") as file:
                file.write("alerted=true\n")
        except OSError:  # Better told twice than not at all.
            log(_LOG, "output_not_written")
    return True


def _explain(text: str) -> None:
    """For whoever set it up wrong; names settings, never their values."""
    print(text, flush=True)


COMMANDS: Final[Mapping[str, Callable[[Mapping[str, str]], int]]] = {
    "hourly": hourly,
    "failed": failed,
}


def main(arguments: Sequence[str], env: Mapping[str, str]) -> int:
    configure_logging()
    if len(arguments) != 1 or arguments[0] not in COMMANDS:
        _explain(f"usage: python -m freelancer_agent.runner {{{','.join(COMMANDS)}}}")
        return BAD_CONFIG
    try:
        return COMMANDS[arguments[0]](env)
    except ConfigError as error:
        _explain(f"configuration: {error}")
        return BAD_CONFIG
    except KeyboardInterrupt:  # how GitHub cancels a run; the workflow tells the owner
        log(_LOG, "cancelled")
        return FAILURE
    except Exception as error:  # a traceback could quote a secret
        log(_LOG, "command_failed", code=error_code(error))
        return FAILURE


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:], os.environ))
