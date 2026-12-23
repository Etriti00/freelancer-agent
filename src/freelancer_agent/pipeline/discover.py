"""Bid allowance and project discovery (spec 4.5, steps 3 to 5): no model calls.

Discovery fetches the projects posted since the last watermark, drops the ones
already decided, applies the deterministic filter and stores what it decided, so
only plausible projects ever reach a paid model call.

Two facts about the API are not documented, and both are handled so that being
wrong about them costs a skipped draft, never an overspent bid or a lost project:

* How the allowance refills. Every bid of the last ``ALLOWANCE_WINDOW`` counts as
  spent, retracted ones included. The window is longer than any month, so the
  remaining count is not too high for an allowance that resets monthly or refills
  faster than that.
* The order of the search results. The fetch stops at the window's start only
  while everything seen so far was newest first; otherwise it reads on to the end
  or to the cap. A fetch cut short by the cap moves the watermark only if it was
  newest first: what it missed is then older than all it read, and holding the
  watermark would only make every later run hit the cap as well.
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

ALLOWANCE_WINDOW: Final = timedelta(days=32)
# Projects can appear in the search a little after their submit time.
WATERMARK_OVERLAP: Final = timedelta(minutes=15)
# How far back the first run looks, before any watermark exists.
FIRST_RUN_WINDOW: Final = timedelta(hours=24)
PAGE_SIZE: Final = 100
# Pages overlap, so projects that leave the listing between two requests (awarded
# or closed) do not shift unread ones past the next offset. If more left than that,
# the pages share no project and the watermark is held.
PAGE_OVERLAP: Final = 5

# Only counted here: such a project has no row that could hold the reason.
UNUSABLE: Final = SkipReason.UNUSABLE.value
UNSTORABLE: Final = frozenset({"amount_out_of_range", "time_out_of_range"})
# SQLSTATE classes "data exception" and "integrity constraint violation": the
# row is at fault, not the database.
_ROW_FAULTS: Final = ("22", "23")
# This many refused projects, outnumbering the good ones, point at our schema or
# the API having changed, not at odd projects.
_MIN_SYSTEMIC: Final = 3


class DiscoveryReader(Protocol):
    def get_self(self) -> SelfUser: ...

    def own_bids(self, bidder_id: int, *, project_ids: Sequence[int] = ()) -> BidPage: ...

    def search_active_projects(
        self, *, skill_ids: Sequence[int], limit: int = 50, offset: int = 0
    ) -> ProjectPage: ...


class SystemicFaultError(Exception):
    """Most projects were refused, so something changed; carries what was found out."""

    def __init__(self, message: str, *, seen: int, capped: bool, faults: Mapping[str, int]) -> None:
        super().__init__(message)
        self.seen = seen
        self.capped = capped
        self.faults = faults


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
    # Readable projects inside the window, whatever became of them.
    seen: int
    # Projects this run dropped, by ``SkipReason`` value or ``UNUSABLE``.
    skipped: Mapping[str, int]
    # Rows the database refused, by sqlstate and constraint or column name; they
    # are part of the ``UNUSABLE`` count.
    faults: Mapping[str, int]
    # Search entries that did not match the API schema, on every page read. They
    # have no usable id or submit time, so this may include entries outside the
    # window or repeated by the page overlap; not part of ``seen`` or ``skipped``.
    rejected: int
    capped: bool
    # Where the watermark may move once every candidate is processed or can be
    # found again in the store; None when nothing usable was found, when projects
    # may have slipped between two pages, or when the fetch was capped without
    # being newest first.
    watermark: datetime | None


@dataclass(frozen=True, slots=True)
class _Fetched:
    projects: list[Project]
    # Readable projects, those outside the window included, like ``rejected``.
    readable: int
    rejected: int
    capped: bool
    # Nothing newer than the oldest project read can have been missed.
    settled: bool


def bid_allowance(reader: DiscoveryReader, config: AppConfig, now: datetime) -> BidAllowance:
    """The bids that can still be spent, and the projects that already have one."""
    user = reader.get_self()
    limit = bid_limit(user, config)
    bids = reader.own_bids(user.id)
    return BidAllowance(bids_left(limit, bids, now), projects_already_bid(bids))


def bid_limit(user: SelfUser, config: AppConfig) -> int:
    if user.membership_package is None:
        raise AllowanceUnknownError("the account reports no membership package")
    return min(user.membership_package.bid_limit, config.caps.bid_allowance)


def bids_left(limit: int, bids: BidPage, now: datetime) -> int:
    """``bids`` are all of the owner's: a retracted one was spent as well."""
    window_start = (now - ALLOWANCE_WINDOW).timestamp()
    spent = sum(bid.time_submitted >= window_start for bid in bids.bids)
    return max(0, limit - spent)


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
    fetched = _fetch(reader, config, since)
    projects = fetched.projects
    known = repo.dispositions([project.id for project in projects])
    candidates: list[Project] = []
    skipped: Counter[str] = Counter()
    faults: Counter[str] = Counter()
    newest: int | None = None
    for project in projects:
        if not runner_may_draft(known.get(project.id)):
            newest = max(newest or 0, project.time_submitted)
            continue
        try:
            reason = _decide(repo, project, config, already_bid=project.id in already_bid)
        except StoreError as error:
            if not (error.sqlstate or "").startswith(_ROW_FAULTS):
                raise
            # One project with a figure no column can hold must not fail every run.
            faults[f"{error.sqlstate}:{error.constraint or error.column or ''}"] += 1
            skipped[UNUSABLE] += 1
            continue
        if reason != UNUSABLE:
            newest = max(newest or 0, project.time_submitted)
        if reason is None:
            candidates.append(project)
        else:
            skipped[reason] += 1
    _check_systemic(fetched, faults, unusable=skipped[UNUSABLE])
    return Discovery(
        candidates=tuple(candidates),
        seen=len(projects),
        skipped=skipped,
        faults=faults,
        rejected=fetched.rejected,
        capped=fetched.capped,
        # A submit time in the future would hide every project posted until then.
        watermark=None
        if newest is None or not fetched.settled
        else datetime.fromtimestamp(min(newest, now.timestamp()), UTC),
    )


def _check_systemic(fetched: _Fetched, faults: Counter[str], *, unusable: int) -> None:
    """Fail the run, holding the watermark, instead of skipping nearly everything.

    The database only sees projects inside the window, so its refusals are judged
    against those. An entry the API schema refused has no readable submit time, so
    all refusals together are judged against every project read. A project decided
    before counts as good in both.
    """
    codes = sorted(faults) + (["schema"] if fetched.rejected else [])
    for refused, judged in (
        (faults.total(), len(fetched.projects)),
        (faults.total() + fetched.rejected, fetched.readable),
    ):
        good = judged - unusable
        if refused >= _MIN_SYSTEMIC and refused > good:
            raise SystemicFaultError(
                f"{refused} projects refused, {good} usable ({', '.join(codes)})",
                seen=len(fetched.projects),
                capped=fetched.capped,
                faults=faults + Counter(schema=fetched.rejected),
            )


def _fetch(reader: DiscoveryReader, config: AppConfig, since: datetime) -> _Fetched:
    """Projects submitted at or after ``since``, read page by page up to the cap."""
    cap = config.discovery.max_projects_fetched
    start = since.timestamp()
    found: list[Project] = []
    seen: set[int] = set()
    newest_first = True
    joined = True
    previous: int | None = None
    rejected = 0
    offset = 0
    while True:
        limit = min(PAGE_SIZE, cap - offset)
        page = reader.search_active_projects(
            skill_ids=config.discovery.skill_ids, limit=limit, offset=offset
        )
        rejected += page.rejected
        joined = joined and (offset == 0 or any(p.id in seen for p in page.projects))
        for project in page.projects:
            # The overlap, and projects posted during the fetch, repeat some.
            if project.id in seen:
                continue
            seen.add(project.id)
            submitted = project.time_submitted
            newest_first = newest_first and (previous is None or submitted <= previous)
            previous = submitted
            if submitted >= start:
                found.append(project)
        past_the_window = newest_first and previous is not None and previous < start
        complete = len(page.projects) + page.rejected < limit or past_the_window
        if complete or offset + limit >= cap:
            return _Fetched(
                found,
                readable=len(seen),
                rejected=rejected,
                capped=not complete,
                settled=joined and (complete or newest_first),
            )
        offset += limit - PAGE_OVERLAP


def _decide(
    repo: Repository, project: Project, config: AppConfig, *, already_bid: bool
) -> str | None:
    """Store the project and the filter's decision; the skip code, or None to keep it.

    A row the database refuses leaves as its ``StoreError``.
    """
    try:
        # The client's country is unknown until the project is enriched, where the
        # excluded countries are checked.
        facts = project_facts(project, already_bid=already_bid, client_country=None)
    except UnusableProjectError:
        return UNUSABLE
    try:
        repo.upsert_project(project)
    except StoreError as error:
        if error.error_class in UNSTORABLE:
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
