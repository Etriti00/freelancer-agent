"""Storing a bid draft from the owner's computer, as the laptop's role (fa_mcp).

The draft waits for the owner like any other. The laptop is outside the trust boundary
(ADR 0004), so nothing here is a control: the grants and triggers of the database decide
what it may store, and card, approval and submit check the draft again.
"""

from __future__ import annotations

import json
from collections.abc import Generator
from contextlib import closing, contextmanager
from dataclasses import astuple, dataclass, fields
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Final

from psycopg.rows import dict_row
from pydantic import SecretStr

from freelancer_agent.domain.content_hash import ApprovedContent
from freelancer_agent.domain.money import exact_minor, from_minor
from freelancer_agent.domain.pricing_policy import PriceBounds
from freelancer_agent.llm.types import CallRecorder
from freelancer_agent.store.connection import Connection, connect
from freelancer_agent.store.reading import LaptopReader, Row
from freelancer_agent.store.repository import (
    LIVE_BID_STATUSES,
    AnalysisRecord,
    DraftConflictError,
    Repository,
    in_transaction,
    require_storable,
)

# The database refuses less than 2 hours, counted a moment later than here.
MIN_TTL: Final = timedelta(hours=2, minutes=1)
# The numbers of the trigger drafts_laptop_limits, which decides.
MAX_WAITING: Final = 5
MAX_PER_DAY: Final = 20
# Tells the model calls of the laptop from those of the hourly run.
TRACE_PREFIX: Final = "mcp-"


class ProjectChangedError(Exception):
    """The project is no longer the one the bid was checked against."""


class LaptopLimitError(Exception):
    """The laptop has too many drafts; ``rule`` is the name the database has for it."""

    def __init__(self, rule: str) -> None:
        super().__init__(rule)
        self.rule = rule


@dataclass(frozen=True, slots=True)
class Version:
    """What price and text of a bid were made from. The hourly run reads a project again and
    again, so ``fetched_at`` changes without a reason to lose a bid. The exchange rate may
    move as well: the bid keeps its own, and submit checks the price once more."""

    status: str
    type: str
    currency: str
    budget_min_minor: int | None
    budget_max_minor: int | None
    title: str | None
    description: str | None

    @classmethod
    def of(cls, project: Row) -> Version:
        return cls(**{field.name: project[field.name] for field in fields(cls)})


@dataclass(frozen=True, slots=True)
class LaptopBid:
    """A bid that passed every check, with the limits its price was checked against."""

    project_id: int
    text: str
    amount_minor: int
    currency: str
    period_days: int
    bounds: PriceBounds
    usd_per_unit: Decimal
    injection_flag: bool
    ttl: timedelta
    # What the checks saw.
    version: Version
    # Of a price the models found: the hours its lower limit was made from, which submit
    # uses again, and what the price rules changed.
    hours_low: Decimal | None = None
    adjustments: tuple[str, ...] = ()


@contextmanager
def laptop_writer(url: SecretStr) -> Generator[LaptopWriter]:
    with closing(connect(url)) as connection:
        LaptopReader(connection).check_login()
        yield LaptopWriter(connection)


class LaptopWriter:
    def __init__(self, connection: Connection) -> None:
        self._db = connection

    def project_to_price(self, project_id: int) -> Row | None:
        def read() -> Row | None:
            with self._db.cursor(row_factory=dict_row) as cursor:
                return cursor.execute(
                    "SELECT id, type, currency, exchange_rate, budget_min_minor, budget_max_minor,"
                    " status, title, description, fetched_at, skill_ids, bid_count,"
                    " bid_avg_minor, submitted_at"
                    " FROM projects WHERE id = %s AND purged_at IS NULL",
                    (project_id,),
                ).fetchone()

        return in_transaction(self._db, "read_project", read)

    def check_free(self, project_id: int) -> None:
        """``DraftConflictError`` if the project has a bid already, ``LaptopLimitError`` if
        this login may not add one. The database decides when the draft is stored; asked
        first, this saves the cost of a text nobody can use."""

        def read() -> tuple[bool, int, int]:
            row = self._db.execute(
                "SELECT EXISTS (SELECT 1 FROM drafts WHERE project_id = %s AND kind = 'bid'"
                " AND status = ANY(%s)),"
                " count(*) FILTER (WHERE status = 'awaiting_approval'),"
                " count(*) FILTER (WHERE created_at > now() - interval '24 hours')"
                " FROM drafts WHERE source = 'mcp'",
                (project_id, [status.value for status in LIVE_BID_STATUSES]),
            ).fetchone()
            if row is None:
                raise RuntimeError("the statement returned no row")
            return row

        taken, waiting, recent = in_transaction(self._db, "read_drafts", read)
        if taken:
            raise DraftConflictError("the project already has a live bid draft")
        if waiting >= MAX_WAITING:
            raise LaptopLimitError("draft_laptop_waiting_limit")
        if recent >= MAX_PER_DAY:
            raise LaptopLimitError("draft_laptop_daily_limit")

    def spent_since(self, since: datetime) -> int:
        """What the model calls of this computer cost, in millionths of a dollar."""

        def read() -> int:
            row = self._db.execute(
                "SELECT coalesce(sum(cost_usd_micros), 0) FROM llm_calls"
                " WHERE created_at >= %s AND starts_with(trace_id, %s)",
                (since, TRACE_PREFIX),
            ).fetchone()
            return 0 if row is None else int(row[0])

        return in_transaction(self._db, "read_spend", read)

    @property
    def calls(self) -> CallRecorder:
        """Where the cost of a model call is written, and read for the budget of the day."""
        return Repository(self._db)

    def store_analysis(self, project_id: int, record: AnalysisRecord, *, trace_id: str) -> None:
        """Without the reason for the price, a column this login may not write.
        ``ProjectChangedError`` if the project was purged since it was read: what the
        models wrote about it must not outlive it. ``UnstorableTextError`` like the hourly run."""
        for name in ("complexity", "budget_realism", "competition_summary"):
            require_storable(getattr(record, name), name)
        for flag in record.red_flags:
            require_storable(flag, "red_flags")

        def work() -> None:
            stored = self._db.execute(
                "INSERT INTO project_analyses (project_id, fit_score, skill_overlap,"
                " est_hours_low, est_hours_high, complexity, worth_low_minor, worth_high_minor,"
                " budget_realism, competition_summary, red_flags, prompt_versions, trace_id)"
                " SELECT id, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s FROM projects"
                " WHERE id = %s AND purged_at IS NULL",
                (
                    record.fit_score,
                    record.skill_overlap,
                    record.est_hours_low,
                    record.est_hours_high,
                    record.complexity,
                    record.worth_low_minor,
                    record.worth_high_minor,
                    record.budget_realism,
                    record.competition_summary,
                    list(record.red_flags),
                    record.prompt_versions,
                    trace_id,
                    project_id,
                ),
            )
            if stored.rowcount != 1:
                raise ProjectChangedError

        in_transaction(self._db, "store_analysis", work)

    def store(self, bid: LaptopBid) -> tuple[str, datetime]:
        """The id of the new draft and when it expires. ``DraftConflictError`` if the
        project has a bid that waits or was sent, ``ProjectChangedError`` if it was
        changed, closed or purged since the bid was checked."""
        require_storable(bid.text, "text")

        def work() -> tuple[str, datetime]:
            row = self._db.execute(
                "INSERT INTO drafts (kind, project_id, source, injection_flag, expires_at)"
                " SELECT 'bid', id, 'mcp', %s, clock_timestamp() + %s FROM projects"
                " WHERE id = %s AND purged_at IS NULL"
                " AND (status, type, currency, budget_min_minor, budget_max_minor, title,"
                " description) IS NOT DISTINCT FROM (%s, %s, %s, %s, %s, %s, %s)"
                " RETURNING id::text, expires_at",
                (
                    bid.injection_flag,
                    max(bid.ttl, MIN_TTL),
                    bid.project_id,
                    *astuple(bid.version),
                ),
            ).fetchone()
            if row is None:
                raise ProjectChangedError
            draft_id, expires_at = row
            content_hash = ApprovedContent(
                kind="bid",
                target_id=bid.project_id,
                draft_id=draft_id,
                rev=1,
                amount=from_minor(bid.amount_minor),
                currency=bid.currency,
                period_days=bid.period_days,
                text=bid.text,
            ).content_hash()
            self._db.execute(
                "INSERT INTO draft_revisions (draft_id, rev, amount_minor, currency,"
                " period_days, text, content_hash, author, floor_minor, ceiling_minor,"
                " exchange_rate, hours_low_clamped, policy_adjustments)"
                " VALUES (%s, 1, %s, %s, %s, %s, %s, 'mcp', %s, %s, %s, %s, %s)",
                (
                    draft_id,
                    bid.amount_minor,
                    bid.currency,
                    bid.period_days,
                    bid.text,
                    content_hash,
                    exact_minor(bid.bounds.floor),
                    exact_minor(bid.bounds.ceiling),
                    bid.usd_per_unit,
                    bid.hours_low,
                    json.dumps(bid.adjustments),
                ),
            )
            details: dict[str, object] = {
                "rev": 1,
                "amount_minor": bid.amount_minor,
                "currency": bid.currency,
                "period_days": bid.period_days,
                "adjustments": list(bid.adjustments),
                "content_hash": content_hash,
            }
            # The database replaces the actor by the one its login stands for.
            self._db.execute(
                "INSERT INTO audit_log (actor, event, draft_id, project_id, details)"
                " VALUES ('mcp', 'draft_created', %s, %s, %s)",
                (draft_id, bid.project_id, json.dumps(details)),
            )
            return draft_id, expires_at

        return in_transaction(self._db, "store_draft", work)
