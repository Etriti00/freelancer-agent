"""From discovered projects to stored drafts (spec 4.5 steps 6 to 11).

Triage rates the newest projects, code ranks them, and the best ones are read again,
analysed and written up until this run's drafts are used up. Cards are sent later.

Every project ends either decided in the store or still ``new`` there. A ``new`` one
is taken up again by the next runs for ``RETRY_WINDOW``, so an outage, a used up
budget or a crash loses nothing, and the watermark may move on.
"""

from __future__ import annotations

import time
import uuid
from collections import Counter
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from decimal import Decimal
from typing import Final, Protocol

from freelancer_agent.config import AppConfig
from freelancer_agent.domain.selection import Candidate, SkipReason, select_for_drafting
from freelancer_agent.freelancer.client import FreelancerApiError
from freelancer_agent.freelancer.schemas import ClientProfile, Project
from freelancer_agent.llm.service import RUN_TIME, Allowance, LLMService
from freelancer_agent.llm.types import (
    AllowanceUsedUpError,
    BudgetExceededError,
    LLMError,
    LLMUnavailableError,
    Role,
)
from freelancer_agent.pipeline.analysis import Skipped, Triaged, analyse, project_lines, triage
from freelancer_agent.pipeline.discover import UNSTORABLE
from freelancer_agent.pipeline.draft import Proposal, Rejected, new_bid_draft, write_proposal
from freelancer_agent.pipeline.enrich import client_record
from freelancer_agent.pipeline.settle import Proposed, Settler, row_refused, unsuitable
from freelancer_agent.pipeline.waiting import (
    OPEN,
    RETRY_WINDOW,
    PerClient,
    ProjectReader,
    Waiting,
)
from freelancer_agent.store.repository import (
    ClientRecord,
    DraftConflictError,
    Repository,
    StoreError,
    UnstorableTextError,
)

# Failures in a row that mean the provider is down, not one odd project.
MAX_FAILURES: Final = 3
# The same for drafts, where each failure may follow several paid answers.
MAX_FAILED_DRAFTS: Final = 2
# Projects tried beyond the drafts wanted, when some turn out unsuitable.
SPARE_ATTEMPTS: Final = 2
# A client can provoke a refusal with the text of a project. Such a project does not
# use up an attempt, or bait could block the projects behind it, but only so many in
# one run and in one day are free like that, and one that keeps failing is given up.
FREE_REFUSALS: Final = 5
FREE_REFUSALS_PER_DAY: Final = 10
MAX_FAILURES_PER_PROJECT: Final = 3
# One client may have this many projects tried per run; the others wait.
MAX_TRIED_PER_CLIENT: Final = 1
# Triage may use this much of the run's money, and no draft is started once this much
# is gone: what is left then is several times what a usual draft costs.
TRIAGE_SHARE: Final = Decimal("0.4")
LAST_START_SHARE: Final = Decimal("0.5")
# When triage stops, when no more drafts are started, and when no more model calls
# are. A call under way still ends by its own timeout, so the job's time limit has to
# leave room for that.
TRIAGE_TIME_S: Final = 300.0
STAGE_BUDGET_S: Final = 600.0
LAST_CALL_S: Final = 900.0
# Drafting attempts without a single client country that point to a changed API.
_MIN_NO_COUNTRY: Final = 2
_MICROS: Final = 1_000_000
# Audit events: how a project was rated, what the review said, each failure that the
# project itself caused, a draft the time limit ended, which may be either's fault, and
# a paid attempt that ended in a decision against the project.
TRIAGED: Final = "project_triaged"
REVIEWED: Final = "proposal_reviewed"
TRIAGE_FAILED: Final = "triage_failed"
DRAFT_FAILED: Final = "draft_failed"
DRAFT_CUT_OFF: Final = "draft_cut_off"
DRAFT_WASTED: Final = "draft_wasted"
# Those that count toward giving a project up.
_FAILURES: Final = (TRIAGE_FAILED, DRAFT_FAILED)


class ProposeReader(ProjectReader, Protocol):
    def get_client(self, client_id: int) -> ClientProfile: ...


@dataclass(frozen=True, slots=True)
class _Rated:
    project: Project
    result: Triaged
    trace_id: str


@dataclass(slots=True)
class _Tries:
    """What the drafting loop has used up."""

    attempts: int = 0
    refused: int = 0
    # Outages in a row.
    failures: int = 0
    # An allowance ended while a draft was being written.
    cut_off: bool = False
    per_client: PerClient = field(default_factory=lambda: PerClient(MAX_TRIED_PER_CLIENT))


@dataclass(slots=True)
class _Run:
    """The state of one run."""

    done: Proposed
    settle: Settler
    now: datetime
    started: float
    llm: LLMService
    allowance: Allowance
    already_bid: Collection[int]
    # How often each project made the models fail lately, this run included.
    failures: Counter[int]
    # Projects that failed in triage, or cost a draft and got none, in earlier runs; they
    # come last.
    behind: frozenset[int]
    # Their clients come last too, or a few accounts with one new post an hour could use
    # up every run. A client is known only once a project of theirs reached drafting.
    clients_behind: Collection[int]
    # Drafts that failed that way in the last day, whatever the project.
    failed_drafts: int
    # Clients read that did show a country, and the projects whose client did not.
    with_country: int = 0
    no_country: list[int] = field(default_factory=list[int])


class Proposer:
    def __init__(
        self,
        repo: Repository,
        reader: ProposeReader,
        llm: LLMService,
        config: AppConfig,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._repo = repo
        self._reader = reader
        self._llm = llm
        self._config = config
        self._clock = clock
        self._run_budget = int(config.caps.run_llm_budget_usd * _MICROS)

    def run(
        self,
        found: Sequence[Project],
        already_bid: Collection[int],
        *,
        slots: int,
        now: datetime,
        done: Proposed | None = None,
    ) -> Proposed:
        """Create at most ``slots`` drafts from ``found`` and what earlier runs left over.

        ``done`` is filled as the stage goes, so it survives a stage that breaks off."""
        done = Proposed() if done is None else done
        if slots <= 0:
            return done  # Nothing could come of it, so no model is paid.
        started = self._clock()
        allowance = Allowance(self._run_budget, lambda: self._late(started, LAST_CALL_S))
        events = self._repo.runner_events(
            [*_FAILURES, DRAFT_CUT_OFF, DRAFT_WASTED], now - RETRY_WINDOW
        )
        behind = frozenset(project_id for _, project_id in events)
        run = _Run(
            done=done,
            settle=Settler(self._repo, done),
            now=now,
            started=started,
            llm=self._llm.within(allowance),
            allowance=allowance,
            already_bid=already_bid,
            failures=Counter(p for event, p in events if event in _FAILURES),
            behind=behind,
            clients_behind=self._repo.clients_of(behind),
            failed_drafts=sum(event == DRAFT_FAILED for event, _ in events),
        )
        try:
            projects = Waiting(self._repo, self._reader, self._config, done).choose(
                found,
                already_bid,
                now=now,
                failed_before=run.behind,
                late=lambda: self._late(started, TRIAGE_TIME_S),
            )
            self._draft_best(run, self._rank(run, self._triage(run, projects)), slots)
            self._settle_unknown_countries(run)
        finally:
            done.llm_calls = allowance.calls
            done.llm_cost_usd_micros = allowance.spent_usd_micros
            done.seconds = self._clock() - started
        return done

    def _late(self, started: float, limit_s: float) -> bool:
        return self._clock() - started > limit_s

    def _triage(self, run: _Run, projects: Sequence[Project]) -> list[_Rated]:
        share = Allowance(
            int(self._run_budget * TRIAGE_SHARE), lambda: self._late(run.started, TRIAGE_TIME_S)
        )
        llm = run.llm.within(share)
        rated: list[_Rated] = []
        failures = 0
        for project in projects:
            trace_id = uuid.uuid4().hex
            try:
                result = triage(llm, project, self._config, trace_id=trace_id)
            except BudgetExceededError:
                run.done.budget_reached = True
                break
            except AllowanceUsedUpError as error:
                run.done.faults[f"triage:{error.code}"] += 1
                if error.answered:
                    sure = Role.TRIAGE in share.usable
                    self._project_failed(run, TRIAGE_FAILED, project.id, error, trace_id, sure=sure)
                break
            except LLMUnavailableError as error:
                if error.answered:
                    failures = 0
                    sure = error.refused or error.role in share.usable
                    self._project_failed(run, TRIAGE_FAILED, project.id, error, trace_id, sure=sure)
                    continue
                run.done.faults[f"llm:{error.code}"] += 1
                failures += 1
                if failures == MAX_FAILURES:
                    break
                continue
            failures = 0
            run.done.triaged += 1
            rated.append(_Rated(project, result, trace_id))
        return rated

    def _rank(self, run: _Run, rated: Sequence[_Rated]) -> list[_Rated]:
        """Those worth drafting, best first, but after them those that made the models
        fail before or whose client did; the others are settled as a low fit."""
        by_id = {one.project.id: one for one in rated}
        candidates = [_candidate(one, run.now) for one in rated]
        ranked = [c.project_id for c in select_for_drafting(candidates, None, self._config)]
        for project_id in sorted(by_id.keys() - set(ranked)):
            self._note_rating(by_id[project_id], None)
            run.settle.low_fit(project_id)
        ranked.sort(
            key=lambda n: n in run.behind or by_id[n].project.owner_id in run.clients_behind
        )
        for place, project_id in enumerate(ranked, start=1):
            self._note_rating(by_id[project_id], place)
        return [by_id[project_id] for project_id in ranked]

    def _draft_best(self, run: _Run, ranked: Sequence[_Rated], slots: int) -> None:
        tries = _Tries()
        for rated in ranked:
            if not self._may_start(run, tries, slots):
                return
            if tries.per_client.take(rated.project):
                self._try(run, tries, rated)

    def _may_start(self, run: _Run, tries: _Tries, slots: int) -> bool:
        done = run.done
        if (
            done.budget_reached
            or len(done.created) == slots
            or tries.attempts == slots + SPARE_ATTEMPTS
            or tries.failures == MAX_FAILED_DRAFTS
            or tries.cut_off
        ):
            return False
        if run.allowance.spent_usd_micros > self._run_budget * LAST_START_SHARE:
            done.faults["draft:run_budget"] += 1
            return False
        if self._late(run.started, STAGE_BUDGET_S):
            done.faults["draft:run_time"] += 1
            return False
        return True

    def _try(self, run: _Run, tries: _Tries, rated: _Rated) -> None:
        """One project, with every failure noted as its own or as an outage."""
        done, project_id = run.done, rated.project.id
        try:
            if not self._repo.can_be_drafted(project_id):
                done.skipped["conflict"] += 1
                return
        except StoreError as error:
            row_refused(done, error)
            return  # Nothing was paid, so it is no attempt.
        # What this project alone uses, to tell whether it is what costs so much.
        own = Allowance(self._run_budget)
        tries.attempts += 1
        before = (len(done.created), done.skipped["conflict"])
        try:
            self._draft(run, run.llm.within(own), rated)
            # A conflict is the work of the owner's laptop, not a fault of the client.
            if own.calls and (len(done.created), done.skipped["conflict"]) == before:
                self._repo.record_audit(
                    DRAFT_WASTED, project_id=project_id, trace_id=rated.trace_id
                )
            tries.failures = 0
        except BudgetExceededError:
            done.budget_reached = True
        except AllowanceUsedUpError as error:
            tries.cut_off = True
            if own.lost_replies or error.code == RUN_TIME:
                # Most likely an outage or slow providers, so the project is not given
                # up; but a text can make a model slow too, so it waits behind others.
                self._repo.record_audit(
                    DRAFT_CUT_OFF,
                    project_id=project_id,
                    trace_id=rated.trace_id,
                    details={"code": error.code},
                )
                done.faults[f"llm:{error.code}"] += 1
            else:
                # It used half of the run's money or more, or it had not been started.
                self._project_failed(
                    run, DRAFT_FAILED, project_id, error, rated.trace_id, sure=True
                )
        except LLMUnavailableError as error:
            if not error.answered:
                done.faults[f"llm:{error.code}"] += 1
                tries.failures += 1
                return
            tries.failures = 0
            sure = error.refused or error.role in run.allowance.usable
            self._project_failed(run, DRAFT_FAILED, project_id, error, rated.trace_id, sure=sure)
            tries.refused += 1
            run.failed_drafts += 1
            free = tries.refused <= FREE_REFUSALS and run.failed_drafts <= FREE_REFUSALS_PER_DAY
            if free:
                tries.attempts -= 1
        except FreelancerApiError as error:
            done.faults[f"project:{error.code}"] += 1
        except StoreError as error:
            row_refused(done, error)

    def _draft(self, run: _Run, llm: LLMService, rated: _Rated) -> None:
        """Read the project again, decide on it, and store its draft."""
        project = self._reader.get_project(rated.project.id)
        if project.status != OPEN:
            run.settle.close(project.id)
        elif self._still_suits(run, project):
            current = self._rate_again(run, llm, rated, project)
            if current is not None:
                self._write(run, llm, current)

    def _still_suits(self, run: _Run, project: Project) -> bool:
        """Read the client, store both, and filter the project as it is now."""
        needs_country = bool(self._config.discovery.excluded_countries)
        try:
            client = self._client(project)
        except FreelancerApiError as error:
            run.done.faults[f"client:{error.code}"] += 1
            if needs_country:
                return False  # The country decides whether to bid.
            client = None
        country = None if client is None else client.country
        run.with_country += country is not None
        reason = unsuitable(project, self._config, already_bid=run.already_bid, country=country)
        if reason is not SkipReason.UNUSABLE:
            try:
                self._repo.upsert_project(project, client)
            except StoreError as error:
                if error.error_class not in UNSTORABLE:
                    raise
                reason = SkipReason.UNUSABLE
        if reason is not None:
            run.settle.skip(project.id, reason)
            return False
        if country is None and needs_country:
            run.no_country.append(project.id)
            return False
        return True

    def _settle_unknown_countries(self, run: _Run) -> None:
        """Skip projects without a country, unless the API may have stopped sending it."""
        if run.with_country:
            for project_id in run.no_country:
                run.settle.skip(project_id, SkipReason.UNKNOWN_COUNTRY)
        elif len(run.no_country) >= _MIN_NO_COUNTRY:
            run.done.faults["client:no_country"] += 1

    def _rate_again(
        self, run: _Run, llm: LLMService, rated: _Rated, project: Project
    ) -> _Rated | None:
        """The rating for the project as it is now; None if it no longer passes."""
        if _asks(project) == _asks(rated.project):
            return replace(rated, project=project)
        # The client changed the post after it was rated, so that rating is void.
        result = triage(llm, project, self._config, trace_id=rated.trace_id)
        current = _Rated(project, result, rated.trace_id)
        self._note_rating(current, None)
        if select_for_drafting([_candidate(current, run.now)], None, self._config):
            return current
        run.settle.low_fit(project.id)
        return None

    def _write(self, run: _Run, llm: LLMService, rated: _Rated) -> None:
        project, trace_id = rated.project, rated.trace_id
        analysed = analyse(llm, project, rated.result, self._config, trace_id=trace_id)
        if isinstance(analysed, Skipped):
            run.settle.skip(project.id, analysed.reason)
            return
        proposal = write_proposal(llm, project, analysed, self._config, trace_id=trace_id)
        self._note_review(rated, proposal)
        if isinstance(proposal, Rejected):
            run.settle.skip(project.id, SkipReason.PROPOSAL_REJECTED)
            return
        draft = new_bid_draft(project, analysed, proposal, self._config, trace_id=trace_id)
        try:
            run.done.created.append(self._repo.create_bid_draft(draft).draft_id)
        except UnstorableTextError:
            run.settle.skip(project.id, SkipReason.PROPOSAL_REJECTED)
        except DraftConflictError:
            # Decided or drafted by someone else (the laptop) while this one was written.
            run.done.skipped["conflict"] += 1

    def _client(self, project: Project) -> ClientRecord | None:
        if project.owner_id is None:
            return None
        return client_record(self._reader.get_client(project.owner_id))

    def _project_failed(  # noqa: PLR0913
        self,
        run: _Run,
        event: str,
        project_id: int,
        error: LLMError,
        trace_id: str,
        *,
        sure: bool,
    ) -> None:
        """Note a failure that came with an answer; after a few the project is given up.

        Only a refusal is surely about the project. Any other useless answer can also
        be our own fault, so it is ``sure`` only when the same model has shown in this
        run that it can answer, and settles nothing otherwise.
        """
        self._repo.record_audit(
            event, project_id=project_id, trace_id=trace_id, details={"code": error.code}
        )
        run.failures[project_id] += 1
        if run.failures[project_id] >= MAX_FAILURES_PER_PROJECT and sure:
            run.settle.skip(project_id, SkipReason.MODEL_FAILED)
        else:
            run.done.faults[f"llm:{error.code}"] += 1

    def _note_rating(self, rated: _Rated, place: int | None) -> None:
        """Keep how each project was rated, to compare it with what the owner wants."""
        result = rated.result
        self._repo.record_audit(
            TRIAGED,
            project_id=rated.project.id,
            trace_id=rated.trace_id,
            details={
                "llm_fit": result.llm_fit,
                "overlap_percent": int(result.skill_overlap * 100),
                "bids": rated.project.bid_stats.bid_count,
                "red_flags": len(result.red_flags),
                "signals": [signal.value for signal in result.signals],
                "rank": place,
            },
        )

    def _note_review(self, rated: _Rated, proposal: Proposal | Rejected) -> None:
        self._repo.record_audit(
            REVIEWED,
            project_id=rated.project.id,
            trace_id=rated.trace_id,
            details={
                "accepted": isinstance(proposal, Proposal),
                "rejections": [list(codes) for codes in proposal.rejections],
            },
        )


def _asks(project: Project) -> tuple[object, ...]:
    """What a client can change that the rating depends on."""
    skills = frozenset(job.id for job in project.jobs)
    return project.title, project.description, skills, tuple(project_lines(project))


def _candidate(rated: _Rated, now: datetime) -> Candidate:
    project, result = rated.project, rated.result
    return Candidate(
        project_id=project.id,
        llm_fit=result.llm_fit,
        skill_overlap=result.skill_overlap,
        bid_count=project.bid_stats.bid_count,
        age_hours=_age_hours(project, now),
    )


def _age_hours(project: Project, now: datetime) -> Decimal:
    # A project can seem to come from the future when the clocks differ.
    seconds = max(0, int(now.timestamp()) - project.time_submitted)
    return Decimal(seconds) / Decimal(3600)
