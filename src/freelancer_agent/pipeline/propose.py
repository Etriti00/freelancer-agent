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
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Final, Protocol

from freelancer_agent.config import AppConfig
from freelancer_agent.domain.dispositions import Disposition
from freelancer_agent.domain.selection import (
    Candidate,
    SkipReason,
    prefilter,
    select_for_drafting,
)
from freelancer_agent.freelancer.client import FreelancerApiError
from freelancer_agent.freelancer.mapping import UnusableProjectError, project_facts
from freelancer_agent.freelancer.schemas import ClientProfile, Project
from freelancer_agent.llm.service import LLMService
from freelancer_agent.llm.types import BudgetExceededError, LLMUnavailableError
from freelancer_agent.pipeline.analysis import Skipped, Triaged, analyse, triage
from freelancer_agent.pipeline.draft import new_bid_draft, write_proposal
from freelancer_agent.pipeline.enrich import client_record
from freelancer_agent.store.repository import (
    ClientRecord,
    DraftConflictError,
    Repository,
    StoreError,
    UnstorableTextError,
)

# Older projects have drawn their bids; a draft for one would come too late.
RETRY_WINDOW: Final = timedelta(hours=24)
# Failures in a row that mean the provider or the API is down, not one odd project.
MAX_FAILURES: Final = 3
# Projects tried beyond the drafts wanted, when some turn out unsuitable.
SPARE_ATTEMPTS: Final = 2
# A client can provoke a refusal with the text of a project. Such a project does not
# use up an attempt, only so many are paid for in one run, and one that keeps failing
# is given up, so nobody can block the projects behind it.
MAX_REFUSED: Final = 5
MAX_REFUSALS_PER_PROJECT: Final = 3
# No new project is started after this long, so the job's time limit is never hit.
STAGE_BUDGET_S: Final = 600.0
_OPEN: Final = "active"
_OUTAGE: Final = frozenset({"unavailable", "401", "403", "429"})
_GONE: Final = "404"
# Drafting attempts without a single client country that point to a changed API.
_MIN_NO_COUNTRY: Final = 2


class ProposeReader(Protocol):
    def get_project(self, project_id: int) -> Project: ...

    def get_client(self, client_id: int) -> ClientProfile: ...


@dataclass(slots=True)
class Proposed:
    """What the stage did; codes, ids and counts only."""

    triaged: int = 0
    created: list[str] = field(default_factory=list[str])
    # Projects decided against, by reason.
    skipped: Counter[str] = field(default_factory=Counter[str])
    # Failures that left their project for the next run.
    faults: Counter[str] = field(default_factory=Counter[str])
    budget_reached: bool = False
    # Clients read that did show a country.
    with_country: int = 0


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

    def run(
        self,
        found: Sequence[Project],
        already_bid: Collection[int],
        *,
        slots: int,
        now: datetime,
    ) -> Proposed:
        """Create at most ``slots`` drafts from ``found`` and what earlier runs left over."""
        done = Proposed()
        if slots <= 0:
            return done  # Nothing could come of it, so no model is paid.
        deadline = self._clock() + STAGE_BUDGET_S
        rated = self._triage(done, self._candidates(done, found, now), deadline, now)
        ranked = self._rank(done, rated, now)
        attempts = refused = 0
        for project, result in ranked:
            if (
                done.budget_reached
                or len(done.created) == slots
                or attempts == slots + SPARE_ATTEMPTS
                or refused == MAX_REFUSED
                or self._clock() > deadline
            ):
                break
            attempts += 1
            try:
                self._draft(done, project, result, already_bid=project.id in already_bid)
            except BudgetExceededError:
                done.budget_reached = True
            except LLMUnavailableError as error:
                if self._model_failed(done, project.id, error, now):
                    attempts -= 1
                    refused += 1
            except FreelancerApiError as error:
                done.faults[f"project:{error.code}"] += 1
            except StoreError as error:
                self._row_refused(done, error)
        if done.skipped[SkipReason.UNKNOWN_COUNTRY] >= _MIN_NO_COUNTRY and not done.with_country:
            done.faults["client:no_country"] += 1
        return done

    def _candidates(self, done: Proposed, found: Sequence[Project], now: datetime) -> list[Project]:
        """The newest of ``found``, then leftovers while there is room."""
        limit = self._config.fit.max_triage_per_run
        # A second draft would be refused, after the models were paid for it.
        taken = self._repo.with_live_draft([project.id for project in found])
        free = [project for project in found if project.id not in taken]
        chosen = sorted(free, key=lambda p: (-p.time_submitted, p.id))[:limit]
        known = {project.id for project in found}
        # Everything found is undecided too, hence the larger question.
        left = self._repo.undecided_projects(now - RETRY_WINDOW, limit + len(known))
        failures = 0
        for project_id in [n for n in left if n not in known][: limit - len(chosen)]:
            try:
                project = self._reader.get_project(project_id)
            except FreelancerApiError as error:
                if error.code == _GONE:
                    # Deleted since; no fault, and no proof either, so it just ages out.
                    done.skipped["missing"] += 1
                    continue
                done.faults[f"project:{error.code}"] += 1
                if error.code in _OUTAGE or error.code.startswith("5"):
                    failures += 1
                    if failures == MAX_FAILURES:
                        break
                continue
            failures = 0
            if project.status == _OPEN:
                chosen.append(project)
            else:
                self._close(done, project_id)
        return chosen

    def _triage(
        self, done: Proposed, projects: Sequence[Project], deadline: float, now: datetime
    ) -> list[tuple[Project, Triaged]]:
        rated: list[tuple[Project, Triaged]] = []
        failures = 0
        for project in projects:
            if self._clock() > deadline:
                break
            try:
                result = triage(self._llm, project, self._config, trace_id=uuid.uuid4().hex)
            except BudgetExceededError:
                done.budget_reached = True
                break
            except LLMUnavailableError as error:
                if not self._model_failed(done, project.id, error, now):
                    failures += 1
                    if failures == MAX_FAILURES:
                        break
                continue
            failures = 0
            done.triaged += 1
            rated.append((project, result))
        return rated

    def _rank(
        self, done: Proposed, rated: Sequence[tuple[Project, Triaged]], now: datetime
    ) -> list[tuple[Project, Triaged]]:
        """Those worth drafting, best first; the others are settled as a low fit."""
        by_id = {project.id: (project, result) for project, result in rated}
        passed = [
            Candidate(
                project_id=project.id,
                llm_fit=result.llm_fit,
                skill_overlap=result.skill_overlap,
                bid_count=project.bid_stats.bid_count,
                age_hours=_age_hours(project, now),
            )
            for project, result in rated
            if result.llm_fit >= self._config.fit.triage_threshold
        ]
        ranked = [c.project_id for c in select_for_drafting(passed, len(rated), self._config)]
        for project_id in by_id.keys() - set(ranked):
            self._decide(done, project_id, Disposition.SKIPPED_LOW_FIT)
        return [by_id[project_id] for project_id in ranked]

    def _draft(
        self, done: Proposed, listed: Project, rating: Triaged, *, already_bid: bool
    ) -> None:
        """Read the project again, decide on it, and store its draft."""
        project = self._reader.get_project(listed.id)
        if project.status != _OPEN:
            self._close(done, project.id)
            return
        try:
            client = self._client(project)
        except FreelancerApiError as error:
            done.faults[f"client:{error.code}"] += 1
            if self._config.discovery.excluded_countries:
                return  # The country decides whether to bid.
            client = None
        country = None if client is None else client.country
        done.with_country += country is not None
        try:
            facts = project_facts(project, already_bid=already_bid, client_country=country)
        except UnusableProjectError:
            done.faults["project:unusable"] += 1
            return
        self._repo.upsert_project(project, client)
        reason = prefilter(facts, self._config)
        if reason is None and country is None and self._config.discovery.excluded_countries:
            reason = SkipReason.UNKNOWN_COUNTRY
        if reason is not None:
            self._skip(done, project.id, reason)
            return
        trace_id = uuid.uuid4().hex
        analysed = analyse(self._llm, project, rating, self._config, trace_id=trace_id)
        if isinstance(analysed, Skipped):
            self._skip(done, project.id, analysed.reason)
            return
        proposal = write_proposal(self._llm, project, analysed, self._config, trace_id=trace_id)
        if isinstance(proposal, Skipped):
            self._skip(done, project.id, proposal.reason)
            return
        draft = new_bid_draft(project, analysed, proposal, self._config, trace_id=trace_id)
        try:
            done.created.append(self._repo.create_bid_draft(draft).draft_id)
        except UnstorableTextError:
            self._skip(done, project.id, SkipReason.PROPOSAL_REJECTED)
        except DraftConflictError:
            # Decided or drafted by someone else (the laptop) while this one was written.
            done.skipped["conflict"] += 1

    def _client(self, project: Project) -> ClientRecord | None:
        if project.owner_id is None:
            return None
        return client_record(self._reader.get_client(project.owner_id))

    def _model_failed(
        self, done: Proposed, project_id: int, error: LLMUnavailableError, now: datetime
    ) -> bool:
        """Note the failure; True if it was about this project, not the provider."""
        if not error.answered:
            done.faults[f"llm:{error.code}"] += 1
            return False
        failures = self._repo.unanswered_requests(project_id, now - RETRY_WINDOW)
        if failures >= MAX_REFUSALS_PER_PROJECT:
            self._skip(done, project_id, SkipReason.MODEL_FAILED)
        else:
            done.faults[f"llm:{error.code}"] += 1
        return True

    @staticmethod
    def _row_refused(done: Proposed, error: StoreError) -> None:
        """Note a refusal about one project; any other ends the run."""
        if not error.about_one_row:
            raise error
        done.faults[f"store:{error.sqlstate}"] += 1

    def _skip(self, done: Proposed, project_id: int, reason: SkipReason) -> None:
        if reason is SkipReason.ALREADY_BID:
            self._decide(done, project_id, Disposition.BID_EXISTS)
        else:
            self._decide(done, project_id, Disposition.SKIPPED_FILTER, reason)

    def _close(self, done: Proposed, project_id: int) -> None:
        self._decide(done, project_id, Disposition.CLOSED)

    def _decide(
        self,
        done: Proposed,
        project_id: int,
        disposition: Disposition,
        reason: SkipReason | None = None,
    ) -> None:
        try:
            decided = self._repo.decide_project(project_id, disposition, reason)
        except StoreError as error:
            self._row_refused(done, error)  # Still open, so the next run decides it.
            return
        code = disposition.value if reason is None else reason.value
        done.skipped[code if decided else "conflict"] += 1


def _age_hours(project: Project, now: datetime) -> Decimal:
    # A project can seem to come from the future when the clocks differ.
    seconds = max(0, int(now.timestamp()) - project.time_submitted)
    return Decimal(seconds) / Decimal(3600)
