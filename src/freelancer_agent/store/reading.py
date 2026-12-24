"""What the tools on the owner's computer read, as the laptop's role (fa_mcp).

The laptop is outside the trust boundary (ADR 0004). What it may do is decided by the
grants; this module makes sure that the login is the one with few of them, and that a
mistake here cannot write anything.
"""

from __future__ import annotations

from collections.abc import Generator, Sequence
from contextlib import closing, contextmanager
from typing import Any, Final, LiteralString

from psycopg.rows import dict_row
from pydantic import SecretStr

from freelancer_agent.config import ConfigError
from freelancer_agent.domain.transitions import DraftStatus
from freelancer_agent.store.connection import Connection, connect
from freelancer_agent.store.repository import in_transaction

type Row = dict[str, Any]

# In fa_mcp, without the right to pass it on, and nothing more: no attribute (the guards
# of the database take a CREATEROLE login for the owner), no other role, also none it does
# not inherit but could switch to (MEMBER counts those), and nothing that it owns or that
# was given to the login itself, except to connect. The login is ``session_user``: a setting
# can have it start as another role.
_IS_LAPTOP: Final = (
    "SELECT pg_has_role(r.oid, 'fa_mcp', 'USAGE')"
    " AND NOT pg_has_role(r.oid, 'fa_mcp', 'MEMBER WITH ADMIN OPTION')"
    " AND NOT (r.rolsuper OR r.rolcreaterole OR r.rolcreatedb OR r.rolreplication"
    "   OR r.rolbypassrls)"
    " AND NOT EXISTS (SELECT 1 FROM pg_roles o WHERE o.rolname NOT IN ('fa_mcp', r.rolname)"
    "   AND pg_has_role(r.oid, o.oid, 'MEMBER'))"
    " AND NOT EXISTS (SELECT 1 FROM pg_shdepend d WHERE d.refclassid = 'pg_authid'::regclass"
    "   AND d.refobjid = r.oid AND (d.classid, d.deptype) <> ('pg_database'::regclass, 'a'))"
    " AND NOT EXISTS (SELECT 1 FROM pg_database b, aclexplode(b.datacl) a"
    "   WHERE a.grantee = r.oid AND a.privilege_type <> 'CONNECT')"
    " AND NOT has_database_privilege(r.oid, current_database(), 'CREATE')"
    " AS allowed FROM pg_roles r WHERE r.rolname = session_user"
)
_PROJECT: Final = (
    "SELECT p.id, p.title, p.description, p.type, p.budget_min_minor, p.budget_max_minor,"
    " p.currency, p.skill_ids, p.bid_count, p.bid_avg_minor, p.submitted_at, p.status,"
    " p.disposition, p.fetched_at, p.client_id FROM projects p WHERE p.purged_at IS NULL"
)
_DRAFT: Final = (
    "SELECT d.id::text, d.kind, d.project_id, d.thread_id, d.status, d.source, d.injection_flag,"
    " d.expires_at, d.created_at, r.rev, r.amount_minor, r.currency, r.period_days, r.author,"
    " r.floor_minor, r.ceiling_minor, r.text"
    " FROM drafts d JOIN draft_revisions r ON (r.draft_id, r.rev) = (d.id, d.current_rev)"
)


@contextmanager
def laptop_reader(url: SecretStr) -> Generator[LaptopReader]:
    """A connection for one tool call: the server runs for days, and a database that
    sleeps when idle would drop one that is kept."""
    with closing(connect(url)) as connection:
        connection.read_only = True
        reader = LaptopReader(connection)
        reader.check_login()
        yield reader


class LaptopReader:
    """No ``Repository``, so that the tools are not handed anything that writes."""

    def __init__(self, connection: Connection) -> None:
        self._db = connection

    def check_login(self) -> None:
        if self._rows("check_login", _IS_LAPTOP, ()) != [{"allowed": True}]:
            raise ConfigError("the database login must be the one of fa_mcp and no other")

    def projects(  # noqa: PLR0913
        self,
        *,
        text: str | None,
        skill_ids: Sequence[int],
        min_budget_minor: int | None,
        currency: str | None,
        before: int | None,
        limit: int,
    ) -> list[Row]:
        """The newest first. A budget without an upper end counts with its lower one."""
        return self._rows(
            "read_projects",
            f"{_PROJECT} AND (%(text)s::text IS NULL"
            "   OR strpos(lower(concat_ws(' ', p.title, p.description)), lower(%(text)s)) > 0)"
            " AND (cardinality(%(skills)s::int[]) = 0 OR p.skill_ids && %(skills)s::int[])"
            " AND (%(budget)s::bigint IS NULL"
            "   OR coalesce(p.budget_max_minor, p.budget_min_minor) >= %(budget)s)"
            " AND (%(currency)s::text IS NULL OR p.currency = %(currency)s)"
            " AND (%(before)s::bigint IS NULL OR p.id < %(before)s)"
            " ORDER BY p.id DESC LIMIT %(limit)s",
            {
                "text": text,
                "skills": list(skill_ids),
                "budget": min_budget_minor,
                "currency": currency,
                "before": before,
                "limit": limit,
            },
        )

    def project(self, project_id: int) -> Row | None:
        found = self._rows("read_project", f"{_PROJECT} AND p.id = %s", (project_id,))
        return found[0] if found else None

    def client(self, client_id: int) -> Row | None:
        found = self._rows(
            "read_client",
            "SELECT username, country, rating, review_count, payment_verified, fetched_at"
            " FROM clients WHERE id = %s",
            (client_id,),
        )
        return found[0] if found else None

    def newest_analysis(self, project_id: int) -> Row | None:
        found = self._rows(
            "read_analysis",
            "SELECT fit_score, est_hours_low, est_hours_high,"
            " complexity, budget_realism, competition_summary, red_flags, created_at"
            " FROM project_analyses WHERE project_id = %s ORDER BY id DESC LIMIT 1",
            (project_id,),
        )
        return found[0] if found else None

    def drafts(self, *, status: DraftStatus | None, before: str | None, limit: int) -> list[Row]:
        """The newest first; their ids grow with time."""
        return self._rows(
            "read_drafts",
            f"{_DRAFT} WHERE (%(status)s::text IS NULL OR d.status = %(status)s)"
            " AND (%(before)s::uuid IS NULL OR d.id < %(before)s::uuid)"
            " ORDER BY d.id DESC LIMIT %(limit)s",
            {"status": status and status.value, "before": before, "limit": limit},
        )

    def draft(self, draft_id: str) -> Row | None:
        found = self._rows("read_draft", f"{_DRAFT} WHERE d.id = %s::uuid", (draft_id,))
        return found[0] if found else None

    def _rows(
        self, operation: str, query: LiteralString, params: Row | tuple[object, ...]
    ) -> list[Row]:
        def read() -> list[Row]:
            with self._db.cursor(row_factory=dict_row) as cursor:
                return cursor.execute(query, params).fetchall()

        return in_transaction(self._db, operation, read)
