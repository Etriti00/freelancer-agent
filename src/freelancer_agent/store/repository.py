"""Data access for discovery and drafting (spec sections 4.5 and 5).

Every method runs on a connection the caller opened as the runner's login
(``fa_drafter``); the grants of 0001 and the guards of 0002 decide what it may
do, so this module never tries to enforce what the database already refuses.
Methods that write several rows run in one transaction (a savepoint when the
caller already has one open).

Decide, submit, token and reconcile access arrive with the services that need
them (spec delivery plan items 9 to 12).
"""

from __future__ import annotations

import json
from collections.abc import Collection
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Any, LiteralString

import psycopg
from psycopg import errors

from freelancer_agent.domain.content_hash import ApprovedContent, normalize_text
from freelancer_agent.domain.dispositions import Disposition
from freelancer_agent.domain.money import exact_minor, rounded_minor
from freelancer_agent.domain.pricing_policy import PolicyResult, ProjectType
from freelancer_agent.domain.transitions import DraftStatus
from freelancer_agent.freelancer.schemas import Project

Connection = psycopg.Connection[Any]

LIVE_BID_INDEX = "drafts_one_live_bid_per_project_idx"

# Drafts that may still spend a bid, or may already have spent one the live
# allowance does not show yet. Counting the uncertain ones too keeps the bid
# budget conservative: with six bids a month an overspend costs far more than a
# skipped draft.
BID_SPENDING_STATUSES = (
    DraftStatus.AWAITING_APPROVAL,
    DraftStatus.APPROVED,
    DraftStatus.SUBMITTING,
    DraftStatus.SUBMIT_UNKNOWN,
)


class DraftConflictError(Exception):
    """The project already has a live or sent bid draft."""


class RunKind(StrEnum):
    HOURLY = "hourly"
    EVENT = "event"
    RECONCILE = "reconcile"
    MCP_TASK = "mcp_task"


@dataclass(frozen=True, slots=True)
class ClientRecord:
    id: int
    username: str | None
    country: str | None
    rating: Decimal | None
    review_count: int | None
    payment_verified: bool | None


@dataclass(frozen=True, slots=True)
class AnalysisRecord:
    """Triage and value analysis; worth is in minor units of the project currency."""

    fit_score: int
    skill_overlap: Decimal
    est_hours_low: Decimal | None
    est_hours_high: Decimal | None
    complexity: str | None
    worth_low_minor: int | None
    worth_high_minor: int | None
    budget_realism: str | None
    competition_summary: str | None
    red_flags: tuple[str, ...]
    prompt_versions: str


@dataclass(frozen=True, slots=True)
class NewBidDraft:
    """Everything step 11 persists for one runner bid draft."""

    project_id: int
    project_type: ProjectType
    analysis: AnalysisRecord
    policy: PolicyResult
    period_days: int
    text: str
    injection_flag: bool
    ttl: timedelta
    trace_id: str


@dataclass(frozen=True, slots=True)
class CreatedDraft:
    draft_id: str
    analysis_id: str
    content_hash: str


@dataclass(frozen=True, slots=True)
class RuntimeState:
    paused: bool
    pause_reason: str | None
    last_discovery_watermark: datetime | None


@dataclass(frozen=True, slots=True)
class RunSummary:
    outcome: str
    capped: bool
    projects_seen: int
    projects_triaged: int
    drafts_created: int
    llm_cost_usd_micros: int
    error: str | None


class Repository:
    def __init__(self, connection: Connection) -> None:
        self._db = connection

    # Discovery -------------------------------------------------------------

    def upsert_client(self, client: ClientRecord) -> None:
        self._db.execute(
            "INSERT INTO clients (id, username, country, rating, review_count,"
            " payment_verified, fetched_at) VALUES (%s, %s, %s, %s, %s, %s, now())"
            " ON CONFLICT (id) DO UPDATE SET username = EXCLUDED.username,"
            " country = EXCLUDED.country, rating = EXCLUDED.rating,"
            " review_count = EXCLUDED.review_count,"
            " payment_verified = EXCLUDED.payment_verified, fetched_at = now()",
            (
                client.id,
                client.username,
                client.country,
                client.rating,
                client.review_count,
                client.payment_verified,
            ),
        )

    def upsert_project(self, project: Project, *, client_id: int | None = None) -> None:
        """Store or refresh a fetched project.

        A refresh updates what the API reports but never the runner's decision
        (disposition, skip reason) or when the project was first seen, and never
        writes text or a client back into a purged project.
        """
        budget_max = project.budget.maximum
        bid_avg = project.bid_stats.bid_avg
        self._db.execute(
            "INSERT INTO projects (id, client_id, title, description, type,"
            " budget_min_minor, budget_max_minor, currency, exchange_rate, skill_ids,"
            " bid_count, bid_avg_minor, submitted_at, status)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
            " ON CONFLICT (id) DO UPDATE SET"
            " client_id = CASE WHEN projects.purged_at IS NULL"
            "   THEN coalesce(EXCLUDED.client_id, projects.client_id) END,"
            " title = CASE WHEN projects.purged_at IS NULL THEN EXCLUDED.title END,"
            " description = CASE WHEN projects.purged_at IS NULL"
            "   THEN EXCLUDED.description END,"
            " type = EXCLUDED.type, budget_min_minor = EXCLUDED.budget_min_minor,"
            " budget_max_minor = EXCLUDED.budget_max_minor, currency = EXCLUDED.currency,"
            " exchange_rate = EXCLUDED.exchange_rate, skill_ids = EXCLUDED.skill_ids,"
            " bid_count = EXCLUDED.bid_count, bid_avg_minor = EXCLUDED.bid_avg_minor,"
            " submitted_at = EXCLUDED.submitted_at, status = EXCLUDED.status,"
            " fetched_at = now()",
            (
                project.id,
                client_id,
                project.title,
                project.description,
                project.type,
                rounded_minor(project.budget.minimum),
                None if budget_max is None else rounded_minor(budget_max),
                project.currency.code,
                project.currency.exchange_rate,
                [job.id for job in project.jobs],
                project.bid_stats.bid_count,
                None if bid_avg is None else rounded_minor(bid_avg),
                datetime.fromtimestamp(project.time_submitted, UTC),
                project.status,
            ),
        )

    def dispositions(self, project_ids: Collection[int]) -> dict[int, Disposition]:
        """The stored disposition of each known project among ``project_ids``."""
        if not project_ids:
            return {}
        rows = self._db.execute(
            "SELECT id, disposition FROM projects WHERE id = ANY(%s)", (list(project_ids),)
        ).fetchall()
        return {project_id: Disposition(value) for project_id, value in rows}

    def set_disposition(
        self, project_id: int, disposition: Disposition, skip_reason: str | None = None
    ) -> None:
        updated = self._db.execute(
            "UPDATE projects SET disposition = %s, skip_reason = %s WHERE id = %s",
            (disposition.value, skip_reason, project_id),
        ).rowcount
        if updated != 1:
            raise LookupError(f"project {project_id} is not stored")

    # Bid allowance ---------------------------------------------------------

    def drafts_pending(self) -> int:
        """Bid drafts that may still spend a bid (``BID_SPENDING_STATUSES``)."""
        return self._count(
            "SELECT count(*) FROM drafts WHERE kind = 'bid' AND status = ANY(%s)",
            ([status.value for status in BID_SPENDING_STATUSES],),
        )

    def drafts_created_since(self, since: datetime) -> int:
        """Runner drafts created at or after ``since`` (the daily cap)."""
        return self._count(
            "SELECT count(*) FROM drafts WHERE source = 'runner' AND created_at >= %s",
            (since,),
        )

    def _count(self, query: LiteralString, params: tuple[object, ...]) -> int:
        value = self._first(query, params)
        if not isinstance(value, int):
            raise TypeError(f"expected an integer count, got {type(value).__name__}")
        return value

    # Drafting --------------------------------------------------------------

    def create_bid_draft(self, new: NewBidDraft) -> CreatedDraft:
        """Persist analysis, draft, revision 1, disposition and audit together.

        Creates no approval tokens: those are minted only when a card is sent.
        Raises ``DraftConflictError`` when the project already has a live bid draft.
        """
        text = normalize_text(new.text)
        policy = new.policy
        hours = policy.bounds.hours_used if new.project_type is ProjectType.FIXED else None
        try:
            with self._db.transaction():
                analysis_id = self._insert_analysis(new)
                draft_id = self._scalar(
                    "INSERT INTO drafts (kind, project_id, source, injection_flag, expires_at)"
                    " VALUES ('bid', %s, 'runner', %s, now() + %s) RETURNING id::text",
                    (new.project_id, new.injection_flag, new.ttl),
                )
                content_hash = ApprovedContent(
                    kind="bid",
                    target_id=new.project_id,
                    draft_id=draft_id,
                    rev=1,
                    amount=policy.amount,
                    currency=policy.currency,
                    period_days=new.period_days,
                    text=text,
                ).content_hash()
                self._db.execute(
                    "INSERT INTO draft_revisions (draft_id, rev, amount_minor, currency,"
                    " period_days, text, content_hash, author, floor_minor, ceiling_minor,"
                    " exchange_rate, hours_low_clamped, policy_adjustments)"
                    " VALUES (%s, 1, %s, %s, %s, %s, %s, 'llm', %s, %s, %s, %s, %s)",
                    (
                        draft_id,
                        exact_minor(policy.amount),
                        policy.currency,
                        new.period_days,
                        text,
                        content_hash,
                        exact_minor(policy.bounds.floor),
                        exact_minor(policy.bounds.ceiling),
                        policy.usd_per_unit,
                        hours,
                        json.dumps(list(policy.adjustments)),
                    ),
                )
                self.set_disposition(new.project_id, Disposition.DRAFTED)
                self.record_audit(
                    "draft_created",
                    draft_id=draft_id,
                    project_id=new.project_id,
                    trace_id=new.trace_id,
                    details={
                        "rev": 1,
                        "content_hash": content_hash,
                        "amount_minor": exact_minor(policy.amount),
                        "currency": policy.currency,
                        "period_days": new.period_days,
                        "adjustments": list(policy.adjustments),
                    },
                )
        except errors.UniqueViolation as exc:
            if exc.diag.constraint_name == LIVE_BID_INDEX:
                raise DraftConflictError(
                    f"project {new.project_id} already has a live bid draft"
                ) from exc
            raise
        return CreatedDraft(draft_id=draft_id, analysis_id=analysis_id, content_hash=content_hash)

    def _insert_analysis(self, new: NewBidDraft) -> str:
        analysis = new.analysis
        return self._scalar(
            "INSERT INTO project_analyses (project_id, fit_score, skill_overlap,"
            " est_hours_low, est_hours_high, complexity, worth_low_minor, worth_high_minor,"
            " budget_realism, competition_summary, red_flags, prompt_versions, trace_id)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id::text",
            (
                new.project_id,
                analysis.fit_score,
                analysis.skill_overlap,
                analysis.est_hours_low,
                analysis.est_hours_high,
                analysis.complexity,
                analysis.worth_low_minor,
                analysis.worth_high_minor,
                analysis.budget_realism,
                analysis.competition_summary,
                list(analysis.red_flags),
                analysis.prompt_versions,
                new.trace_id,
            ),
        )

    def _scalar(self, query: LiteralString, params: tuple[object, ...]) -> str:
        return str(self._first(query, params))

    def _first(self, query: LiteralString, params: tuple[object, ...]) -> object:
        """First column of the one row that count(*) or INSERT ... RETURNING yields."""
        row = self._db.execute(query, params).fetchone()
        if row is None:
            raise RuntimeError("the statement returned no row")
        return row[0]

    # Audit -----------------------------------------------------------------

    def record_audit(
        self,
        event: str,
        *,
        draft_id: str | None = None,
        project_id: int | None = None,
        trace_id: str | None = None,
        details: dict[str, object] | None = None,
    ) -> None:
        """Append an audit row. The database sets the actor from the login's group;
        ``details`` must hold ids, hashes, prices and decisions only, never free text."""
        self._db.execute(
            "INSERT INTO audit_log (actor, event, draft_id, project_id, trace_id, details)"
            " VALUES ('runner', %s, %s, %s, %s, %s)",
            (event, draft_id, project_id, trace_id, json.dumps(details or {})),
        )

    # Runtime state and runs ------------------------------------------------

    def runtime_state(self) -> RuntimeState:
        row = self._db.execute(
            "SELECT paused, pause_reason, last_discovery_watermark FROM runtime_state WHERE id = 1"
        ).fetchone()
        if row is None:
            raise LookupError("runtime_state has no row; run the migrations")
        return RuntimeState(paused=row[0], pause_reason=row[1], last_discovery_watermark=row[2])

    def advance_watermark(self, to: datetime) -> None:
        """Move the discovery watermark forward; an older value is ignored."""
        if to.tzinfo is None:
            raise ValueError("the watermark must be timezone aware")
        self._db.execute(
            "UPDATE runtime_state SET last_discovery_watermark = %s WHERE id = 1"
            " AND (last_discovery_watermark IS NULL OR last_discovery_watermark < %s)",
            (to, to),
        )

    def start_run(self, kind: RunKind, github_run_id: int | None) -> str:
        return self._scalar(
            "INSERT INTO runs (kind, github_run_id) VALUES (%s, %s) RETURNING id::text",
            (kind.value, github_run_id),
        )

    def finish_run(self, run_id: str, summary: RunSummary) -> None:
        updated = self._db.execute(
            "UPDATE runs SET finished_at = now(), outcome = %s, capped = %s,"
            " projects_seen = %s, projects_triaged = %s, drafts_created = %s,"
            " llm_cost_usd_micros = %s, error = %s WHERE id = %s AND finished_at IS NULL",
            (
                summary.outcome,
                summary.capped,
                summary.projects_seen,
                summary.projects_triaged,
                summary.drafts_created,
                summary.llm_cost_usd_micros,
                summary.error,
                run_id,
            ),
        ).rowcount
        if updated != 1:
            raise LookupError(f"run {run_id} does not exist or already finished")
