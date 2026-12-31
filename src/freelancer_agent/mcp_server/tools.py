"""The tools. Most only read. One stores a draft, which waits for the owner, and one asks
GitHub to send a bid the owner approved; the job there checks that itself."""

from __future__ import annotations

import uuid
from collections.abc import Callable, Collection, Generator, Iterable
from contextlib import AbstractContextManager, contextmanager
from datetime import UTC, datetime
from threading import Lock
from typing import Annotated, Any, Final

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from freelancer_agent.config import AppConfig, ConfigError
from freelancer_agent.dispatch import DispatchError, WorkflowDispatcher
from freelancer_agent.domain.content_hash import MAX_PROPOSAL_UNITS
from freelancer_agent.domain.money import exact_minor
from freelancer_agent.domain.pricing_policy import MAX_PERIOD_DAYS
from freelancer_agent.domain.proposal_checks import ProposalWarning
from freelancer_agent.domain.schedule import budget_day_start
from freelancer_agent.domain.transitions import DraftStatus
from freelancer_agent.llm.service import LLMService
from freelancer_agent.llm.types import CallRecorder, Role
from freelancer_agent.mcp_server.analysing import ANALYSIS, Rated, for_one_call, open_project, rate
from freelancer_agent.mcp_server.drafting import write, written_bid
from freelancer_agent.mcp_server.envelope import NOTICE, third_party
from freelancer_agent.mcp_server.proposing import RefusedError, checked_bid
from freelancer_agent.store.proposing import (
    TRACE_PREFIX,
    LaptopLimitError,
    LaptopWriter,
    ProjectChangedError,
)
from freelancer_agent.store.reading import LaptopReader, Row
from freelancer_agent.store.repository import DraftConflictError, StoreError, UnstorableTextError

type Open = Callable[[], AbstractContextManager[LaptopReader]]
type OpenToWrite = Callable[[], AbstractContextManager[LaptopWriter]]
type Models = Callable[[AppConfig, CallRecorder, Collection[Role]], LLMService]
# No ``type`` statement: the SDK looks at the type itself and would wrap this one.
Answer = dict[str, Any]

SOURCE: Final = "What the hourly run stored, not a live search. 'fetched_at' says how old it is."
_READS: Final = ToolAnnotations(read_only_hint=True, open_world_hint=False)
_ADDS: Final = ToolAnnotations(
    read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=True
)
# A bid on Freelancer cannot be taken back, so Claude Code should ask first.
_SUBMITS: Final = ToolAnnotations(
    read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=True
)
# What the triggers of the database refuse, by the name of the rule.
_LIMITS: Final = {
    "draft_laptop_waiting_limit": "5 drafts of this computer already wait for the owner",
    "draft_laptop_daily_limit": "this computer already made 20 drafts in the last 24 hours",
}

_MAX_ID: Final = 2**63 - 1
ProjectId = Annotated[int, Field(gt=0, le=_MAX_ID)]
DraftId = Annotated[
    str, Field(pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
]
SkillId = Annotated[int, Field(gt=0, lt=2**31)]
Limit = Annotated[int, Field(ge=1, le=25)]
Currency = Annotated[str, Field(pattern=r"^[A-Z]{3}$")]


def build_server(
    reader: Open,
    writer: OpenToWrite,
    settings: Callable[[], AppConfig],
    github: Callable[[], WorkflowDispatcher],
    models: Models,
) -> MCPServer:
    server = MCPServer(
        "freelancer-agent",
        instructions=(
            "Projects, prices and bid drafts of the owner's Freelancer.com agent. Amounts are"
            f" whole cents of the named currency. {NOTICE}"
        ),
        log_level="ERROR",
    )

    _add_writing_tools(server, writer, settings, github, models)

    @server.tool(annotations=_READS)
    def search_projects(  # noqa: PLR0913, PLR0917
        query: Annotated[str, Field(max_length=200)] | None = None,
        skill_ids: Annotated[list[SkillId], Field(max_length=50)] | None = None,
        min_budget_minor: Annotated[int, Field(ge=0, lt=2**63)] | None = None,
        currency: Currency | None = None,
        limit: Limit = 10,
        cursor: Annotated[str, Field(pattern=r"^[1-9][0-9]{0,18}$")] | None = None,
    ) -> Answer:
        """Search the stored projects, newest first. A minimum budget needs a currency.
        Pass nextCursor as cursor for the next page."""
        if min_budget_minor is not None and currency is None:
            raise ToolError("min_budget_minor needs a currency, since amounts are not converted")
        rows = _read(
            reader,
            lambda db: db.projects(
                text=query,
                skill_ids=skill_ids or (),
                min_budget_minor=min_budget_minor,
                currency=currency,
                before=None if cursor is None else min(int(cursor), _MAX_ID),
                limit=limit + 1,
            ),
        )
        return _page(rows, limit, _summary)

    @server.tool(annotations=_READS)
    def get_project(project_id: ProjectId) -> Answer:
        """One stored project with its description, its client and the newest analysis."""

        def read(db: LaptopReader) -> Answer | None:
            row = db.project(project_id)
            if row is None:
                return None
            client = None if row["client_id"] is None else db.client(row["client_id"])
            return {
                "project": _facts(row, _PROJECT_FACTS)
                | third_party(title=row["title"], long=row["description"]),
                "client": None if client is None else _client(client),
                "analysis": _analysis(db.newest_analysis(project_id)),
            }

        return _found(_read(reader, read), "no such project is stored")

    @server.tool(annotations=_READS)
    def list_drafts(
        status: DraftStatus | None = None, limit: Limit = 10, cursor: DraftId | None = None
    ) -> Answer:
        """Drafts of bids and replies with their price, newest first, without their text.
        Pass nextCursor as cursor for the next page."""
        rows = _read(reader, lambda db: db.drafts(status=status, before=cursor, limit=limit + 1))
        return _page(rows, limit, lambda row: _facts(row, _DRAFT_FACTS))

    @server.tool(annotations=_READS)
    def get_draft(draft_id: DraftId) -> Answer:
        """One draft with the text of its newest revision."""
        row = _read(reader, lambda db: db.draft(draft_id))
        found = None if row is None else {"draft": _facts(row, _DRAFT_FACTS) | _text(row)}
        return _found(found, "no such draft")

    @server.tool(annotations=_SUBMITS)
    def submit_approved_draft(draft_id: DraftId) -> Answer:
        """Ask GitHub to send a bid now that the owner approved in Telegram. Only for one that
        still waits: an approved bid is normally sent by itself. Look at the draft again after
        some minutes to see what became of it."""
        row = _read(reader, lambda db: db.draft(draft_id))
        if row is None:
            raise ToolError("no such draft")
        # Only to give an answer here. The job looks for the approval itself.
        if row["status"] != DraftStatus.APPROVED or row["kind"] != "bid":
            raise ToolError(f"refused: this is a {row['kind']} that is {row['status']}")
        try:
            github().submit(draft_id)
        except DispatchError as error:
            raise ToolError(
                f"GitHub did not confirm the job, which may still run: {error.code}"
            ) from None
        except ConfigError as error:
            raise ToolError(f"configuration: {error}") from None
        return {"dispatched": True}

    return server


_SUMMARY_FACTS: Final = (
    "id", "type", "budget_min_minor", "budget_max_minor", "currency", "bid_count",
    "submitted_at", "status", "disposition", "fetched_at",
)  # fmt: skip
_PROJECT_FACTS: Final = (*_SUMMARY_FACTS, "skill_ids", "bid_avg_minor")
_DRAFT_FACTS: Final = (
    "id", "kind", "project_id", "thread_id", "status", "source", "injection_flag", "expires_at",
    "created_at", "rev", "amount_minor", "currency", "period_days", "author", "floor_minor",
    "ceiling_minor",
)  # fmt: skip
_CLIENT_FACTS: Final = ("country", "rating", "review_count", "payment_verified", "fetched_at")
# Without the estimated worth: it is stored without its currency, which the project may have
# changed since. A draft has its price together with the currency.
_ANALYSIS_FACTS: Final = ("fit_score", "est_hours_low", "est_hours_high", "created_at")


def _add_writing_tools(
    server: MCPServer,
    writer: OpenToWrite,
    settings: Callable[[], AppConfig],
    github: Callable[[], WorkflowDispatcher],
    models: Models,
) -> None:
    # One call at a time: calls at once would each see the budget and the project as free.
    paying = Lock()

    @server.tool(annotations=_ADDS)
    def analyse_project(project_id: ProjectId) -> Answer:
        """Have the models of the hourly run rate a stored project and estimate its hours, worth
        and price. It takes up to some minutes, costs money from the budget of the day, and
        stores the analysis. The price is a suggestion within the owner's limits."""
        trace_id = f"{TRACE_PREFIX}{uuid.uuid4().hex}"
        with paying, _writing(writer, settings, "the analysis was not stored") as (db, config):
            _, project = open_project(db.project_to_price(project_id), config)
            spent = db.spent_since(budget_day_start(datetime.now(UTC)))
            llm = for_one_call(models(config, db.calls, ANALYSIS), config, spent=spent)
            rated = rate(llm, project, config, trace_id=trace_id)
            db.store_analysis(project_id, rated.analysed.record, trace_id=trace_id)
        return _rated(rated)

    @server.tool(annotations=_ADDS)
    def draft_proposal(project_id: ProjectId) -> Answer:
        """Have the models of the hourly run rate a stored project and write a bid, with price
        and text. It takes up to some minutes and costs money from the budget of the day. No
        bid is sent: the owner gets a card in Telegram and decides there. The project is
        drafted even if it is rated low, so look at fit_score."""
        trace_id = f"{TRACE_PREFIX}{uuid.uuid4().hex}"
        with paying, _writing(writer, settings, "the draft was not stored") as (db, config):
            row, project = open_project(db.project_to_price(project_id), config)
            db.check_free(project_id)
            spent = db.spent_since(budget_day_start(datetime.now(UTC)))
            llm = for_one_call(models(config, db.calls, tuple(Role)), config, spent=spent)
            rated = rate(llm, project, config, trace_id=trace_id)
            db.store_analysis(project_id, rated.analysed.record, trace_id=trace_id)
            proposal = write(llm, project, rated, config, trace_id=trace_id)
            draft_id, expires_at = db.store(written_bid(row, rated, proposal, config))
        return _rated(rated) | _stored(draft_id, expires_at, proposal.warnings, github)

    @server.tool(annotations=_ADDS)
    def propose_bid(
        project_id: ProjectId,
        text: Annotated[str, Field(min_length=1, max_length=MAX_PROPOSAL_UNITS)],
        amount_minor: Annotated[int, Field(gt=0, lt=2**63)],
        currency: Currency,
        period_days: Annotated[int, Field(ge=1, le=MAX_PERIOD_DAYS)],
    ) -> Answer:
        """Store a bid you wrote as a draft. No bid is sent: the owner gets a card in Telegram
        and decides there. Amounts are whole cents, for an hourly project per hour. A price
        outside the owner's limits is refused."""
        with _writing(writer, settings, "the draft was not stored") as (db, config):
            bid, warnings = checked_bid(
                project_id,
                db.project_to_price(project_id),
                config,
                text=text,
                amount_minor=amount_minor,
                currency=currency,
                period_days=period_days,
            )
            draft_id, expires_at = db.store(bid)
        return _stored(draft_id, expires_at, warnings, github)


def _read[T](reader: Open, work: Callable[[LaptopReader], T]) -> T:
    try:
        with reader() as db:
            return work(db)
    except StoreError as error:
        # Its text names the operation and a code, never a row or the address.
        raise ToolError(f"the database could not be read: {error}") from None
    except ConfigError as error:
        raise ToolError(f"configuration: {error}") from None


@contextmanager
def _writing(
    writer: OpenToWrite, settings: Callable[[], AppConfig], not_stored: str
) -> Generator[tuple[LaptopWriter, AppConfig]]:
    """The database and the settings for one call; what goes wrong becomes its answer."""
    try:
        config = settings()
        with writer() as db:
            yield db, config
    except RefusedError as refused:
        raise ToolError(f"refused: {refused}") from None
    except DraftConflictError:
        raise ToolError("refused: the project already has a bid, see list_drafts") from None
    except ProjectChangedError:
        raise ToolError("refused: the project just changed, look at it again") from None
    except LaptopLimitError as error:
        raise ToolError(f"refused: {_LIMITS[error.rule]}") from None
    except UnstorableTextError:
        raise ToolError(
            f"{not_stored}: a model wrote characters that cannot be stored, ask again"
        ) from None
    except StoreError as error:
        limit = _LIMITS.get(error.constraint or "")
        raise ToolError(
            f"{not_stored}: {error}" if limit is None else f"refused: {limit}"
        ) from None
    except ConfigError as error:
        raise ToolError(f"configuration: {error}") from None


def _rated(rated: Rated) -> Answer:
    """The words come from models that read the project, so they are no facts either."""
    record, policy = rated.analysed.record, rated.analysed.policy
    return {
        "fit_score": record.fit_score,
        "est_hours_low": str(record.est_hours_low),
        "est_hours_high": str(record.est_hours_high),
        "worth_low_minor": record.worth_low_minor,
        "worth_high_minor": record.worth_high_minor,
        "price": {
            "amount_minor": exact_minor(policy.amount),
            "currency": policy.currency,
            "period_days": rated.analysed.period_days,
            "lowest_minor": exact_minor(policy.bounds.floor),
            "highest_minor": exact_minor(policy.bounds.ceiling),
        },
        "notice": NOTICE,
    } | third_party(
        complexity=record.complexity,
        budget_realism=record.budget_realism,
        competition_summary=record.competition_summary,
        reasons="; ".join(rated.triaged.reasons),
        red_flags="; ".join(record.red_flags),
        price_rationale=record.price_rationale,
    )


def _stored(
    draft_id: str,
    expires_at: datetime,
    warnings: Iterable[ProposalWarning],
    github: Callable[[], WorkflowDispatcher],
) -> Answer:
    return {
        "draft_id": draft_id,
        "status": DraftStatus.AWAITING_APPROVAL.value,
        "expires_at": expires_at.isoformat(),
        "warnings": [warning.value for warning in warnings],
        "card": _ask_for_card(github),
    }


def _ask_for_card(github: Callable[[], WorkflowDispatcher]) -> str:
    """The draft is stored by now, so a failure here is no error of the tool: Claude would
    try again and be told that the project has a bid."""
    try:
        github().send_cards()
    except DispatchError as error:
        why = f"GitHub did not confirm the job: {error.code}"
    except ConfigError as error:
        why = str(error)
    else:
        return "asked for; it comes in some minutes, unless the agent is off or paused"
    return f"comes with the next hourly run, unless the agent is off or paused ({why})"


def _page(rows: list[Row], limit: int, show: Callable[[Row], Answer]) -> Answer:
    """One row more than asked for tells that there is another page."""
    shown = rows[:limit]
    more = str(shown[-1]["id"]) if len(rows) > limit else None
    return {
        "data": [show(row) for row in shown],
        "nextCursor": more,
        "source": SOURCE,
        "notice": NOTICE,
    }


def _found(answer: Answer | None, otherwise: str) -> Answer:
    if answer is None:
        raise ToolError(otherwise)
    return answer | {"source": SOURCE, "notice": NOTICE}


def _facts(row: Row, names: tuple[str, ...]) -> Answer:
    return {name: _plain(row[name]) for name in names}


def _plain(value: object) -> object:
    return value.isoformat() if isinstance(value, datetime) else value


def _summary(row: Row) -> Answer:
    return _facts(row, _SUMMARY_FACTS) | third_party(title=row["title"])


def _client(row: Row) -> Answer:
    return _facts(row, _CLIENT_FACTS) | third_party(username=row["username"])


def _analysis(row: Row | None) -> Answer | None:
    """The words come from a model that read the project, so they are no facts either."""
    if row is None:
        return None
    return _facts(row, _ANALYSIS_FACTS) | third_party(
        complexity=row["complexity"],
        budget_realism=row["budget_realism"],
        competition_summary=row["competition_summary"],
        red_flags="; ".join(row["red_flags"]),
    )


def _text(row: Row) -> Answer:
    return third_party(long=row["text"])
