"""The commands of the scheduled jobs: ``python -m freelancer_agent.runner <command>``.

Everything is off unless it is switched on: without ``AGENT_ENABLED=true`` nothing runs,
and unless ``DRY_RUN=false`` the cards carry buttons that do nothing and no submit is
started. A switch with any other value than ``true`` or ``false`` is an error. The log
holds JSON lines of codes and numbers, since the log of a public repository is public.

``telegram_event`` carries out what the owner tapped or typed. It works with every
switch off, so that no decision is lost, but it starts no submit then.

``submit`` places the bid of one approved draft, and only with every switch on.

``send_cards`` shows the owner the drafts that have no working card yet, for example one
made on the owner's computer, which cannot reach Telegram itself.

``digest`` sends the summary of the day, also while the agent is paused.

Each command is one short process; its end releases the HTTP clients that have no
``close`` of their own.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, fields, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final, cast
from zoneinfo import ZoneInfo

from freelancer_agent.config import (
    ConfigError,
    load_config,
    require_secret,
)
from freelancer_agent.dispatch import API_BASE_URL as GITHUB_URL
from freelancer_agent.dispatch import DRAFT_ID_PATTERN, DispatchError, WorkflowDispatcher
from freelancer_agent.domain.proposal_checks import AllowedLink
from freelancer_agent.domain.schedule import local_day_start
from freelancer_agent.freelancer.bids import BidSender
from freelancer_agent.freelancer.client import FreelancerClient
from freelancer_agent.llm.service import BASE_URLS, LLMService, build_role_models
from freelancer_agent.llm.types import Role
from freelancer_agent.pipeline.cards import CardOutcome, CardsService
from freelancer_agent.pipeline.decide import Decided, Decider
from freelancer_agent.pipeline.discover import bid_allowance
from freelancer_agent.pipeline.submit import Submitted, Submitter, submit_news
from freelancer_agent.runner.heartbeat import Heartbeat
from freelancer_agent.runner.hourly import (
    OK,
    HourlyParts,
    card_faults,
    error_code,
    gate_closed,
    note_told,
    once_a_day,
    run_hourly,
)
from freelancer_agent.runner.logs import configure_logging, log
from freelancer_agent.store.connection import connect
from freelancer_agent.store.decisions import DecisionRepository
from freelancer_agent.store.digest import DigestRepository
from freelancer_agent.store.repository import Repository, StoreError
from freelancer_agent.store.submits import SubmitRepository
from freelancer_agent.telegram.alerts import (
    ACTOR,
    RunReport,
    cards_failed_alert,
    digest_failed_alert,
    event_alert,
    no_such_submit_alert,
    rejected_actor_alert,
    run_alert,
    submit_alert,
    submit_failed_alert,
)
from freelancer_agent.telegram.client import API_BASE_URL as TELEGRAM_URL
from freelancer_agent.telegram.client import TelegramClient, TelegramError
from freelancer_agent.telegram.digest import render_digest
from freelancer_agent.telegram.event import EventError, raw_token, read_event
from freelancer_agent.telegram.render import Card

_LOG: Final = logging.getLogger("freelancer_agent.runner")
SUCCESS: Final = 0
FAILURE: Final = 1
BAD_CONFIG: Final = 2
# Of a private repository on the free plan, per month.
MINUTES_INCLUDED: Final = 2000
_DIGEST_DELAY: Final = timedelta(hours=6)
_DIED: Final = "run_died"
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

    ``FAILED_COMMAND`` says which one it was. Reads no config file and no other secret,
    since those may be what is wrong.
    """
    contact = Contact.read(env)
    match env.get("FAILED_COMMAND"):
        case "hourly":
            alert = run_alert(RunReport(outcome=_DIED, run_url=contact.run_url))
        case "telegram_event":
            alert = event_alert(_DIED, contact.run_url)
        case "submit":
            alert = submit_failed_alert(_DIED, contact.run_url)
        case "send_cards":
            alert = cards_failed_alert([_DIED], contact.run_url)
        case "digest":
            alert = digest_failed_alert(_DIED, contact.run_url)
        case _:
            raise ConfigError("FAILED_COMMAND must name the command that failed")
    return SUCCESS if alert is None or _send(env, _telegram(contact), alert) else FAILURE


def telegram_event(env: Mapping[str, str]) -> int:
    """Carry out the one Telegram event the Worker started this run for."""
    contact = Contact.read(env)
    if contact.run_id is None:
        raise ConfigError("GITHUB_REPOSITORY and GITHUB_RUN_ID are needed")
    relay = env.get("RELAY_ACTOR", "")
    if not ACTOR.fullmatch(relay):
        raise ConfigError("RELAY_ACTOR must be the GitHub login of the Worker's identity")
    # The laptop's token acts as the owner, and every workflow has the other identity.
    owner = (contact.repository or "").partition("/")[0]
    if relay.lower() in {owner.lower(), "github-actions[bot]"}:
        raise ConfigError("RELAY_ACTOR must be an identity that only the Worker has")
    # A run started again keeps its first actor; only the second name tells who did that.
    for name in ("GITHUB_ACTOR", "GITHUB_TRIGGERING_ACTOR"):
        actor = env.get(name, "")
        if actor != relay:
            return _reject_actor(env, contact, name, actor)
    _check_output(env)
    submits_allowed = (
        _switch(env, "AGENT_ENABLED", default=False)
        and _switch(env, "SUBMIT_ENABLED", default=False)
        and not _switch(env, "DRY_RUN", default=True)
    )
    telegram = _telegram(contact)
    start_submit = _submitter(contact) if submits_allowed else None
    try:
        done = _decide(env, contact, telegram, contact.run_id, start_submit)
    except ConfigError:
        raise
    except Exception as error:
        code = f"event:{error.code}" if isinstance(error, EventError) else error_code(error)
        done = Decided("not_finished", faults=(code,))
    if done.approved_draft is not None and submits_allowed:
        _output(env, f"draft_id={done.approved_draft}")
    log(_LOG, "event_finished", outcome=done.outcome, github_run_id=contact.run_id)
    if done.card_problem is not None:
        log(_LOG, "card_not_updated", code=done.card_problem)
    for code in done.faults:
        log(_LOG, "event_fault", code=code)
        _send(env, telegram, event_alert(code, contact.run_url))
    return FAILURE if done.faults else SUCCESS


def _decide(
    env: Mapping[str, str],
    contact: Contact,
    telegram: TelegramClient,
    run_id: int,
    start_submit: Callable[[str], str | None] | None,
) -> Decided:
    sent = _sent_event(env)
    token = raw_token(sent)
    if token is not None:
        # Nothing prints it. Should that ever change, GitHub shows *** instead.
        print(f"::add-mask::{token}", flush=True)
    event = read_event(sent, contact.owner_chat_id)
    config = load_config(Path(env.get("FA_CONFIG") or "config/config.yaml"))
    links = tuple(AllowedLink.parse(spec) for spec in config.profile.allowed_links)
    with connect(require_secret("database_url")) as connection:
        repo = DecisionRepository(connection)
        return Decider(
            repo,
            CardsService(repo, telegram, links),
            telegram,
            links=links,
            draft_ttl=timedelta(hours=config.caps.draft_ttl_hours),
            github_run_id=run_id,
            start_submit=start_submit,
        ).handle(event)


def submit(env: Mapping[str, str]) -> int:
    """Place the bid of one approved draft, at most once.

    Anybody who can start the workflow may ask for it: only the owner's tap makes a draft
    approved, and one approval is good for one bid.
    """
    draft_id = env.get("DRAFT_ID", "")
    if not DRAFT_ID_PATTERN.fullmatch(draft_id):
        # Otherwise the workflow would say that a bid may or may not have been sent.
        contact = Contact.read(env)
        _send(env, _telegram(contact), no_such_submit_alert(contact.run_url))
        raise ConfigError("DRAFT_ID must be a lowercase UUID with dashes")
    if not _switch(env, "AGENT_ENABLED", default=False):
        log(_LOG, "nothing_to_do", reason="agent_disabled")
        return SUCCESS
    if not _switch(env, "SUBMIT_ENABLED", default=False) or _switch(env, "DRY_RUN", default=True):
        log(_LOG, "nothing_to_do", reason="submits_off")
        return SUCCESS
    contact = Contact.read(env)
    _check_output(env)
    telegram = _telegram(contact)
    try:
        done = _submit(env, contact, telegram, draft_id)
    except ConfigError:
        raise
    except Exception as error:
        code = error_code(error)
        log(_LOG, "submit_finished", outcome="broken_off", github_run_id=contact.run_id)
        log(_LOG, "submit_fault", code=code)
        _send(env, telegram, submit_failed_alert(code, contact.run_url))
        return FAILURE
    log(_LOG, "submit_finished", outcome=done.outcome.value, github_run_id=contact.run_id)
    for code in done.faults:
        log(_LOG, "submit_fault", code=code)
    if done.card_problem is not None:
        log(_LOG, "card_not_updated", code=done.card_problem)
    news = submit_news(done)
    if done.project_id is None or news is None:
        return SUCCESS
    alert = submit_alert(done.project_id, news, contact.run_url, answer=done.answer)
    told = _send(env, telegram, alert)
    return SUCCESS if told and not done.not_saved else FAILURE


def _submit(
    env: Mapping[str, str], contact: Contact, telegram: TelegramClient, draft_id: str
) -> Submitted:
    config = load_config(Path(env.get("FA_CONFIG") or "config/config.yaml"))
    links = tuple(AllowedLink.parse(spec) for spec in config.profile.allowed_links)
    database_url = require_secret("database_url")
    token = require_secret("freelancer_token")
    url = contact.endpoints.freelancer or config.api_base_url
    with connect(database_url) as connection, FreelancerClient(url, token) as reader:
        repo = SubmitRepository(connection)
        return Submitter(
            repo,
            reader,
            BidSender(url, token),
            CardsService(repo, telegram, links),
            config,
            clock=lambda: datetime.now(UTC),
        ).submit(draft_id)


def send_cards(env: Mapping[str, str]) -> int:
    """Send the cards that are missing now, and not only with the next hourly run.

    Anybody who can start the workflow may ask for it: a card that works already is left
    alone, and what is shown comes from the database alone. The active hours do not count,
    since the owner is there and has just asked for a draft.
    """
    if not _switch(env, "AGENT_ENABLED", default=False):
        log(_LOG, "nothing_to_do", reason="agent_disabled")
        return SUCCESS
    contact = Contact.read(env)
    dry_run = _switch(env, "DRY_RUN", default=True)
    _check_output(env)
    telegram = _telegram(contact)
    config = load_config(Path(env.get("FA_CONFIG") or "config/config.yaml"))
    links = tuple(AllowedLink.parse(spec) for spec in config.profile.allowed_links)
    done: list[CardOutcome] = []
    faults: Counter[str] = Counter()
    try:
        with connect(require_secret("database_url")) as connection:
            repo = Repository(connection)
            if repo.runtime_state().paused:
                log(_LOG, "nothing_to_do", reason="paused")
                return SUCCESS
            CardsService(repo, telegram, links, dry_run=dry_run).show_pending(done=done)
    except ConfigError:
        raise
    except Exception as error:
        faults[error_code(error)] += 1
    else:
        log(_LOG, "cards_finished", times=len(done))
    faults.update(card_faults(done))
    for code, times in faults.items():
        log(_LOG, "left_for_next_run", code=code, times=times)
    if not faults:
        return SUCCESS
    # One message is enough: the log has the other codes.
    _send(env, telegram, cards_failed_alert(faults, contact.run_url))
    return FAILURE


def digest(env: Mapping[str, str]) -> int:
    """Tell the owner what happened today. Changes nothing."""
    if not _switch(env, "AGENT_ENABLED", default=False):
        log(_LOG, "nothing_to_do", reason="agent_disabled")
        return SUCCESS
    contact = Contact.read(env)
    _check_output(env)
    telegram = _telegram(contact)
    config = load_config(Path(env.get("FA_CONFIG") or "config/config.yaml"))
    now = datetime.now(UTC)
    # GitHub can start a run hours late, and it is still about the day that ended.
    since = local_day_start(now - _DIGEST_DELAY, config)
    day = since.astimezone(ZoneInfo(config.timezone)).date()
    with connect(require_secret("database_url")) as connection:
        repo = DigestRepository(connection)
        figures = repo.day_figures(day, since, minutes_included=MINUTES_INCLUDED)
        if repo.drafts_created_since(since) >= config.caps.max_drafts_per_day:
            figures = replace(figures, limits_reached=("drafts_per_day", *figures.limits_reached))
    url = contact.endpoints.freelancer or config.api_base_url
    try:
        with FreelancerClient(url, require_secret("freelancer_token")) as reader:
            left = bid_allowance(reader, config, now).remaining
        figures = replace(figures, bids_remaining=left)
    except ConfigError:
        raise
    except Exception as error:  # The rest is still worth telling.
        log(_LOG, "bids_left_unknown", code=error_code(error))
    told = _send(env, telegram, render_digest(figures))
    log(_LOG, "digest_finished", github_run_id=contact.run_id)
    return SUCCESS if told else FAILURE


def _sent_event(env: Mapping[str, str]) -> str:
    """The input of the workflow, from the file GitHub writes for each run. As a variable
    it would be printed in the log, which anybody can read."""
    try:
        run = json.loads(Path(env.get("GITHUB_EVENT_PATH", "")).read_text(encoding="utf-8"))
        event = run["inputs"]["event"]
    except (OSError, ValueError, KeyError, TypeError):
        event = None
    if not isinstance(event, str):
        raise EventError("missing")
    return event


def _reject_actor(env: Mapping[str, str], contact: Contact, name: str, actor: str) -> int:
    """Whoever holds some token of this repository can start the workflow, but only the
    Worker may (spec section 8). Nothing of the event is read."""
    log(_LOG, "rejected_actor", github_run_id=contact.run_id)
    # The owner first: without the database there would be neither.
    _send(env, _telegram(contact), rejected_actor_alert(actor, contact.run_url))
    with connect(require_secret("database_url")) as connection:
        # Whoever holds a token can delete the run, but not this entry.
        details: dict[str, object] = {"github_run_id": contact.run_id, "checked": name}
        if ACTOR.fullmatch(actor):
            login = actor.removesuffix("[bot]")
            details |= {"login": login, "is_app": login != actor}
        Repository(connection).record_audit("rejected_actor", details=details)
    return FAILURE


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
    return True if alert is None else _send(env, telegram, alert)


def _send(env: Mapping[str, str], telegram: TelegramClient, alert: Card) -> bool:
    try:
        telegram.send_card(alert)
    except TelegramError as error:
        log(_LOG, "alert_not_sent", code=error.code)
        return False
    # So that the workflow does not send a second one. Better told twice than not at all.
    _output(env, "alerted=true")
    return True


def _output(env: Mapping[str, str], line: str) -> None:
    """Something for a later step or job of the workflow."""
    if output := env.get("GITHUB_OUTPUT"):
        try:
            with Path(output).open("a", encoding="utf-8") as file:
                file.write(f"{line}\n")
        except OSError:
            log(_LOG, "output_not_written")


def _explain(text: str) -> None:
    """For whoever set it up wrong; names settings, never their values."""
    print(text, flush=True)


COMMANDS: Final[Mapping[str, Callable[[Mapping[str, str]], int]]] = {
    "hourly": hourly,
    "failed": failed,
    "telegram_event": telegram_event,
    "submit": submit,
    "send_cards": send_cards,
    "digest": digest,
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
