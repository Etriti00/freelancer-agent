"""One hourly run, from the gates to the report for the owner (spec 4.5).

It settles what earlier runs left open, looks for new projects, turns the best into
drafts and shows them to the owner. It never places a bid: an approved draft gets a
submit run of its own (ADR 0007). Each step commits its work before the next begins,
so a run that dies anywhere leaves nothing half done for the next one.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Final, Protocol

from freelancer_agent.config import AppConfig
from freelancer_agent.domain.schedule import local_day_start, within_active_hours
from freelancer_agent.domain.selection import BidBudget, drafting_slots
from freelancer_agent.freelancer.client import FreelancerApiError
from freelancer_agent.llm.service import LLMService
from freelancer_agent.pipeline.cards import CardOutcome, CardResult, CardSender, CardsService
from freelancer_agent.pipeline.discover import (
    AllowanceUnknownError,
    BidAllowance,
    DiscoveryReader,
    SystemicFaultError,
    bid_allowance,
    discover,
)
from freelancer_agent.pipeline.propose import Proposer, ProposeReader
from freelancer_agent.pipeline.reconcile import Reconciler, ReconcileReader
from freelancer_agent.store.repository import Repository, RunKind, RunSummary, StoreError
from freelancer_agent.telegram.alerts import RunReport
from freelancer_agent.telegram.render import Card

OK: Final = "ok"
FAILED: Final = "failed"
TEST_NOTICE: Final = "TEST RUN: these buttons do nothing"
_TEST_BUTTON: Final = "test"
_BUDGET_REACHED: Final = "budget_reached"
_TOKEN_REFUSED: Final = frozenset({"401", "403"})
_NOT_SHOWN: Final = frozenset(
    {CardResult.SEND_FAILED, CardResult.SEND_UNKNOWN, CardResult.STORE_FAILED}
)
_PACKAGE: Final = Path(__file__).parents[1]


class HourlyReader(DiscoveryReader, ReconcileReader, ProposeReader, Protocol):
    """What the run reads from Freelancer. There is no way to write."""


class InertSender:
    """Sends cards whose buttons decide nothing, for a dry run.

    The approval tokens stay in the process: the message says that it is a test and
    every button carries the same meaningless data.
    """

    def __init__(self, sender: CardSender) -> None:
        self._sender = sender

    @property
    def owner_chat_id(self) -> int:
        return self._sender.owner_chat_id

    def send_card(self, card: Card) -> int:
        return self._sender.send_card(_inert(card))

    def edit_card(self, message_id: int, card: Card) -> None:
        self._sender.edit_card(message_id, _inert(card))


def _inert(card: Card) -> Card:
    buttons = tuple(tuple((label, _TEST_BUTTON) for label, _ in row) for row in card.buttons)
    return replace(card, text=f"{TEST_NOTICE}\n{card.text}", buttons=buttons)


@dataclass(frozen=True, slots=True)
class HourlyParts:
    repo: Repository
    reader: HourlyReader
    llm: LLMService
    cards: CardsService
    # Starts one submit run; None when it was started, else a short code.
    start_submit: Callable[[str], str | None]
    config: AppConfig


@dataclass(slots=True)
class _Progress:
    """What the run has done so far, kept outside the steps so a failure can tell it."""

    stage: str = "reconcile"
    seen: int = 0
    triaged: int = 0
    created: int = 0
    capped: bool = False
    budget_reached: bool = False
    allowance_unknown: bool = False
    token_refused: bool = False
    unconfirmed: list[int] = field(default_factory=list[int])
    faults: Counter[str] = field(default_factory=Counter[str])


def gate_closed(repo: Repository, config: AppConfig, now: datetime) -> str | None:
    """Why the run must not start now, or None."""
    if repo.runtime_state().paused:
        return "paused"
    if not within_active_hours(now, config):
        return "outside_active_hours"
    return None


def run_hourly(
    parts: HourlyParts,
    *,
    now: datetime,
    submits_allowed: bool,
    github_run_id: int | None = None,
    run_url: str | None = None,
) -> RunReport:
    """Do one run and record it. A failure is reported, never raised.

    Only an error that left the database unable to record the run can leave its row
    unfinished; the report still says what happened.
    """
    repo = parts.repo
    day_start = local_day_start(now, parts.config)
    progress = _Progress()
    error: str | None = None
    run_id: str | None = None
    cost = 0
    try:
        run_id = repo.start_run(RunKind.HOURLY, github_run_id)
        spent_before = repo.llm_cost_since(day_start)
        try:
            _steps(parts, progress, now, day_start, submits_allowed=submits_allowed)
        except Exception as failure:  # the run's outer boundary
            error = f"{progress.stage}:{_code(failure, progress)}"
        cost = repo.llm_cost_since(day_start) - spent_before
    except StoreError as failure:
        # The first failure is the cause; a lost connection also fails what follows.
        error = error or f"{progress.stage}:{_code(failure, progress)}"
    if run_id is not None:
        summary = RunSummary(
            outcome=OK if error is None else FAILED,
            capped=progress.capped,
            projects_seen=progress.seen,
            projects_triaged=progress.triaged,
            drafts_created=progress.created,
            llm_cost_usd_micros=cost,
            error=error,
        )
        try:
            repo.finish_run(run_id, summary)
        except StoreError as failure:
            error = error or f"finish:{_code(failure, progress)}"
    return RunReport(
        outcome=error or OK,
        run_url=run_url,
        unconfirmed_projects=tuple(progress.unconfirmed),
        faults=progress.faults,
        token_refused=progress.token_refused,
        capped=progress.capped,
        budget_reached=progress.budget_reached,
        allowance_unknown=progress.allowance_unknown,
    )


def _steps(
    parts: HourlyParts,
    progress: _Progress,
    now: datetime,
    day_start: datetime,
    *,
    submits_allowed: bool,
) -> None:
    repo, config = parts.repo, parts.config
    reconciler = Reconciler(repo, parts.reader, parts.cards, parts.start_submit, config)
    settled = reconciler.run(submits_allowed=submits_allowed)
    progress.unconfirmed = settled.unconfirmed
    progress.faults.update(settled.faults)
    _note_cards(progress, settled.cards)

    progress.stage = "allowance"
    allowance = _allowance(parts, progress, now)

    progress.stage = "discover"
    found = discover(parts.reader, repo, config, allowance.already_bid, now)
    progress.seen, progress.capped = found.seen, found.capped
    progress.faults.update(found.faults)
    if found.watermark is not None:
        # Safe before drafting: every candidate is stored, and what stays undecided
        # is found there again.
        repo.advance_watermark(found.watermark)

    progress.stage = "draft"
    budget = BidBudget(
        remaining_bids=allowance.remaining,
        drafts_pending=repo.drafts_pending(),
        drafted_today=repo.drafts_created_since(day_start),
    )
    proposed = Proposer(repo, parts.reader, parts.llm, config).run(
        found.candidates,
        allowance.already_bid,
        slots=drafting_slots(budget, config.caps),
        now=now,
    )
    progress.triaged, progress.created = proposed.triaged, len(proposed.created)
    if proposed.budget_reached and not repo.recorded_since(_BUDGET_REACHED, day_start):
        # Told once a day, not every hour until midnight.
        progress.budget_reached = True
        repo.record_audit(_BUDGET_REACHED)
    progress.faults.update(proposed.faults)

    progress.stage = "cards"
    if proposed.created:
        _note_cards(progress, parts.cards.show_pending())


def _allowance(parts: HourlyParts, progress: _Progress, now: datetime) -> BidAllowance:
    """The bids left, or none when they cannot be read: then nothing is drafted."""
    try:
        return bid_allowance(parts.reader, parts.config, now)
    except AllowanceUnknownError:
        pass
    except FreelancerApiError as error:
        if error.code in _TOKEN_REFUSED:
            raise
        progress.faults[f"allowance:{error.code}"] += 1
    progress.allowance_unknown = True
    return BidAllowance(0, frozenset())


def _note_cards(progress: _Progress, outcomes: Iterable[CardOutcome]) -> None:
    for outcome in outcomes:
        if outcome.result in _NOT_SHOWN:
            progress.faults[f"card:{outcome.result}:{outcome.detail or 'unknown'}"] += 1
        if outcome.notice_error is not None:
            progress.faults[f"notice:{outcome.notice_error}"] += 1


def _code(error: Exception, progress: _Progress) -> str:
    if isinstance(error, FreelancerApiError) and error.code in _TOKEN_REFUSED:
        progress.token_refused = True
    return error_code(error)


def error_code(error: Exception) -> str:
    """What failed, as a code. An unexpected error shows where, never what it says."""
    if isinstance(error, FreelancerApiError):
        return f"freelancer:{error.code}"
    if isinstance(error, StoreError):
        return f"store:{error.sqlstate or 'connection'}"
    if isinstance(error, SystemicFaultError):
        return "most_projects_refused"
    return f"{type(error).__name__}:{_place(error)}"[:90]


def _place(error: Exception) -> str:
    """The innermost line of this package the error passed through."""
    place = "unknown"
    trace = error.__traceback__
    while trace is not None:
        path = Path(trace.tb_frame.f_code.co_filename)
        if path.is_relative_to(_PACKAGE):
            place = f"{path.stem}:{trace.tb_lineno}"
        trace = trace.tb_next
    return place
