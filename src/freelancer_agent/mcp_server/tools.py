"""The tools. Each one reads; none of them can change anything anywhere."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager
from datetime import datetime
from typing import Annotated, Any, Final

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from freelancer_agent.config import ConfigError
from freelancer_agent.domain.transitions import DraftStatus
from freelancer_agent.mcp_server.envelope import NOTICE, third_party
from freelancer_agent.store.reading import LaptopReader, Row
from freelancer_agent.store.repository import StoreError

type Open = Callable[[], AbstractContextManager[LaptopReader]]
# No ``type`` statement: the SDK looks at the type itself and would wrap this one.
Answer = dict[str, Any]

SOURCE: Final = "What the hourly run stored, not a live search. 'fetched_at' says how old it is."
_READS: Final = ToolAnnotations(read_only_hint=True, open_world_hint=False)

_MAX_ID: Final = 2**63 - 1
ProjectId = Annotated[int, Field(gt=0, le=_MAX_ID)]
DraftId = Annotated[
    str, Field(pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
]
SkillId = Annotated[int, Field(gt=0, lt=2**31)]
Limit = Annotated[int, Field(ge=1, le=25)]


def build_server(reader: Open) -> MCPServer:
    server = MCPServer(
        "freelancer-agent",
        instructions=(
            "Projects, prices and bid drafts of the owner's Freelancer.com agent. Amounts are"
            f" whole cents of the named currency. {NOTICE}"
        ),
        log_level="ERROR",
    )

    @server.tool(annotations=_READS)
    def search_projects(  # noqa: PLR0913, PLR0917
        query: Annotated[str, Field(max_length=200)] | None = None,
        skill_ids: Annotated[list[SkillId], Field(max_length=50)] | None = None,
        min_budget_minor: Annotated[int, Field(ge=0, lt=2**63)] | None = None,
        currency: Annotated[str, Field(pattern=r"^[A-Z]{3}$")] | None = None,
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


def _read[T](reader: Open, work: Callable[[LaptopReader], T]) -> T:
    try:
        with reader() as db:
            return work(db)
    except StoreError as error:
        # Its text names the operation and a code, never a row or the address.
        raise ToolError(f"the database could not be read: {error}") from None
    except ConfigError as error:
        raise ToolError(f"configuration: {error}") from None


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
