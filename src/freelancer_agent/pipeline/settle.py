"""What the drafting stage did, and how it settles a project."""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection
from dataclasses import dataclass, field

from freelancer_agent.config import AppConfig
from freelancer_agent.domain.dispositions import Disposition
from freelancer_agent.domain.selection import SkipReason, prefilter
from freelancer_agent.freelancer.mapping import UnusableProjectError, project_facts
from freelancer_agent.freelancer.schemas import Project
from freelancer_agent.store.repository import Repository, StoreError


@dataclass(slots=True)
class Proposed:
    """What the stage did; codes, ids and counts only."""

    triaged: int = 0
    created: list[str] = field(default_factory=list[str])
    # Projects passed over: by decision or its reason, and also ``missing`` (deleted,
    # so left to age out) and ``conflict`` (somebody else settled or drafted it).
    skipped: Counter[str] = field(default_factory=Counter[str])
    # Failures that left their project for the next run.
    faults: Counter[str] = field(default_factory=Counter[str])
    budget_reached: bool = False
    # Projects known to be waiting that found no place in this run's triage.
    backlog: int = 0
    llm_calls: int = 0
    llm_cost_usd_micros: int = 0
    seconds: float = 0


def row_refused(done: Proposed, error: StoreError) -> None:
    """Note a refusal about one project; any other ends the run."""
    if not error.about_one_row:
        raise error
    done.faults[f"store:{error.sqlstate}"] += 1


def unsuitable(
    project: Project, config: AppConfig, *, already_bid: Collection[int], country: str | None
) -> SkipReason | None:
    """What the deterministic filter says about the project as it is now."""
    try:
        facts = project_facts(
            project, already_bid=project.id in already_bid, client_country=country
        )
    except UnusableProjectError:
        return SkipReason.UNUSABLE
    return prefilter(facts, config)


class Settler:
    """Writes decisions, never over one that was made meanwhile."""

    def __init__(self, repo: Repository, done: Proposed) -> None:
        self._repo = repo
        self._done = done
        self.settled: set[int] = set()

    def skip(self, project_id: int, reason: SkipReason) -> None:
        if reason is SkipReason.ALREADY_BID:
            self._decide(project_id, Disposition.BID_EXISTS)
        else:
            self._decide(project_id, Disposition.SKIPPED_FILTER, reason)

    def close(self, project_id: int) -> None:
        self._decide(project_id, Disposition.CLOSED)

    def low_fit(self, project_id: int) -> None:
        self._decide(project_id, Disposition.SKIPPED_LOW_FIT)

    def _decide(
        self, project_id: int, disposition: Disposition, reason: SkipReason | None = None
    ) -> None:
        try:
            decided = self._repo.decide_project(project_id, disposition, reason)
        except StoreError as error:
            row_refused(self._done, error)  # Still open, so the next run decides it.
            return
        self.settled.add(project_id)
        code = disposition.value if reason is None else reason.value
        self._done.skipped[code if decided else "conflict"] += 1
