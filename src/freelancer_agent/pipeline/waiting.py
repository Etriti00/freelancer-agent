"""Which projects one run has rated: new ones, and those earlier runs left over.

There can be more than fit, and clients decide how many they post. So each client gets
a few places, leftovers keep a part of them and take turns, and a project that made the
models fail before waits behind the others.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Collection, Iterator, Sequence
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Final, Protocol

from freelancer_agent.config import AppConfig
from freelancer_agent.freelancer.client import FreelancerApiError
from freelancer_agent.freelancer.schemas import Project
from freelancer_agent.pipeline.settle import Proposed, Settler, unsuitable
from freelancer_agent.store.repository import Repository

# Older projects have drawn their bids; a draft for one would come too late.
RETRY_WINDOW: Final = timedelta(hours=24)
# One client may have this many projects rated per run; the others wait.
MAX_RATED_PER_CLIENT: Final = 2
# The part of the places kept for leftovers.
LEFTOVER_SHARE: Final = Decimal("0.25")
# Failures in a row that mean the API is down, not one odd project.
MAX_FAILED_READS: Final = 3
OPEN: Final = "active"
_OUTAGE: Final = frozenset({"unavailable", "401", "403", "429"})
_GONE: Final = "404"


class ProjectReader(Protocol):
    def get_project(self, project_id: int) -> Project: ...


class PerClient:
    """Counts projects per client, up to a limit. One without a client always fits."""

    def __init__(self, limit: int) -> None:
        self._limit = limit
        self._taken: Counter[int] = Counter()

    def take(self, project: Project) -> bool:
        owner = project.owner_id
        if owner is None:
            return True
        if self._taken[owner] == self._limit:
            return False
        self._taken[owner] += 1
        return True


class Waiting:
    def __init__(
        self, repo: Repository, reader: ProjectReader, config: AppConfig, done: Proposed
    ) -> None:
        self._repo = repo
        self._reader = reader
        self._config = config
        self._done = done
        self._settle = Settler(repo, done)

    def choose(
        self,
        found: Sequence[Project],
        already_bid: Collection[int],
        *,
        now: datetime,
        failed_before: Collection[int],
        late: Callable[[], bool],
    ) -> list[Project]:
        """The newest of ``found`` and some leftovers, in the order to rate them."""
        limit = self._config.fit.max_triage_per_run
        # A second draft would be refused, after the models were paid for it, and one
        # the owner rejected must not come back.
        taken = self._repo.closed_to_drafts([project.id for project in found])
        free = [project for project in found if project.id not in taken]
        # Those that made the models fail before only get the places nobody else needs.
        free.sort(key=lambda p: (p.id in failed_before, -p.time_submitted, p.id))
        known = {project.id for project in found}
        # Everything found is undecided too, hence the larger question.
        undecided = self._repo.undecided_projects(
            now - RETRY_WINDOW, limit + len(known), seed=int(now.timestamp()), last=failed_before
        )
        left = [n for n in undecided if n not in known][:limit]
        reserved = min(len(left), int(limit * LEFTOVER_SHARE))
        per_client = PerClient(MAX_RATED_PER_CLIENT)
        chosen: list[Project] = []
        for project in free:
            if len(chosen) == limit - reserved:
                break
            if per_client.take(project):
                chosen.append(project)
        leftovers = self._read(left, already_bid, late)
        while len(chosen) < limit and (project := next(leftovers, None)) is not None:
            if per_client.take(project):
                chosen.append(project)
        waiting = ({project.id for project in free} | set(left)) - self._settle.settled
        self._done.backlog = len(waiting - {project.id for project in chosen})
        return sorted(chosen, key=lambda project: project.id in failed_before)

    def _read(
        self, project_ids: Sequence[int], already_bid: Collection[int], late: Callable[[], bool]
    ) -> Iterator[Project]:
        """Those still open and suitable, read again until the caller has enough."""
        failures = 0
        for project_id in project_ids:
            if late():
                return
            try:
                project = self._reader.get_project(project_id)
            except FreelancerApiError as error:
                if error.code == _GONE:
                    # Deleted, but the answer proves too little to settle it. It is
                    # read again until it is too old, which costs one call a run.
                    self._done.skipped["missing"] += 1
                    continue
                self._done.faults[f"project:{error.code}"] += 1
                if error.code in _OUTAGE or error.code.startswith("5"):
                    failures += 1
                    if failures == MAX_FAILED_READS:
                        return
                continue
            failures = 0
            if project.status != OPEN:
                self._settle.close(project_id)
                continue
            reason = unsuitable(project, self._config, already_bid=already_bid, country=None)
            if reason is None:
                yield project
            else:
                self._settle.skip(project_id, reason)
