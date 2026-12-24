"""One hourly run, from the gates to the report for the owner (spec 4.5).

It settles what earlier runs left open, looks for new projects, turns the best into
drafts and shows them to the owner. It never places a bid: an approved draft gets a
submit run of its own (ADR 0007). Each step commits its work before the next begins,
so a run that dies anywhere leaves nothing half done for the next one.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Final, Protocol

from freelancer_agent.config import AppConfig
from freelancer_agent.domain.schedule import budget_day_start, local_day_start, within_active_hours
from freelancer_agent.domain.selection import BidBudget, drafting_slots
from freelancer_agent.freelancer.client import TOKEN_REFUSED, FreelancerApiError
from freelancer_agent.llm.service import LLMService
from freelancer_agent.pipeline.cards import CardOutcome, CardResult, CardsService
from freelancer_agent.pipeline.discover import (
    AllowanceUnknownError,
    BidAllowance,
    DiscoveryReader,
    SystemicFaultError,
    bid_allowance,
    discover,
)
from freelancer_agent.pipeline.propose import Proposer, ProposeReader
from freelancer_agent.pipeline.reconcile import Reconciled, Reconciler, ReconcileReader
from freelancer_agent.pipeline.settle import Proposed
from freelancer_agent.store.repository import Repository, RunKind, RunSummary, StoreError
from freelancer_agent.telegram.alerts import RunReport

OK: Final = "ok"
FAILED: Final = "failed"
_BUDGET_REACHED: Final = "budget_reached"
_NO_DRAFTS: Final = "no_drafts"
_NOT_ALLOWED: Final = "drafting_not_allowed"
# Good runs that never find anything can mean that the search itself went stale.
STALLED_AFTER: Final = timedelta(hours=48)
_NOT_SHOWN: Final = frozenset(
    {
        CardResult.SEND_FAILED,
        CardResult.SEND_UNKNOWN,
        CardResult.STORE_FAILED,
        CardResult.STALE,
    }
)
_PACKAGE: Final = Path(__file__).parents[1]


class HourlyReader(DiscoveryReader, ReconcileReader, ProposeReader, Protocol):
    """What the run reads from Freelancer. There is no way to write."""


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

    stage: str = "start"
    settled: Reconciled = field(default_factory=Reconciled)
    proposed: Proposed = field(default_factory=Proposed)
    seen: int = 0
    capped: bool = False
    unreadable: int = 0
    budget_reached: bool = False
    no_drafts: bool = False
    allowance_unknown: bool = False
    token_refused: bool = False
    # The cards of the drafts of this run.
    cards: list[CardOutcome] = field(default_factory=list[CardOutcome])
    # What the other steps left for the next run.
    faults: Counter[str] = field(default_factory=Counter[str])

    def all_faults(self) -> Counter[str]:
        shown = card_faults([*self.settled.cards, *self.cards])
        return self.faults + shown + Counter(self.settled.faults) + self.proposed.faults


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
    progress = _Progress()
    error: str | None = None
    run_id: str | None = None
    try:
        run_id = repo.start_run(RunKind.HOURLY, github_run_id)
        _steps(parts, progress, now, submits_allowed=submits_allowed)
    except Exception as failure:  # the run's outer boundary
        error = f"{progress.stage}:{_code(failure, progress)}"
    if run_id is not None:
        summary = RunSummary(
            outcome=OK if error is None else FAILED,
            capped=progress.capped,
            projects_seen=progress.seen,
            projects_triaged=progress.proposed.triaged,
            drafts_created=len(progress.proposed.created),
            llm_cost_usd_micros=progress.proposed.llm_cost_usd_micros,
            error=error,
        )
        try:
            repo.finish_run(run_id, summary)
        except StoreError as failure:
            error = error or f"finish:{_code(failure, progress)}"
    return RunReport(
        outcome=error or OK,
        run_url=run_url,
        unconfirmed_projects=tuple(progress.settled.unconfirmed),
        faults=progress.all_faults(),
        token_refused=progress.token_refused,
        capped=progress.capped,
        budget_reached=progress.budget_reached,
        no_drafts=progress.no_drafts,
        allowance_unknown=progress.allowance_unknown,
        unreadable=progress.unreadable,
    )


def _steps(
    parts: HourlyParts,
    progress: _Progress,
    now: datetime,
    *,
    submits_allowed: bool,
) -> None:
    repo, config = parts.repo, parts.config
    progress.stage = "token"
    _check_token(parts.reader)

    progress.stage = "reconcile"
    Reconciler(repo, parts.reader, parts.cards, parts.start_submit, config).run(
        # Whatever the caller says, a dry run starts nothing.
        submits_allowed=submits_allowed and not parts.cards.dry_run,
        done=progress.settled,
    )

    progress.stage = "allowance"
    allowance = _allowance(parts, progress, now)
    budget = BidBudget(
        remaining_bids=allowance.remaining,
        drafts_pending=repo.drafts_pending(),
        drafted_today=repo.drafts_created_since(local_day_start(now, config)),
    )
    slots = drafting_slots(budget, config.caps)
    if slots == 0:
        # Noted before the search, which may end the run.
        repo.record_audit(_NOT_ALLOWED)

    progress.stage = "discover"
    try:
        found = discover(parts.reader, repo, config, allowance.already_bid, now)
    except SystemicFaultError as error:
        # The codes are the only clue to what changed.
        progress.seen, progress.capped = error.seen, error.capped
        progress.faults.update(error.faults)
        raise
    progress.seen, progress.capped = found.seen, found.capped
    progress.unreadable = found.rejected
    progress.faults.update(found.faults)
    if found.watermark is not None:
        # Safe before drafting: every candidate is stored, and what stays undecided
        # is found there again.
        repo.advance_watermark(found.watermark)

    progress.stage = "draft"
    Proposer(repo, parts.reader, parts.llm, config).run(
        found.candidates,
        allowance.already_bid,
        slots=slots,
        now=now,
        done=progress.proposed,
    )

    progress.stage = "cards"
    if progress.proposed.created:
        parts.cards.show_pending(done=progress.cards)

    # After the cards, which must not wait for what is only looked up for an alert.
    progress.stage = "look_back"
    # Told once a day, not every hour until midnight.
    progress.budget_reached = progress.proposed.budget_reached and not _told_today(
        repo, _BUDGET_REACHED, now
    )
    # Days without a free bid are normal, so all 48 hours must have allowed a draft.
    progress.no_drafts = (
        not repo.recorded_since(_NOT_ALLOWED, now - STALLED_AFTER, {})
        and repo.drafting_stalled(now - STALLED_AFTER)
        and not _told_today(repo, _NO_DRAFTS, now)
    )


def note_told(repo: Repository, report: RunReport, *, started: datetime) -> None:
    """Remember what the owner needs to hear only once a day.

    Called after the alert was delivered: if that failed, the next run tells it again.
    It is noted for the day the run started in, however late it is written down.
    """
    for event in once_a_day(report):
        repo.record_audit(event, details=_day(started))


def once_a_day(report: RunReport) -> list[str]:
    """What this report says that must not be repeated today."""
    events = {_BUDGET_REACHED: report.budget_reached, _NO_DRAFTS: report.no_drafts}
    return [event for event, told in events.items() if told]


def _told_today(repo: Repository, event: str, now: datetime) -> bool:
    return repo.recorded_since(event, budget_day_start(now), _day(now))


def _day(moment: datetime) -> dict[str, object]:
    return {"day": budget_day_start(moment).date().isoformat()}


def _check_token(reader: HourlyReader) -> None:
    """Stop before anything is decided or started if Freelancer refuses the token.

    Any other failure is left to the steps, which know what they can do without.
    """
    try:
        reader.get_self()
    except FreelancerApiError as error:
        if error.code in TOKEN_REFUSED:
            raise


def _allowance(parts: HourlyParts, progress: _Progress, now: datetime) -> BidAllowance:
    """The bids left, or none when they cannot be read: then nothing is drafted."""
    try:
        return bid_allowance(parts.reader, parts.config, now)
    except AllowanceUnknownError:
        pass
    except FreelancerApiError as error:
        if error.code in TOKEN_REFUSED:
            raise
        progress.faults[f"allowance:{error.code}"] += 1
    progress.allowance_unknown = True
    return BidAllowance(0, frozenset())


def card_faults(outcomes: Iterable[CardOutcome]) -> Counter[str]:
    """What the cards left for the next run, as codes with how often each came."""
    faults: Counter[str] = Counter()
    for outcome in outcomes:
        if outcome.result in _NOT_SHOWN:
            faults[f"card:{outcome.result}:{outcome.detail or 'unknown'}"] += 1
        if outcome.notice_error is not None:
            faults[f"notice:{outcome.notice_error}"] += 1
    return faults


def _code(error: Exception, progress: _Progress) -> str:
    if isinstance(error, FreelancerApiError) and error.code in TOKEN_REFUSED:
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
