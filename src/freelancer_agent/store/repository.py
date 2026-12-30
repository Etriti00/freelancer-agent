"""Data access for discovery and drafting (spec sections 4.5 and 5).

Every method runs on a connection the caller opened as the runner's login
(``fa_drafter``), except that decide (``fa_approver``) also reads cards and
mints their tokens; the grants of 0001 and the guards of 0002 decide what it may
do, so this module never tries to enforce what the database already refuses.

Every method runs in its own transaction (a savepoint when the caller already has
one open), so one failed statement never poisons the rest of a run. Database
errors leave as ``StoreError`` carrying only the operation, sqlstate and
constraint name: psycopg's own message quotes the failing row, which holds client
text that must not reach logs or ``runs.error`` (spec sections 5 and 9).

Card reads and approval token minting serve the cards service (plan item 9);
``open_bid_drafts`` and ``move_draft`` serve reconcile (item 10). What decide and
submit need is in ``decisions`` and ``submits``.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Collection, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Any, Final, LiteralString, Protocol, cast

import psycopg
from psycopg import errors, sql
from psycopg.rows import dict_row

from freelancer_agent.domain.content_hash import ApprovedContent, normalize_text
from freelancer_agent.domain.dispositions import Disposition
from freelancer_agent.domain.money import exact_minor, rounded_minor
from freelancer_agent.domain.pricing_policy import PolicyResult, ProjectType
from freelancer_agent.domain.selection import SkipReason
from freelancer_agent.domain.transitions import (
    DraftStatus,
    Reason,
    TransitionContext,
    check_transition,
)
from freelancer_agent.freelancer.schemas import Project
from freelancer_agent.llm.types import LlmCallRecord

Connection = psycopg.Connection[Any]

# Lock order, for every transaction that takes more than one of these: the project,
# then the draft, then its tokens. ``create_bid_draft`` holds the project while its
# insert may wait for a draft, so taking a draft first can deadlock. The tokens that
# pause and resume belong to no draft; ``runtime_state`` comes before them.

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

# A project gets no second bid draft while one of these exists. They are the ones of
# the index drafts_one_live_bid_per_project_idx.
LIVE_BID_STATUSES = (*BID_SPENDING_STATUSES, DraftStatus.SUBMITTED)
_LIVE_BID: Final = [status.value for status in LIVE_BID_STATUSES]
# The runner drafts no project with one of these: a rejection of the owner is final.
_NO_NEW_DRAFT: Final = [*_LIVE_BID, DraftStatus.REJECTED.value]
# How far the clocks of Freelancer and of the database may differ.
_CLOCK_SKEW: Final = timedelta(hours=1)
# How long the check before a draft waits for a laptop draft that is being stored.
_PROBE_WAIT: Final = "500ms"

# An original submit can still be on the wire about 3.5 minutes after its claim
# (spec section 5, step 4); a claim this old can no longer reach Freelancer.
CLAIM_STALLED_AFTER = timedelta(minutes=10)

# An approval starts its own submit run; after this long that run was lost.
SUBMIT_OVERDUE_AFTER = timedelta(minutes=5)

# What a draft's move says about its project. A closed project and a placed bid
# are facts about the project itself; an expiry only settles the project of a
# runner draft, so a laptop draft that lapses never takes one from the runner.
_PROJECT_FACTS = {
    Reason.PROJECT_CLOSED: Disposition.CLOSED,
    Reason.OWN_BID_FOUND: Disposition.BID_SUBMITTED,
    Reason.BID_PLACED: Disposition.BID_SUBMITTED,
}
_DRAFT_LAPSED = frozenset({Reason.DRAFT_TTL, Reason.APPROVAL_EXPIRED})

# The only moves reconcile makes. Claiming, card refusals and the rest write more
# than ``move_draft`` does and have their own methods.
_RECONCILE_REASONS = frozenset(
    {
        Reason.PROJECT_CLOSED,
        Reason.OWN_BID_FOUND,
        *_DRAFT_LAPSED,
        Reason.OUTCOME_UNKNOWN,
        Reason.PROVEN_ABSENT,
        Reason.RETRY_EXHAUSTED,
    }
)
_CLAIMED = frozenset({DraftStatus.SUBMITTING, DraftStatus.SUBMIT_UNKNOWN})

# Audit details and run errors hold codes, ids, hashes, amounts and decisions,
# never free text (spec section 5): strings are limited to this shape.
_CODE = re.compile(r"^[A-Za-z0-9_.:>+-]{0,128}$")


@dataclass(frozen=True, slots=True)
class _Failure:
    """What may be kept of a failed operation: names and codes, never values."""

    error_class: str
    sqlstate: str | None = None
    constraint: str | None = None
    table: str | None = None
    column: str | None = None
    # Only for connection level errors without a sqlstate (a dropped connection,
    # an SSL failure): the known phrases from CONNECTION_PHRASES found in the
    # message, never the message itself.
    detail: str | None = None


# A lock not granted, a statement out of time, a serialization failure, a deadlock; and
# by class, a value or a constraint (22, 23), which is also how the triggers refuse.
_ONE_ROW: Final = frozenset({"55P03", "57014", "40001", "40P01"})
_BAD_VALUE: Final = frozenset({"22", "23"})


class StoreError(Exception):
    """A database operation failed; carries no row content and no chained error.

    The underlying error is dropped, not only hidden, because PostgreSQL quotes
    the failing row in its message and Python keeps it reachable through
    ``__context__`` otherwise.
    """

    def __init__(self, operation: str, failure: _Failure) -> None:
        super().__init__(
            f"{operation} failed ({failure.error_class}, sqlstate {failure.sqlstate},"
            f" constraint {failure.constraint}, table {failure.table},"
            f" column {failure.column})" + ("" if failure.detail is None else f": {failure.detail}")
        )
        self.operation = operation
        self.error_class = failure.error_class
        self.sqlstate = failure.sqlstate
        self.constraint = failure.constraint
        self.table = failure.table
        self.column = failure.column
        self.detail = failure.detail

    @property
    def about_one_row(self) -> bool:
        """Whether only this row is refused, so that work on the others may go on.

        False for a lost connection, a missing grant or a wrong schema: whatever
        comes next would fail too, and the run must say so.
        """
        code = self.sqlstate or ""
        return code in _ONE_ROW or code[:2] in _BAD_VALUE


class UnstorableTextError(ValueError):
    """Model output holds characters PostgreSQL cannot store: a rejected generation."""


class DraftConflictError(Exception):
    """The project already has a live or sent bid draft."""


class ProjectNotDraftableError(DraftConflictError):
    """The project is no longer ``new``, the owner rejected a draft of it, or its
    currency or type differ from the draft."""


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
    # The value analyst's "why this price" for the card; None when no value
    # analysis wrote one.
    price_rationale: str | None = None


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

    def __post_init__(self) -> None:
        if self.ttl <= timedelta(0):
            raise ValueError("ttl must be positive")


@dataclass(frozen=True, slots=True)
class CreatedDraft:
    draft_id: str
    analysis_id: str
    content_hash: str


@dataclass(frozen=True, slots=True)
class CardClient:
    username: str | None
    country: str | None
    rating: Decimal | None
    review_count: int | None
    payment_verified: bool | None


@dataclass(frozen=True, slots=True)
class CardAnalysis:
    """The analysis the runner drafted from; worth in minor units of the project currency."""

    fit_score: int
    worth_low_minor: int | None
    worth_high_minor: int | None
    est_hours_low: Decimal | None
    est_hours_high: Decimal | None
    red_flags: tuple[str, ...]
    price_rationale: str | None


@dataclass(frozen=True, slots=True)
class CardSource:
    """Everything a bid draft's card shows, as stored; amounts in minor units.

    ``amount_minor`` and ``floor_minor`` are in the revision's ``currency``; the
    budget, average bid and analysis worth are in ``project_currency``. The
    runner keeps the two equal, but an MCP draft is not held to that by the
    schema, so the cards service compares them before showing one currency.
    """

    draft_id: str
    status: DraftStatus
    rev: int
    content_hash: str
    text: str
    amount_minor: int
    currency: str
    period_days: int
    floor_minor: int
    ceiling_minor: int
    # "runner" or "mcp": an MCP revision's floor, ceiling and adjustments were
    # written by the laptop, outside the trust boundary, and are shown as unverified.
    source: str
    adjusted: bool
    injection_flag: bool
    telegram_message_id: int | None
    project_id: int
    title: str
    project_type: ProjectType
    project_currency: str
    budget_min_minor: int
    budget_max_minor: int | None
    bid_count: int
    bid_avg_minor: int | None
    client: CardClient | None
    analysis: CardAnalysis | None


class DraftNotAwaitingError(Exception):
    """The draft is no longer awaiting approval on that revision, or it expired."""


@dataclass(frozen=True, slots=True)
class RuntimeState:
    paused: bool
    pause_reason: str | None
    last_discovery_watermark: datetime | None


@dataclass(frozen=True, slots=True)
class RunSummary:
    """``outcome`` and ``error`` are codes (for example ``store:23514``), never messages."""

    outcome: str
    capped: bool
    projects_seen: int
    projects_triaged: int
    drafts_created: int
    llm_cost_usd_micros: int
    error: str | None

    def __post_init__(self) -> None:
        for name, value in (("outcome", self.outcome), ("error", self.error)):
            if value is not None and not (value and _CODE.fullmatch(value)):
                raise ValueError(f"{name} must be a short code, not free text")


def _check_audit_value(value: object) -> None:
    if value is None or isinstance(value, bool | int):
        return
    if isinstance(value, str):
        if not _CODE.fullmatch(value):
            raise ValueError("audit details may hold codes, ids and hashes, not free text")
        return
    if isinstance(value, list | tuple):
        for item in cast("list[object] | tuple[object, ...]", value):
            _check_audit_value(item)
        return
    raise ValueError(f"audit details may not hold {type(value).__name__} values")


def _check_code(value: str, name: str) -> None:
    if not value or not _CODE.fullmatch(value):
        raise ValueError(f"{name} must be a short code, not free text")


def _check_audit_details(details: dict[str, object]) -> None:
    for key, value in details.items():
        _check_audit_value(key)
        _check_audit_value(value)


# Connection level errors carry libpq's buffer, which may also hold a server
# error from the same query (and server errors quote rows, in any language, with
# or without a severity label, which psycopg strips). Filtering that text can
# always miss a shape, so the detail is built only from these fixed phrases of
# libpq, psycopg and the operating system: it can never contain anything else.
CONNECTION_PHRASES = (
    "the connection is closed",
    "the connection is lost",
    "connection socket closed",
    "no connection to the server",
    "server closed the connection unexpectedly",
    "SSL connection has been closed unexpectedly",
    "SSL SYSCALL error",
    "EOF detected",
    # OpenSSL 3 reports an abrupt close (for example by a proxy) this way.
    "unexpected eof while reading",
    "decryption failed or bad record mac",
    "could not receive data from server",
    "could not send data to server",
    "lost synchronization with server",
    "timeout expired",
    # Socket error texts: the operating system's on Linux, libpq's own table on
    # Windows (which uses these words for the Winsock codes); Broken pipe occurs
    # only on Linux, since Winsock has no EPIPE.
    "Connection reset by peer",
    "Connection refused",
    "Connection timed out",
    "Broken pipe",
    "Software caused connection abort",
)


def connection_detail(message: str) -> str | None:
    """The known connection phrases found in ``message``, or None if there are none.

    Only constants from ``CONNECTION_PHRASES`` are ever returned, so the result
    cannot carry row data whatever the message holds; an unknown wording loses
    the diagnostic, never leaks it.
    """
    found = [phrase for phrase in CONNECTION_PHRASES if phrase in message]
    return "; ".join(found) or None


def store_failure(error: psycopg.Error) -> _Failure:
    """What may be kept of ``error``: codes and names, never its message."""
    connection_level = error.sqlstate is None and isinstance(
        error, psycopg.OperationalError | psycopg.InterfaceError
    )
    return _Failure(
        type(error).__name__,
        error.sqlstate,
        error.diag.constraint_name,
        error.diag.table_name,
        error.diag.column_name,
        connection_detail(str(error)) if connection_level else None,
    )


def require_aware(moment: datetime, name: str) -> None:
    if moment.tzinfo is None:
        raise ValueError(f"{name} must be timezone aware")


def _storable(text: str | None) -> str | None:
    """Client text PostgreSQL can store: no NUL characters and no lone surrogates.

    Both arrive validly through JSON; either would make the row unstorable, so the
    project could never be skipped or deduplicated and every run would retry it.
    """
    if text is None:
        return None
    without_nul = text.replace("\x00", "")
    return without_nul.encode("utf-16", "surrogatepass").decode("utf-16", "replace")


def _require_storable(value: str | None, name: str) -> None:
    """Refuse model output PostgreSQL cannot store, instead of rewriting it.

    The proposal text is what the owner approves by hash, so it is never altered
    after the fact; the caller decides what to do with an unusable generation.
    """
    if value is not None and _storable(value) != value:
        raise UnstorableTextError(f"{name} contains NUL or unpaired surrogate characters")


_SKIPPED = frozenset({Disposition.SKIPPED_FILTER, Disposition.SKIPPED_LOW_FIT})

# At most this many cards are sent in one pass, so a backlog cannot hold a run.
MAX_CARDS_PER_PASS = 20

# A question of the owner's edit that nobody can or will answer: its time is over, or the
# job that asked died before it knew the message. Sending one takes less than 10 minutes.
_LEFT_BEHIND: Final = sql.SQL(
    "consumed_at IS NULL AND (pending_prompts.expires_at <= clock_timestamp()"
    " OR (prompt_message_id IS NULL"
    " AND pending_prompts.created_at <= clock_timestamp() - interval '10 minutes'))"
)

# The token actions of a draft card (the approval_tokens CHECK also allows the
# pause and resume of control cards, which are not minted through a draft).
_DRAFT_TOKEN_ACTIONS = frozenset({"approve", "edit_price", "edit_text", "reject"})

# Read by column name in Repository.card_source. The analysis is the one the
# runner wrote with the draft (drafts.analysis_id), never the project's newest:
# fa_mcp may insert analyses for any project (migration 0003).
_CARD_SOURCE_SQL: LiteralString = """
SELECT d.id::text AS draft_id, d.status, d.current_rev, r.content_hash, r.text,
    r.amount_minor, r.currency, r.period_days, r.floor_minor, r.ceiling_minor, d.source,
    -- fa_mcp writes this column and may store any JSON: anything but an empty list
    -- counts as adjusted, and none of it can make the query fail.
    r.policy_adjustments <> '[]'::jsonb AS adjusted,
    d.injection_flag, d.telegram_message_id,
    p.id AS project_id, p.title, p.type, p.currency AS project_currency,
    p.budget_min_minor, p.budget_max_minor,
    p.bid_count, p.bid_avg_minor, p.purged_at,
    c.id AS client_id, c.username, c.country, c.rating, c.review_count, c.payment_verified,
    a.fit_score, a.worth_low_minor, a.worth_high_minor, a.est_hours_low, a.est_hours_high,
    a.red_flags, a.price_rationale
FROM drafts d
JOIN draft_revisions r ON r.draft_id = d.id AND r.rev = d.current_rev
JOIN projects p ON p.id = d.project_id
LEFT JOIN clients c ON c.id = p.client_id
LEFT JOIN project_analyses a ON a.id = d.analysis_id AND a.project_id = d.project_id
WHERE d.id = %s AND d.kind = 'bid'
"""


@dataclass(frozen=True, slots=True)
class OpenDraft:
    """An unfinished bid draft as reconcile read it; ``move_draft`` acts only on this state."""

    draft_id: str
    project_id: int
    status: DraftStatus
    from_runner: bool
    approved_at: datetime | None
    claimed_at: datetime | None
    unknown_recoveries: int
    # Waited for the owner, since the owner's approval, or (an unknown outcome)
    # since the claim, longer than allowed.
    lapsed: bool
    # Its submit can no longer reach Freelancer. Until then a bid that cannot be seen
    # proves nothing, also for a submit that reported its unknown outcome itself.
    stalled: bool
    # Approved long enough ago that the submit run the approval started was lost.
    overdue: bool


class MovingDraft(Protocol):
    """What is needed to write a move, whoever read the draft."""

    @property
    def draft_id(self) -> str: ...
    @property
    def project_id(self) -> int: ...
    @property
    def status(self) -> DraftStatus: ...
    @property
    def claimed_at(self) -> datetime | None: ...


def in_transaction[T](db: Connection, operation: str, work: Callable[[], T]) -> T:
    """Run ``work`` in its own transaction and translate database failures.

    Inside a transaction the caller has open it is a savepoint.

    The ``StoreError`` is raised after the ``try`` statement, where no exception
    is being handled, so it carries no ``__context__``: the original error and
    its message (which quotes the failing row) are gone, not only hidden.
    """
    failure: _Failure | None = None
    try:
        with db.transaction():
            return work()
        # Reached only if the block swallowed psycopg.Rollback, which no work
        # raises; fail loudly rather than return nothing.
        raise RuntimeError(f"{operation} was rolled back without a result")
    except psycopg.Error as exc:
        diag = exc.diag
        if isinstance(exc, errors.UniqueViolation) and diag.constraint_name == LIVE_BID_INDEX:
            failure = _Failure("live_bid_conflict")
        else:
            failure = store_failure(exc)
    except UnicodeError as exc:  # parameter adaptation; the message quotes the value
        failure = _Failure(type(exc).__name__)
    if failure.error_class == "live_bid_conflict":
        raise DraftConflictError("the project already has a live bid draft")
    raise StoreError(operation, failure)


class Repository:
    def __init__(self, connection: Connection) -> None:
        self._db = connection

    def _run[T](self, operation: str, work: Callable[[], T]) -> T:
        return in_transaction(self._db, operation, work)

    # Discovery -------------------------------------------------------------

    def upsert_project(self, project: Project, client: ClientRecord | None = None) -> None:
        """Store or refresh a fetched project and, optionally, its client.

        A refresh updates what the API reports but never the runner's decision
        (disposition, skip reason) or when the project was first seen. A purged
        project gets back neither its text nor its client, and its client row is
        not written, so a refetch cannot undo a purge or an erasure. While a bid draft is
        open the type stays what its price was made for; submit compares it.
        """
        params = self._project_params(project)

        def work() -> None:
            row = self._db.execute(
                # Enough to keep a purge, which updates or deletes the row, from
                # landing after this check. FOR UPDATE would also wait for every open
                # insert that references the project, such as the laptop's.
                "SELECT purged_at IS NOT NULL FROM projects WHERE id = %s FOR NO KEY UPDATE",
                (project.id,),
            ).fetchone()
            purged = row is not None and bool(row[0])
            client_id = None
            if client is not None and not purged:
                self._upsert_client(client)
                client_id = client.id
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
                " type = CASE WHEN EXISTS (SELECT 1 FROM drafts d WHERE d.project_id = projects.id"
                "   AND d.kind = 'bid' AND d.status IN ('awaiting_approval', 'approved',"
                "   'submitting', 'submit_unknown')) THEN projects.type ELSE EXCLUDED.type END,"
                " budget_min_minor = EXCLUDED.budget_min_minor,"
                " budget_max_minor = EXCLUDED.budget_max_minor, currency = EXCLUDED.currency,"
                " exchange_rate = EXCLUDED.exchange_rate, skill_ids = EXCLUDED.skill_ids,"
                " bid_count = EXCLUDED.bid_count, bid_avg_minor = EXCLUDED.bid_avg_minor,"
                " submitted_at = EXCLUDED.submitted_at, status = EXCLUDED.status,"
                " fetched_at = now()",
                (project.id, client_id, *params),
            )

        self._run("upsert project", work)

    @staticmethod
    def _project_params(project: Project) -> tuple[object, ...]:
        """Column values after ``id`` and ``client_id``; a figure no column can hold
        is a ``StoreError`` like any other unstorable value."""
        budget_max = project.budget.maximum
        bid_avg = project.bid_stats.bid_avg
        # Failures are recorded and raised after the try statements, so the
        # StoreError carries no chained error (the same rule as in _run).
        problem: str | None = None
        minors: tuple[int, int | None, int | None] = (0, None, None)
        try:
            minors = (
                rounded_minor(project.budget.minimum),
                # The API guarantees a positive maximum; one below half a cent
                # would round to 0, which the schema refuses.
                None if budget_max is None else max(1, rounded_minor(budget_max)),
                None if bid_avg is None else rounded_minor(bid_avg),
            )
        except ValueError:
            problem = "amount_out_of_range"
        submitted_at = None
        try:
            submitted_at = datetime.fromtimestamp(project.time_submitted, UTC)
        except (OverflowError, OSError, ValueError):  # platform dependent for huge values
            problem = problem or "time_out_of_range"
        if problem is not None:
            raise StoreError("upsert project", _Failure(problem))
        return (
            _storable(project.title),
            _storable(project.description),
            project.type,
            minors[0],
            minors[1],
            project.currency.code,
            project.currency.exchange_rate,
            [job.id for job in project.jobs],
            project.bid_stats.bid_count,
            minors[2],
            submitted_at,
            project.status,
        )

    def _upsert_client(self, client: ClientRecord) -> None:
        self._db.execute(
            "INSERT INTO clients (id, username, country, rating, review_count,"
            " payment_verified, fetched_at) VALUES (%s, %s, %s, %s, %s, %s, now())"
            " ON CONFLICT (id) DO UPDATE SET username = EXCLUDED.username,"
            " country = EXCLUDED.country, rating = EXCLUDED.rating,"
            " review_count = EXCLUDED.review_count,"
            " payment_verified = EXCLUDED.payment_verified, fetched_at = now()",
            (
                client.id,
                _storable(client.username),
                client.country,
                client.rating,
                client.review_count,
                client.payment_verified,
            ),
        )

    def dispositions(self, project_ids: Collection[int]) -> dict[int, Disposition]:
        """The stored disposition of each known project among ``project_ids``."""
        if not project_ids:
            return {}
        rows = self._run(
            "read dispositions",
            lambda: self._db.execute(
                "SELECT id, disposition FROM projects WHERE id = ANY(%s)", (list(project_ids),)
            ).fetchall(),
        )
        return {project_id: Disposition(value) for project_id, value in rows}

    def set_disposition(
        self, project_id: int, disposition: Disposition, skip_reason: SkipReason | None = None
    ) -> None:
        if skip_reason is not None and disposition not in _SKIPPED:
            raise ValueError("a skip reason belongs only to a skipped disposition")
        updated = self._run(
            "set disposition",
            lambda: (
                self._db.execute(
                    "UPDATE projects SET disposition = %s, skip_reason = %s WHERE id = %s",
                    (
                        disposition.value,
                        None if skip_reason is None else skip_reason.value,
                        project_id,
                    ),
                ).rowcount
            ),
        )
        if updated != 1:
            raise LookupError(f"project {project_id} is not stored")

    def decide_project(
        self, project_id: int, disposition: Disposition, skip_reason: SkipReason | None = None
    ) -> bool:
        """Like ``set_disposition``, but only for a project nobody decided on yet.

        False when it is no longer ``new``: that decision stands.
        """
        if skip_reason is not None and disposition not in _SKIPPED:
            raise ValueError("a skip reason belongs only to a skipped disposition")
        return self._run(
            "decide project",
            lambda: (
                self._db.execute(
                    "UPDATE projects SET disposition = %s, skip_reason = %s"
                    " WHERE id = %s AND disposition = 'new'",
                    (
                        disposition.value,
                        None if skip_reason is None else skip_reason.value,
                        project_id,
                    ),
                ).rowcount
                == 1
            ),
        )

    def closed_to_drafts(self, project_ids: Collection[int]) -> set[int]:
        """Those that get no draft, since one is live, was sent or was rejected.

        Their projects can still be ``new``: neither the laptop, which may have made
        the draft, nor the job that rejects one may settle a project.
        """
        rows = self._run(
            "find projects closed to drafts",
            lambda: self._db.execute(
                "SELECT project_id FROM drafts WHERE project_id = ANY(%s)"
                " AND kind = 'bid' AND status = ANY(%s)",
                (list(project_ids), _NO_NEW_DRAFT),
            ).fetchall(),
        )
        return {row[0] for row in rows}

    def undecided_projects(
        self, since: datetime, limit: int, *, seed: int = 0, last: Collection[int] = ()
    ) -> list[int]:
        """Projects submitted since then that no run has decided on yet, without
        those that get no other draft (see ``closed_to_drafts``).

        The watermark moves past them, so this is how a later run finds them again.
        They come in an order that differs with ``seed``: when there are more than
        ``limit``, one client's flood of posts must not hide the others every time.
        Those in ``last`` follow after all others.
        """
        require_aware(since, "since")
        if limit <= 0:
            raise ValueError("the limit must be positive")
        rows = self._run(
            "list undecided projects",
            lambda: self._db.execute(
                "SELECT id FROM projects WHERE disposition = 'new' AND purged_at IS NULL"
                # Seen after it was submitted; this is the column with an index.
                " AND first_seen_at >= %s AND submitted_at >= %s"
                " AND NOT EXISTS (SELECT 1 FROM drafts WHERE project_id = projects.id"
                " AND kind = 'bid' AND status = ANY(%s))"
                " ORDER BY id = ANY(%s::bigint[]), hashint8extended(id, %s), id LIMIT %s",
                (since - _CLOCK_SKEW, since, _NO_NEW_DRAFT, list(last), seed, limit),
            ).fetchall(),
        )
        return [row[0] for row in rows]

    def clients_of(self, project_ids: Collection[int]) -> set[int]:
        """The clients of these projects, as far as they are known."""
        rows = self._run(
            "list clients",
            lambda: self._db.execute(
                "SELECT DISTINCT client_id FROM projects WHERE id = ANY(%s)"
                " AND client_id IS NOT NULL",
                (list(project_ids),),
            ).fetchall(),
        )
        return {row[0] for row in rows}

    def can_be_drafted(self, project_id: int) -> bool:
        """Whether a draft could be stored now; asked before the models are paid.

        Inserts one and takes it back. Only that meets a laptop draft that is not
        committed yet (``StoreError``, 55P03, after ``_PROBE_WAIT``). Locking the
        project instead would also meet every other row the laptop role may write about
        it, and of those it can hold any number.
        """

        def work() -> bool:
            row = self._db.execute(
                "SELECT 1 FROM projects WHERE id = %s AND disposition = 'new'"
                " AND purged_at IS NULL"
                " AND NOT EXISTS (SELECT 1 FROM drafts WHERE project_id = projects.id"
                " AND kind = 'bid' AND status = ANY(%s))",
                (project_id, _NO_NEW_DRAFT),
            ).fetchone()
            if row is None:
                return False
            with self._db.transaction(force_rollback=True):
                self._db.execute("SELECT set_config('lock_timeout', %s, true)", (_PROBE_WAIT,))
                self._db.execute(
                    "INSERT INTO drafts (kind, project_id, source, expires_at)"
                    " VALUES ('bid', %s, 'runner', now() + interval '1 hour')",
                    (project_id,),
                )
            return True

        return self._run("check project", work)

    # Bid allowance ---------------------------------------------------------

    def drafts_pending(self) -> int:
        """Bid drafts that may still spend a bid (``BID_SPENDING_STATUSES``)."""
        return self._count(
            "count pending drafts",
            "SELECT count(*) FROM drafts WHERE kind = 'bid' AND status = ANY(%s)",
            ([status.value for status in BID_SPENDING_STATUSES],),
        )

    def drafts_created_since(self, since: datetime) -> int:
        """Runner drafts created at or after ``since`` (the daily cap)."""
        require_aware(since, "since")
        return self._count(
            "count drafts created",
            "SELECT count(*) FROM drafts WHERE source = 'runner' AND created_at >= %s",
            (since,),
        )

    def drafting_stalled(self, since: datetime) -> bool:
        """Whether good runs go back to before ``since`` and none drafted after it.

        One of them must be from the week before ``since`` and one from the day after it,
        so no search is no stall. The runs between are not looked at: when a pause of a
        few days ends, up to a day of it can count as time without a draft.
        """
        require_aware(since, "since")
        row = self._run(
            "look for a stall",
            lambda: self._db.execute(
                "SELECT 1 FROM runs WHERE kind = 'hourly' AND outcome = 'ok'"
                " AND started_at >= %(since)s - interval '7 days'"
                " AND started_at < %(since)s + interval '1 day'"
                " HAVING min(started_at) < %(since)s AND max(started_at) >= %(since)s"
                " AND NOT EXISTS (SELECT 1 FROM drafts WHERE source = 'runner'"
                " AND created_at >= %(since)s)",
                {"since": since},
            ).fetchone(),
        )
        return row is not None

    # Drafting --------------------------------------------------------------

    def create_bid_draft(self, new: NewBidDraft) -> CreatedDraft:
        """Persist analysis, draft, revision 1, disposition and audit together.

        The project must still be ``new``, unpurged, and have the draft's currency
        and type; the first statement checks that and locks the project row until
        commit, so a decision or a refresh made since the runner chose it is never
        overwritten and the stored price always matches the stored project. Creates
        no approval tokens: those are minted only when a card is sent.

        Raises, before writing anything, ``UnstorableTextError`` when the model
        output holds NUL or unpaired surrogates (treat it as a rejected generation)
        and ``ValueError`` for other invalid input (a caller bug); then
        ``ProjectNotDraftableError`` or ``DraftConflictError`` when the project can
        no longer get a runner draft, and ``StoreError`` for database failures.
        """
        text = normalize_text(new.text)
        policy = new.policy
        hours = policy.bounds.hours_used if new.project_type is ProjectType.FIXED else None
        adjustments = list(policy.adjustments)
        details: dict[str, object] = {
            "rev": 1,
            "amount_minor": exact_minor(policy.amount),
            "currency": policy.currency,
            "period_days": new.period_days,
            "adjustments": adjustments,
        }
        _check_audit_details(details)
        _check_code(new.trace_id, "trace_id")
        analysis = new.analysis
        for name, value in (
            ("text", text),
            ("complexity", analysis.complexity),
            ("budget_realism", analysis.budget_realism),
            ("competition_summary", analysis.competition_summary),
            ("prompt_versions", analysis.prompt_versions),
            ("price_rationale", analysis.price_rationale),
            *(("red_flags", flag) for flag in analysis.red_flags),
        ):
            _require_storable(value, name)

        def work() -> CreatedDraft:
            claimed = self._db.execute(
                "UPDATE projects SET disposition = 'drafted' WHERE id = %s"
                " AND disposition = 'new' AND purged_at IS NULL"
                " AND currency = %s AND type = %s RETURNING id",
                (new.project_id, policy.currency, new.project_type.value),
            ).fetchone()
            if claimed is None:
                raise ProjectNotDraftableError(
                    f"project {new.project_id} is not new, is purged, or its currency or"
                    " type differs from the draft"
                )
            analysis_id = self._insert_analysis(new)
            draft_id = self._scalar(
                "INSERT INTO drafts (kind, project_id, source, injection_flag, expires_at,"
                " analysis_id) VALUES ('bid', %s, 'runner', %s, now() + %s, %s)"
                " RETURNING id::text",
                (new.project_id, new.injection_flag, new.ttl, analysis_id),
            )
            # Only now: the insert may have waited for the owner to reject a draft of the
            # laptop. This one holds the only place, so no other can be rejected any more.
            if self._db.execute(
                "SELECT 1 FROM drafts WHERE project_id = %s AND kind = 'bid'"
                " AND status = 'rejected'",
                (new.project_id,),
            ).fetchone():
                raise ProjectNotDraftableError(f"the owner rejected project {new.project_id}")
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
                    json.dumps(adjustments),
                ),
            )
            self._insert_audit(
                "draft_created",
                draft_id,
                new.project_id,
                new.trace_id,
                {**details, "content_hash": content_hash},
            )
            return CreatedDraft(
                draft_id=draft_id, analysis_id=analysis_id, content_hash=content_hash
            )

        return self._run("create bid draft", work)

    def _insert_analysis(self, new: NewBidDraft) -> str:
        analysis = new.analysis
        return self._scalar(
            "INSERT INTO project_analyses (project_id, fit_score, skill_overlap,"
            " est_hours_low, est_hours_high, complexity, worth_low_minor, worth_high_minor,"
            " budget_realism, competition_summary, red_flags, prompt_versions, trace_id,"
            " price_rationale)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id::text",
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
                analysis.price_rationale,
            ),
        )

    # Cards and approval tokens (spec 4.5 step 11, section 8) -----------------

    def card_source(self, draft_id: str) -> CardSource | None:
        """The bid draft's current revision with its project, client and analysis.

        None when there is no such bid draft, or its project was purged (a purged
        project has no title or client left to show). The analysis is the
        one the runner wrote with the draft; drafts made through MCP have none.
        """

        def read() -> dict[str, Any] | None:
            with self._db.cursor(row_factory=dict_row) as cursor:
                return cursor.execute(_CARD_SOURCE_SQL, (draft_id,)).fetchone()

        row = self._run("read card source", read)
        if row is None or row["purged_at"] is not None or row["title"] is None:
            return None
        client = None
        if row["client_id"] is not None:
            client = CardClient(
                username=row["username"],
                country=row["country"],
                rating=row["rating"],
                review_count=row["review_count"],
                payment_verified=row["payment_verified"],
            )
        analysis = None
        if row["fit_score"] is not None:
            analysis = CardAnalysis(
                fit_score=row["fit_score"],
                worth_low_minor=row["worth_low_minor"],
                worth_high_minor=row["worth_high_minor"],
                est_hours_low=row["est_hours_low"],
                est_hours_high=row["est_hours_high"],
                red_flags=tuple(row["red_flags"]),
                price_rationale=row["price_rationale"],
            )
        return CardSource(
            draft_id=row["draft_id"],
            status=DraftStatus(row["status"]),
            rev=row["current_rev"],
            content_hash=row["content_hash"],
            text=row["text"],
            amount_minor=row["amount_minor"],
            currency=row["currency"],
            period_days=row["period_days"],
            floor_minor=row["floor_minor"],
            ceiling_minor=row["ceiling_minor"],
            source=row["source"],
            adjusted=row["adjusted"],
            injection_flag=row["injection_flag"],
            telegram_message_id=row["telegram_message_id"],
            project_id=row["project_id"],
            title=row["title"],
            project_type=ProjectType(row["type"]),
            project_currency=row["project_currency"],
            budget_min_minor=row["budget_min_minor"],
            budget_max_minor=row["budget_max_minor"],
            bid_count=row["bid_count"],
            bid_avg_minor=row["bid_avg_minor"],
            client=client,
            analysis=analysis,
        )

    def replace_card_tokens(
        self,
        draft_id: str,
        rev: int,
        content_hash: str,
        hashes: Iterable[tuple[str, str]],
    ) -> datetime:
        """Invalidate the draft's unused tokens and store a fresh set; one transaction.

        ``hashes`` pairs each draft action with the SHA 256 of its raw token (pass
        ``TokenSet.hashes.items()``; the raw tokens never reach the database). The
        new tokens are bound to ``(rev, content_hash)`` and expire with the draft;
        the expiry is returned. Runs as the runner (fa_drafter) or decide
        (fa_approver).

        The recorded card message is forgotten in the same transaction, since its
        buttons are dead from here on: until the new card is recorded the draft counts
        as having none, and a failure or crash leaves it for reconcile. The caller may
        not know of that message, when another job recorded it a moment ago.

        Lock order: the draft row first (``FOR NO KEY UPDATE``), then its
        ``approval_tokens`` rows. Decide must take the same order (lock the draft,
        then consume its token) or the two can deadlock; in that order a decision
        either waits for this transaction or has already moved the draft on, and
        this one is then refused.

        Raises ``DraftNotAwaitingError`` when the draft is no longer awaiting
        approval on ``rev`` or has expired, and ``StoreError`` for database
        failures (including a ``content_hash`` that is not the revision's).
        """
        pairs = list(hashes)
        actions = [action for action, _ in pairs]
        if not pairs:
            raise ValueError("a token set needs at least one action")
        if not set(actions) <= _DRAFT_TOKEN_ACTIONS:
            raise ValueError("a draft card's actions are approve, edit_price, edit_text, reject")
        if len(set(actions)) != len(actions):
            raise ValueError("each action takes one token")
        for _, digest in pairs:
            if not re.fullmatch(r"[0-9a-f]{64}", digest):
                raise ValueError("token hashes are SHA 256 hex digests")
        if len({digest for _, digest in pairs}) != len(pairs):
            raise ValueError("token hashes must be distinct")
        details: dict[str, object] = {
            "rev": rev,
            "content_hash": content_hash,
            "actions": sorted(actions),
        }
        _check_audit_details(details)

        def work() -> datetime:
            # clock_timestamp, not now(): the lock may wait, and now() is fixed at
            # the start of the transaction (as in the approval guard of 0002).
            row = self._db.execute(
                "SELECT expires_at FROM drafts WHERE id = %s AND status = 'awaiting_approval'"
                " AND current_rev = %s AND expires_at > clock_timestamp() FOR NO KEY UPDATE",
                (draft_id, rev),
            ).fetchone()
            if row is None:
                raise DraftNotAwaitingError(f"draft {draft_id} is not awaiting approval on {rev}")
            expires_at: datetime = row[0]
            # The new card has every button again. A question still open stays open.
            self._db.execute(
                sql.SQL(
                    "UPDATE pending_prompts SET consumed_at = clock_timestamp()"
                    " WHERE draft_id = %s AND {}"
                ).format(_LEFT_BEHIND),
                (draft_id,),
            )
            self._db.execute(
                "UPDATE drafts SET telegram_message_id = NULL WHERE id = %s", (draft_id,)
            )
            self._db.execute(
                "UPDATE approval_tokens SET used_at = now()"
                " WHERE draft_id = %s AND used_at IS NULL",
                (draft_id,),
            )
            with self._db.cursor() as cursor:
                cursor.executemany(
                    "INSERT INTO approval_tokens (token_hash, draft_id, rev, content_hash,"
                    " action, expires_at) VALUES (%s, %s, %s, %s, %s, %s)",
                    [
                        (digest, draft_id, rev, content_hash, action, expires_at)
                        for action, digest in pairs
                    ],
                )
            self._insert_audit("card_tokens_minted", draft_id, None, None, details)
            return expires_at

        return self._run("replace card tokens", work)

    def drop_card_tokens(self, draft_id: str, rev: int) -> bool:
        """Invalidate the draft's unused tokens without new ones, for a dry run's card;
        False if it stopped waiting on ``rev``. Same lock order as above."""

        def work() -> bool:
            row = self._db.execute(
                "SELECT 1 FROM drafts WHERE id = %s AND status = 'awaiting_approval'"
                " AND current_rev = %s AND expires_at > clock_timestamp() FOR NO KEY UPDATE",
                (draft_id, rev),
            ).fetchone()
            if row is None:
                return False
            self._db.execute(
                "UPDATE approval_tokens SET used_at = now()"
                " WHERE draft_id = %s AND used_at IS NULL",
                (draft_id,),
            )
            return True

        return self._run("drop card tokens", work)

    def record_card_message(
        self, draft_id: str, rev: int, chat_id: int, message_id: int, tokens: Collection[str]
    ) -> bool:
        """Store the message a fresh card for ``rev`` was sent as. Runner only.

        ``tokens`` are the hashes behind the card's buttons, none for a dry run's card.
        False when nothing was stored: the draft is unknown, stopped waiting, moved past
        ``rev`` or expired since the card went out, or another job drew its card
        meanwhile (see ``release_card``). Decide uses ``keep_card_message``, since its
        role (fa_approver) holds no grant on ``telegram_chat_id``.
        """
        if chat_id <= 0 or message_id <= 0:
            raise ValueError("chat and message ids are positive")
        return self._run(
            "record card message",
            lambda: (
                self._card_is_ours(draft_id, tokens)
                and self._db.execute(
                    "UPDATE drafts SET telegram_chat_id = %s, telegram_message_id = %s"
                    " WHERE id = %s AND status = 'awaiting_approval' AND current_rev = %s"
                    " AND expires_at > clock_timestamp()",
                    (chat_id, message_id, draft_id, rev),
                ).rowcount
                == 1
            ),
        )

    def keep_card_message(
        self, draft_id: str, rev: int, message_id: int, tokens: Collection[str]
    ) -> bool:
        """Store again the message ``replace_card_tokens`` forgot, now that it shows ``rev``.

        Like ``record_card_message``, but the chat stays as it was recorded, and a
        message another job recorded since is not replaced.
        """
        if message_id <= 0:
            raise ValueError("message ids are positive")
        return self._run(
            "keep card message",
            lambda: (
                self._card_is_ours(draft_id, tokens)
                and self._db.execute(
                    "UPDATE drafts SET telegram_message_id = %s"
                    " WHERE id = %s AND status = 'awaiting_approval' AND current_rev = %s"
                    " AND telegram_message_id IS NULL AND expires_at > clock_timestamp()",
                    (message_id, draft_id, rev),
                ).rowcount
                == 1
            ),
        )

    def release_card(self, draft_id: str, tokens: Collection[str]) -> None:
        """After a card that may have arrived: end every button of the draft if another
        job drew its card meanwhile.

        Two jobs may draw the same card at once, and nothing tells whose edit Telegram
        applied last. The buttons of the earlier token set are dead, so if that one came
        last, the live tokens are on no card and nothing would ever draw it again.
        Without any live token the next pass does. A lock around the drawing would do the
        same, but the laptop's role could hold it and so block the owner's cards.
        """
        self._run("release card", lambda: self._card_is_ours(draft_id, tokens))

    def _card_is_ours(self, draft_id: str, tokens: Collection[str]) -> bool:
        """Whether the card drawn with ``tokens`` is the last one drawn; if not, no button
        of the draft stays live. Inside the caller's transaction."""
        # Whoever replaces the tokens locks the draft first too.
        self._db.execute("SELECT 1 FROM drafts WHERE id = %s FOR NO KEY UPDATE", (draft_id,))
        unused = {
            row[0]
            for row in self._db.execute(
                "SELECT token_hash FROM approval_tokens WHERE draft_id = %s AND used_at IS NULL",
                (draft_id,),
            )
        }
        # One is enough: the owner may already have tapped a button of this very card.
        if not unused.isdisjoint(tokens) or (not unused and not tokens):
            return True
        self._db.execute(
            "UPDATE approval_tokens SET used_at = now() WHERE draft_id = %s AND used_at IS NULL",
            (draft_id,),
        )
        return False

    def refuse_card(self, draft_id: str, rev: int, reason: str) -> bool:
        """Cancel a waiting draft whose card cannot be shown; False if it moved on.

        The ``awaiting_approval -> cancelled`` edge for ``card_refused`` (the
        caller checks it with ``check_transition``). A draft the cards service
        refuses would otherwise stay first in the oldest first queue on every
        pass and could hold back every other card (the laptop can write such
        drafts). Its unused tokens are invalidated in the same transaction, so
        no button of a card already shown stays live. ``reason`` is a short
        code, kept in the ``card_refused`` audit event. Runner only.
        """
        details: dict[str, object] = {"rev": rev, "reason": reason}
        _check_audit_details(details)

        def work() -> bool:
            cancelled = self._db.execute(
                "UPDATE drafts SET status = 'cancelled' WHERE id = %s"
                " AND status = 'awaiting_approval' AND current_rev = %s",
                (draft_id, rev),
            ).rowcount
            if cancelled != 1:
                return False
            self._db.execute(
                "UPDATE approval_tokens SET used_at = now()"
                " WHERE draft_id = %s AND used_at IS NULL",
                (draft_id,),
            )
            self._insert_audit("card_refused", draft_id, None, None, details)
            return True

        return self._run("refuse card", work)

    def drafts_needing_cards(self, limit: int) -> list[str]:
        """Waiting bid drafts whose card is missing or lacks a usable button: those without
        a message first, since every dry run finds the others again; then the runner's,
        so that laptop drafts cannot hold them up; then oldest first.

        A draft needs a card when no message was recorded (a failed or unknown
        send, or an MCP draft), when no unused, unexpired token is left for its
        current revision (a card whose tapped edit prompt failed), or when nobody
        answered the question of a spent edit button. Reconcile
        sends or re renders each with a fresh token set (spec 4.5 step 2). A draft
        that has nothing to show, because its project was purged, is left out, so it
        cannot hold the front of the queue.
        """
        if not 1 <= limit <= MAX_CARDS_PER_PASS:
            raise ValueError(f"limit must be between 1 and {MAX_CARDS_PER_PASS}")
        rows = self._run(
            "list drafts needing cards",
            lambda: self._db.execute(
                sql.SQL(
                    "SELECT d.id::text FROM drafts d"
                    " JOIN draft_revisions r ON r.draft_id = d.id AND r.rev = d.current_rev"
                    " JOIN projects p ON p.id = d.project_id"
                    " WHERE d.kind = 'bid' AND d.status = 'awaiting_approval'"
                    " AND p.purged_at IS NULL AND p.title IS NOT NULL"
                    " AND d.expires_at > clock_timestamp()"
                    " AND (d.telegram_message_id IS NULL OR NOT EXISTS ("
                    "   SELECT 1 FROM approval_tokens t WHERE t.draft_id = d.id"
                    "   AND t.rev = d.current_rev AND t.used_at IS NULL"
                    "   AND t.expires_at > clock_timestamp())"
                    "  OR EXISTS (SELECT 1 FROM pending_prompts"
                    "   WHERE pending_prompts.draft_id = d.id"
                    "   AND {}))"
                    " ORDER BY d.telegram_message_id IS NOT NULL, d.source = 'mcp',"
                    " d.created_at, d.id LIMIT %s"
                ).format(_LEFT_BEHIND),
                (limit,),
            ).fetchall(),
        )
        return [row[0] for row in rows]

    # Reconcile (spec 4.5 step 2) ---------------------------------------------

    def open_bid_drafts(self, ttl: timedelta) -> list[OpenDraft]:
        """Every bid draft that is not finished, oldest first, judged by the database clock.

        No limit: the unique live bid index and the drafting caps keep these few.
        """
        if ttl <= timedelta(0):
            raise ValueError("the draft lifetime must be positive")
        rows = self._run(
            "list open drafts",
            lambda: self._db.execute(
                "SELECT d.id::text, d.project_id, d.status, d.source = 'runner', a.approved_at,"
                " d.claimed_at, d.unknown_recoveries,"
                " CASE d.status"
                "   WHEN 'awaiting_approval' THEN d.expires_at <= clock_timestamp()"
                "   WHEN 'submit_unknown' THEN"
                "     coalesce(coalesce(d.claimed_at, a.approved_at) + %s"
                "       <= clock_timestamp(), false)"
                "   WHEN 'approved' THEN"
                "     coalesce(a.approved_at + %s <= clock_timestamp(), false)"
                "   ELSE false END,"
                # Without a claim time the fence before the POST can never have passed.
                " d.status = ANY(%s) AND"
                "   coalesce(d.claimed_at + %s <= clock_timestamp(), true),"
                " d.status = 'approved' AND"
                "   coalesce(a.approved_at + %s <= clock_timestamp(), false)"
                " FROM drafts d LEFT JOIN approvals a ON a.draft_id = d.id"
                " WHERE d.kind = 'bid' AND d.status = ANY(%s) ORDER BY d.created_at, d.id",
                (
                    ttl,
                    ttl,
                    [status.value for status in _CLAIMED],
                    CLAIM_STALLED_AFTER,
                    SUBMIT_OVERDUE_AFTER,
                    [status.value for status in BID_SPENDING_STATUSES],
                ),
            ).fetchall(),
        )
        return [
            OpenDraft(
                draft_id=row[0],
                project_id=row[1],
                status=DraftStatus(row[2]),
                from_runner=row[3],
                approved_at=row[4],
                claimed_at=row[5],
                unknown_recoveries=row[6],
                lapsed=row[7],
                stalled=row[8],
                overdue=row[9],
            )
            for row in rows
        ]

    def cancel_replies(self) -> int:
        """Cancel every waiting reply draft; how many there were.

        Nothing in this program makes one, but the laptop's login could. It would never
        be shown or expire, and five of them would keep every bid of the laptop out.
        """

        def work() -> int:
            return self._db.execute(
                "WITH ended AS (UPDATE drafts SET status = 'cancelled'"
                "   WHERE kind = 'reply' AND status = 'awaiting_approval'"
                "   RETURNING id, project_id, current_rev)"
                " INSERT INTO audit_log (actor, event, draft_id, project_id, details)"
                " SELECT 'runner', 'draft_moved', id, project_id,"
                "   %s::jsonb || jsonb_build_object('rev', current_rev) FROM ended",
                (
                    json.dumps(
                        {
                            "from": DraftStatus.AWAITING_APPROVAL.value,
                            "to": DraftStatus.CANCELLED.value,
                            "reason": Reason.REPLY_NOT_SUPPORTED.value,
                        }
                    ),
                ),
            ).rowcount

        return self._run("cancel replies", work)

    def move_draft(
        self,
        draft: OpenDraft,
        target: DraftStatus,
        reason: Reason,
        *,
        remote_id: int | None = None,
    ) -> bool:
        """Make one of reconcile's moves; False if the draft changed since it was read.

        "Changed" includes a new claim: a draft released and claimed again looks
        the same by status, but its submit may be on the wire, so the claim time
        must match too. False also while a claimed draft's submit may still reach
        Freelancer, unless its bid was found: only then can the outcome be judged,
        and a retry before that could place a second bid. In the same transaction the
        move invalidates the draft's unused tokens, settles the project's disposition
        and is audited.

        ``remote_id`` is the bid on Freelancer and belongs to ``submitted`` only.
        """
        if reason not in _RECONCILE_REASONS:
            raise ValueError(f"{reason} is not a move reconcile makes")
        if (remote_id is not None) != (target is DraftStatus.SUBMITTED):
            raise ValueError("a submitted draft, and only that, has a remote id")
        needs_dead_claim = draft.status in _CLAIMED and target is not DraftStatus.SUBMITTED

        def work() -> bool:
            self._db.execute(
                "SELECT 1 FROM projects WHERE id = %s FOR NO KEY UPDATE", (draft.project_id,)
            )
            row = self._db.execute(
                "SELECT d.current_rev, d.unknown_recoveries, EXISTS ("
                "   SELECT 1 FROM approvals a JOIN draft_revisions r"
                "   ON r.draft_id = a.draft_id AND r.rev = a.rev"
                "   AND r.content_hash = a.content_hash"
                "   WHERE a.draft_id = d.id AND a.rev = d.current_rev)"
                " FROM drafts d WHERE d.id = %s AND d.status = %s"
                " AND d.claimed_at IS NOT DISTINCT FROM %s"
                " AND (NOT %s OR coalesce(d.claimed_at + %s <= clock_timestamp(), true))"
                " FOR NO KEY UPDATE OF d",
                (
                    draft.draft_id,
                    draft.status.value,
                    draft.claimed_at,
                    needs_dead_claim,
                    CLAIM_STALLED_AFTER,
                ),
            ).fetchone()
            if row is None:
                return False
            rev, recoveries, approval_valid = row
            check_transition(
                draft.status,
                target,
                reason,
                TransitionContext(unknown_recoveries=recoveries, approval_valid=approval_valid),
            )
            self._apply_move(draft, target, reason, rev, remote_id)
            return True

        return self._run("move draft", work)

    def _apply_move(
        self,
        draft: MovingDraft,
        target: DraftStatus,
        reason: Reason,
        rev: int,
        remote_id: int | None,
    ) -> None:
        """What every move of a checked and locked draft writes, in the caller's transaction."""
        self._db.execute(
            "UPDATE drafts SET status = %s, unknown_recoveries = unknown_recoveries + %s,"
            " submitted_remote_id = %s WHERE id = %s",
            (target.value, int(reason is Reason.PROVEN_ABSENT), remote_id, draft.draft_id),
        )
        self._db.execute(
            "UPDATE approval_tokens SET used_at = now() WHERE draft_id = %s AND used_at IS NULL",
            (draft.draft_id,),
        )
        self._settle_project(draft, reason)
        details: dict[str, object] = {
            "from": draft.status.value,
            "to": target.value,
            "reason": reason.value,
            "rev": rev,
        }
        # The audit log outlives the draft, so it has to say which claim and bid.
        if draft.claimed_at is not None:
            details["claimed_at"] = draft.claimed_at.astimezone(UTC).isoformat()
        if remote_id is not None:
            details["remote_id"] = remote_id
        self._insert_audit(
            "draft_moved",
            draft.draft_id,
            draft.project_id,
            None,
            details,
        )

    def _settle_project(self, draft: MovingDraft, reason: Reason) -> None:
        fact = _PROJECT_FACTS.get(reason)
        if fact is not None:
            self._db.execute(
                "UPDATE projects SET disposition = %s, skip_reason = NULL WHERE id = %s",
                (fact.value, draft.project_id),
            )
        elif reason in _DRAFT_LAPSED:
            self._db.execute(
                "UPDATE projects SET disposition = 'expired'"
                " WHERE id = %s AND disposition = 'drafted' AND EXISTS"
                " (SELECT 1 FROM drafts WHERE id = %s AND source = 'runner')",
                (draft.project_id, draft.draft_id),
            )

    def settle_rejected(self) -> None:
        """Mark the projects whose draft the owner rejected.

        The job that rejects a draft may not write projects, so reconcile does it. What
        was decided since then stands, and so does a newer draft the owner asked for.
        """
        self._run(
            "settle rejected projects",
            lambda: self._db.execute(
                "UPDATE projects SET disposition = 'rejected', skip_reason = NULL"
                " WHERE disposition IN ('new', 'drafted') AND id IN"
                " (SELECT project_id FROM drafts WHERE kind = 'bid' AND status = 'rejected')"
                " AND NOT EXISTS (SELECT 1 FROM drafts WHERE project_id = projects.id"
                " AND kind = 'bid' AND status = ANY(%s))",
                (_LIVE_BID,),
            ),
        )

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
        """Append an audit row. The database sets the actor from the login's group.

        ``event``, ``trace_id`` and ``details`` may hold codes, ids, hashes,
        numbers and lists of them only; anything that could be free text is refused.
        """
        _check_code(event, "event")
        if trace_id is not None:
            _check_code(trace_id, "trace_id")
        _check_audit_details(details or {})
        self._run(
            "record audit",
            lambda: self._insert_audit(event, draft_id, project_id, trace_id, details or {}),
        )

    def _insert_audit(
        self,
        event: str,
        draft_id: str | None,
        project_id: int | None,
        trace_id: str | None,
        details: dict[str, object],
    ) -> None:
        self._db.execute(
            "INSERT INTO audit_log (actor, event, draft_id, project_id, trace_id, details)"
            " VALUES ('runner', %s, %s, %s, %s, %s)",
            (event, draft_id, project_id, trace_id, json.dumps(details)),
        )

    # Language model calls (the llm.service CallRecorder) --------------------

    def record_llm_call(self, call: LlmCallRecord) -> None:
        """One attempt's metadata; prompts and responses are never stored."""
        self._run(
            "record llm call",
            lambda: self._db.execute(
                "INSERT INTO llm_calls (trace_id, draft_id, project_id, role, provider, model,"
                " prompt_version, input_tokens, output_tokens, latency_ms, cost_usd_micros,"
                " outcome, error) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    call.trace_id,
                    call.draft_id,
                    call.project_id,
                    call.role.value,
                    call.provider,
                    call.model,
                    call.prompt_version,
                    call.input_tokens,
                    call.output_tokens,
                    call.latency_ms,
                    call.cost_usd_micros,
                    call.outcome,
                    call.error,
                ),
            ),
        )

    def llm_cost_since(self, since: datetime) -> int:
        """Total recorded LLM cost in USD micros from ``since`` (the daily cap).

        The laptop may add rows too, so a sum too large to return must read as a budget
        that is used up, not as an error that ends every run.
        """
        require_aware(since, "since")
        return self._count(
            "sum llm cost",
            "SELECT least(coalesce(sum(cost_usd_micros), 0), 9223372036854775807)::bigint"
            " FROM llm_calls WHERE created_at >= %s",
            (since,),
        )

    def runner_events(self, events: Collection[str], since: datetime) -> list[tuple[str, int]]:
        """The runner's audit events of these kinds about projects without a draft, as
        (event, project)."""
        require_aware(since, "since")
        rows = self._run(
            "list audit events",
            lambda: self._db.execute(
                # Every role may add rows, but the database sets the actor. The log
                # only grows, and "no draft" lets the index on (draft_id, at) serve.
                "SELECT event, project_id FROM audit_log WHERE draft_id IS NULL"
                " AND at >= %s AND event = ANY(%s) AND actor = 'runner'"
                " AND project_id IS NOT NULL",
                (since, list(events)),
            ).fetchall(),
        )
        return [(row[0], row[1]) for row in rows]

    def recorded_since(self, event: str, since: datetime, details: dict[str, object]) -> bool:
        """Whether the runner recorded this event with these details, about no draft,
        since then."""
        require_aware(since, "since")
        row = self._run(
            "look for an audit event",
            lambda: self._db.execute(
                "SELECT 1 FROM audit_log WHERE draft_id IS NULL AND at >= %s"
                " AND event = %s AND actor = 'runner' AND details @> %s::jsonb LIMIT 1",
                (since, event, json.dumps(details)),
            ).fetchone(),
        )
        return row is not None

    # Runtime state and runs ------------------------------------------------

    def runtime_state(self) -> RuntimeState:
        row = self._run(
            "read runtime state",
            lambda: self._db.execute(
                "SELECT paused, pause_reason, last_discovery_watermark FROM runtime_state"
                " WHERE id = 1"
            ).fetchone(),
        )
        if row is None:
            raise LookupError("runtime_state has no row; run the migrations")
        return RuntimeState(paused=row[0], pause_reason=row[1], last_discovery_watermark=row[2])

    def advance_watermark(self, to: datetime) -> None:
        """Move the discovery watermark forward; an older value is ignored."""
        require_aware(to, "the watermark")
        self._run(
            "advance watermark",
            lambda: self._db.execute(
                "UPDATE runtime_state SET last_discovery_watermark = %s WHERE id = 1"
                " AND (last_discovery_watermark IS NULL OR last_discovery_watermark < %s)",
                (to, to),
            ),
        )

    def start_run(self, kind: RunKind, github_run_id: int | None) -> str:
        return self._run(
            "start run",
            lambda: self._scalar(
                "INSERT INTO runs (kind, github_run_id) VALUES (%s, %s) RETURNING id::text",
                (kind.value, github_run_id),
            ),
        )

    def finish_run(self, run_id: str, summary: RunSummary) -> None:
        updated = self._run(
            "finish run",
            lambda: (
                self._db.execute(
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
            ),
        )
        if updated != 1:
            raise LookupError(f"run {run_id} does not exist or already finished")

    # Helpers ---------------------------------------------------------------

    def _count(self, operation: str, query: LiteralString, params: tuple[object, ...]) -> int:
        value = self._run(operation, lambda: self._first(query, params))
        if not isinstance(value, int):
            raise TypeError(f"expected an integer count, got {type(value).__name__}")
        return value

    def _scalar(self, query: LiteralString, params: tuple[object, ...]) -> str:
        return str(self._first(query, params))

    def _first(self, query: LiteralString, params: tuple[object, ...]) -> object:
        """First column of the one row that count(*) or INSERT ... RETURNING yields."""
        row = self._db.execute(query, params).fetchone()
        if row is None:
            raise RuntimeError("the statement returned no row")
        return row[0]
