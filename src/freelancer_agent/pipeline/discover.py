"""Bid allowance and project discovery (spec 4.5, steps 3 to 5): no model calls.

Discovery fetches the projects posted since the last watermark, drops the ones
already decided, applies the deterministic filter and stores what it decided, so
only plausible projects ever reach a paid model call.

Two facts about the API are not documented, and both are handled so that being
wrong about them costs a skipped draft, never an overspent bid or a lost project:

* How the allowance refills. Every bid of the last ``ALLOWANCE_WINDOW`` counts as
  spent, retracted ones included, so the remaining count is never too high if
  bids refill at least once per window.
* The order of the search results. The fetch stops at the window's start only
  while everything seen so far was newest first; otherwise it reads on to the end
  or to the cap, and a capped fetch never moves the watermark.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final, Protocol

from freelancer_agent.config import AppConfig
from freelancer_agent.domain.dispositions import Disposition, runner_may_draft
from freelancer_agent.domain.selection import SkipReason, prefilter
from freelancer_agent.freelancer.mapping import (
    UnusableProjectError,
    project_facts,
    projects_already_bid,
)
from freelancer_agent.freelancer.schemas import BidPage, Project, ProjectPage, SelfUser
from freelancer_agent.store.repository import Repository, StoreError

ALLOWANCE_WINDOW: Final = timedelta(days=30)
# Projects can appear in the search a little after their submit time.
WATERMARK_OVERLAP: Final = timedelta(minutes=15)
# How far back the first run looks, before any watermark exists.
FIRST_RUN_WINDOW: Final = timedelta(hours=24)
PAGE_SIZE: Final = 100

# Counted in ``Discovery.skipped`` next to the ``SkipReason`` values, but never
# stored: such a project has no row to hold a reason.
UNUSABLE: Final = "unusable"
_UNSTORABLE: Final = frozenset({"amount_out_of_range", "time_out_of_range"})
# SQLSTATE classes "data exception" and "integrity constraint violation": the
# row is at fault, not the database.
_ROW_FAULTS: Final = ("22", "23")


class DiscoveryReader(Protocol):
    def get_self(self) -> SelfUser: ...

    def own_bids(self, bidder_id: int, *, project_ids: Sequence[int] = ()) -> BidPage: ...

    def search_active_projects(
        self, *, skill_ids: Sequence[int], limit: int = 50, offset: int = 0
    ) -> ProjectPage: ...


class AllowanceUnknownError(Exception):
    """The account reports no bid limit, so no bid may be planned (fail closed)."""


@dataclass(frozen=True, slots=True)
class BidAllowance:
    remaining: int
    already_bid: frozenset[int]


@dataclass(frozen=True, slots=True)
class Discovery:
    # Stored, undecided and past the filter: ready for triage.
    candidates: tuple[Project, ...]
    # Projects inside the window, whatever became of them.
    seen: int
    # Projects this run dropped, by ``SkipReason`` value or ``UNUSABLE``.
    skipped: Mapping[str, int]
    capped: bool
    # Where the watermark may move once the candidates are processed; None when
    # the fetch was capped or found nothing.
    watermark: datetime | None


def bid_allowance(reader: DiscoveryReader, config: AppConfig, now: datetime) -> BidAllowance:
    """The bids that can still be spent, and the projects that already have one."""
    user = reader.get_self()
    if user.membership_package is None:
        raise AllowanceUnknownError("the account reports no membership package")
    bids = reader.own_bids(user.id)
    window_start = (now - ALLOWANCE_WINDOW).timestamp()
    spent = sum(bid.time_submitted >= window_start for bid in bids.bids)
    limit = min(user.membership_package.bid_limit, config.caps.bid_allowance)
    return BidAllowance(max(0, limit - spent), projects_already_bid(bids))


def discover(
    reader: DiscoveryReader,
    repo: Repository,
    config: AppConfig,
    already_bid: frozenset[int],
    now: datetime,
) -> Discovery:
    """Fetch, dedupe and filter; the caller moves the watermark when it is done."""
    watermark = repo.runtime_state().last_discovery_watermark
    since = now - FIRST_RUN_WINDOW if watermark is None else watermark - WATERMARK_OVERLAP
    projects, capped = _fetch(reader, config, since)
    known = repo.dispositions([project.id for project in projects])
    candidates: list[Project] = []
    skipped: Counter[str] = Counter()
    for project in projects:
        if not runner_may_draft(known.get(project.id)):
            continue
        reason = _decide(repo, project, config, already_bid=project.id in already_bid)
        if reason is None:
            candidates.append(project)
        else:
            skipped[reason] += 1
    newest = max((project.time_submitted for project in projects), default=None)
    return Discovery(
        candidates=tuple(candidates),
        seen=len(projects),
        skipped=skipped,
        capped=capped,
        # A submit time in the future would hide every project posted until then.
        watermark=None
        if capped or newest is None
        else datetime.fromtimestamp(min(newest, now.timestamp()), UTC),
    )


def _fetch(
    reader: DiscoveryReader, config: AppConfig, since: datetime
) -> tuple[list[Project], bool]:
    """Projects submitted at or after ``since``, and whether the cap cut the fetch short."""
    cap = config.discovery.max_projects_fetched
    start = since.timestamp()
    found: list[Project] = []
    seen: set[int] = set()
    newest_first = True
    previous: int | None = None
    offset = 0
    while offset < cap:
        limit = min(PAGE_SIZE, cap - offset)
        page = reader.search_active_projects(
            skill_ids=config.discovery.skill_ids, limit=limit, offset=offset
        ).projects
        for project in page:
            # Projects posted during the fetch shift the pages, repeating some.
            if project.id in seen:
                continue
            seen.add(project.id)
            submitted = project.time_submitted
            newest_first = newest_first and (previous is None or submitted <= previous)
            previous = submitted
            if submitted >= start:
                found.append(project)
        past_the_window = newest_first and previous is not None and previous < start
        if len(page) < limit or past_the_window:
            return found, False
        offset += limit
    return found, True


def _decide(
    repo: Repository, project: Project, config: AppConfig, *, already_bid: bool
) -> str | None:
    """Store the project and the filter's decision; the skip code, or None to keep it."""
    try:
        # The client's country is unknown until the project is enriched, where the
        # excluded countries are checked.
        facts = project_facts(project, already_bid=already_bid, client_country=None)
    except UnusableProjectError:
        return UNUSABLE
    try:
        repo.upsert_project(project)
    except StoreError as error:
        # One project with a figure no column can hold must not fail every run.
        if error.error_class in _UNSTORABLE or (error.sqlstate or "").startswith(_ROW_FAULTS):
            return UNUSABLE
        raise
    reason = prefilter(facts, config)
    if reason is None:
        return None
    if reason is SkipReason.ALREADY_BID:
        repo.set_disposition(project.id, Disposition.BID_EXISTS)
    else:
        repo.set_disposition(project.id, Disposition.SKIPPED_FILTER, reason)
    return reason.value
