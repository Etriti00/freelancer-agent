"""E2E: the core schema, constraints, roles and grants on real PostgreSQL 18."""

from __future__ import annotations

import uuid
from typing import Any, LiteralString

import psycopg
import pytest
from psycopg import errors

from freelancer_agent.store.migrate import downgrade, upgrade
from tests.fixtures.postgres import as_role, insert_draft, insert_project, start_postgres

Conn = psycopg.Connection[Any]

ROLES = ("fa_drafter", "fa_approver", "fa_mcp", "fa_maintenance")
TABLES = (
    "clients",
    "projects",
    "project_analyses",
    "drafts",
    "draft_revisions",
    "approval_tokens",
    "approvals",
    "telegram_updates",
    "pending_prompts",
    "audit_log",
    "llm_calls",
    "runs",
    "runtime_state",
)
PRIVILEGES = ("SELECT", "INSERT", "UPDATE", "DELETE")
HASH = "a" * 64


def privileges(db: Conn, role: str, table: str) -> set[str]:
    return {
        p
        for p in PRIVILEGES
        if db.execute("SELECT has_table_privilege(%s, %s, %s)", (role, table, p)).fetchone()
        == (True,)
    }


def fails(db: Conn, sql: LiteralString, params: tuple[Any, ...], error: type[Exception]) -> None:
    with pytest.raises(error), db.transaction():
        db.execute(sql, params)


def insert_revision(db: Conn, draft_id: str, *, rev: int = 1, **overrides: Any) -> None:
    values: dict[str, Any] = {
        "amount_minor": 12000,
        "currency": "USD",
        "period_days": 3,
        "text": "A proposal.",
        "floor_minor": 3000,
        "ceiling_minor": 37500,
        "exchange_rate": 1,
    }
    values.update(overrides)
    db.execute(
        "INSERT INTO draft_revisions (draft_id, rev, amount_minor, currency, period_days,"
        " text, content_hash, author, floor_minor, ceiling_minor, exchange_rate)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s, 'llm', %s, %s, %s)",
        (
            draft_id,
            rev,
            values["amount_minor"],
            values["currency"],
            values["period_days"],
            values["text"],
            HASH,
            values["floor_minor"],
            values["ceiling_minor"],
            values["exchange_rate"],
        ),
    )


class TestMigrations:
    def test_upgrade_creates_every_table_and_role(self, db: Conn) -> None:
        tables = {
            row[0]
            for row in db.execute(
                "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'"
            )
        }
        assert set(TABLES) <= tables
        for role in ROLES:
            row = db.execute(
                "SELECT rolcanlogin FROM pg_roles WHERE rolname = %s", (role,)
            ).fetchone()
            assert row == (False,), f"{role} must exist as a NOLOGIN group role"

    def test_downgrade_and_upgrade_round_trip_on_a_fresh_server(self) -> None:
        container = start_postgres()
        try:
            url = container.get_connection_url()
            upgrade(url)
            downgrade(url, "base")
            with psycopg.connect(url) as conn:
                left = conn.execute(
                    "SELECT count(*) FROM information_schema.tables"
                    " WHERE table_schema = 'public' AND table_name <> 'alembic_version'"
                ).fetchone()
                roles = conn.execute(
                    "SELECT count(*) FROM pg_roles WHERE rolname LIKE 'fa\\_%'"
                ).fetchone()
            assert left == (0,)
            assert roles == (0,)
            upgrade(url)  # and back again
        finally:
            container.stop()


class TestGrants:
    def test_public_has_no_table_privileges(self, db: Conn) -> None:
        for table in TABLES:
            assert privileges(db, "public", table) == set(), table

    def test_the_laptop_role_cannot_touch_tokens_or_approvals(self, db: Conn) -> None:
        for table in ("approval_tokens", "approvals", "telegram_updates", "pending_prompts"):
            assert privileges(db, "fa_mcp", table) == set(), table

    def test_only_the_approver_can_insert_approvals(self, db: Conn) -> None:
        inserters = {r for r in ROLES if "INSERT" in privileges(db, r, "approvals")}
        assert inserters == {"fa_approver"}

    def test_no_role_can_change_or_remove_audit_rows(self, db: Conn) -> None:
        for role in ROLES:
            assert not privileges(db, role, "audit_log") & {"UPDATE", "DELETE"}, role

    def test_only_maintenance_can_delete(self, db: Conn) -> None:
        for role in ("fa_drafter", "fa_approver", "fa_mcp"):
            for table in TABLES:
                assert "DELETE" not in privileges(db, role, table), (role, table)

    def test_the_laptop_role_is_refused_at_runtime(self, db: Conn) -> None:
        as_role(db, "fa_mcp")
        fails(db, "SELECT * FROM approval_tokens", (), errors.InsufficientPrivilege)
        fails(
            db,
            "INSERT INTO approvals (draft_id, rev, content_hash, telegram_user_id,"
            " telegram_update_id, github_run_id) VALUES (%s, 1, %s, 1, 1, 1)",
            (str(uuid.uuid4()), HASH),
            errors.InsufficientPrivilege,
        )

    def test_runner_role_can_write_the_audit_log(self, db: Conn) -> None:
        as_role(db, "fa_drafter")
        row = db.execute(
            "INSERT INTO audit_log (actor, event) VALUES ('runner', 'test') RETURNING id"
        ).fetchone()
        assert row is not None
        fails(db, "UPDATE audit_log SET event = 'x'", (), errors.InsufficientPrivilege)
        fails(db, "DELETE FROM audit_log", (), errors.InsufficientPrivilege)


class TestConstraints:
    def test_one_live_bid_draft_per_project(self, db: Conn) -> None:
        project = insert_project(db)
        insert_draft(db, project)
        fails(
            db,
            "INSERT INTO drafts (kind, project_id, source, expires_at)"
            " VALUES ('bid', %s, 'runner', now())",
            (project,),
            errors.UniqueViolation,
        )

    def test_a_finished_draft_does_not_block_a_new_one(self, db: Conn) -> None:
        project = insert_project(db)
        insert_draft(db, project, status="rejected")
        insert_draft(db, project)

    @pytest.mark.parametrize(
        ("kind", "project", "thread"),
        [("reply", None, None), ("bid", 4242, 7), ("bid", None, None)],
    )
    def test_kind_decides_project_and_thread(
        self, db: Conn, kind: str, project: int | None, thread: int | None
    ) -> None:
        insert_project(db)
        fails(
            db,
            "INSERT INTO drafts (kind, project_id, thread_id, source, expires_at)"
            " VALUES (%s, %s, %s, 'runner', now())",
            (kind, project, thread),
            errors.CheckViolation,
        )

    @pytest.mark.parametrize(
        "overrides",
        [
            {"currency": None},
            {"period_days": None},
            {"floor_minor": None},
            {"floor_minor": 40000},
            {"text": "x" * 3201},
            {"text": ""},
            {"period_days": 366},
            {"amount_minor": 0},
            {"exchange_rate": 0},
        ],
    )
    def test_revision_values_are_checked(self, db: Conn, overrides: dict[str, Any]) -> None:
        draft = insert_draft(db, insert_project(db))
        with pytest.raises(errors.CheckViolation), db.transaction():
            insert_revision(db, draft, **overrides)

    def test_a_reply_revision_has_no_price(self, db: Conn) -> None:
        draft = db.execute(
            "INSERT INTO drafts (kind, thread_id, source, expires_at)"
            " VALUES ('reply', 77, 'runner', now()) RETURNING id::text"
        ).fetchone()
        assert draft is not None
        insert_revision(
            db,
            draft[0],
            amount_minor=None,
            currency=None,
            period_days=None,
            floor_minor=None,
            ceiling_minor=None,
            exchange_rate=None,
        )

    @pytest.mark.parametrize(
        ("action", "bound"),
        [("approve", False), ("pause", True)],
    )
    def test_tokens_bind_to_a_draft_exactly_when_the_action_needs_one(
        self, db: Conn, action: str, bound: bool
    ) -> None:
        draft = insert_draft(db, insert_project(db))
        insert_revision(db, draft)
        params = (draft, 1, HASH) if bound else (None, None, None)
        fails(
            db,
            "INSERT INTO approval_tokens (token_hash, draft_id, rev, content_hash, action,"
            " expires_at) VALUES (%s, %s, %s, %s, %s, now())",
            ("b" * 64, *params, action),
            errors.CheckViolation,
        )

    def test_project_budget_must_be_ordered(self, db: Conn) -> None:
        fails(
            db,
            "INSERT INTO projects (id, type, budget_min_minor, budget_max_minor, currency,"
            " exchange_rate, bid_count, submitted_at, status)"
            " VALUES (9, 'fixed', 500, 100, 'USD', 1, 0, now(), 'active')",
            (),
            errors.CheckViolation,
        )

    def test_runtime_state_is_a_single_row(self, db: Conn) -> None:
        assert db.execute("SELECT count(*) FROM runtime_state").fetchone() == (1,)
        fails(db, "INSERT INTO runtime_state (id) VALUES (2)", (), errors.CheckViolation)


class TestDefaults:
    def test_generated_ids_are_uuid_version_7(self, db: Conn) -> None:
        draft = insert_draft(db, insert_project(db))
        assert uuid.UUID(draft).version == 7

    def test_updates_refresh_updated_at(self, db: Conn) -> None:
        project = insert_project(db)
        db.execute("UPDATE projects SET updated_at = '2000-01-01' WHERE id = %s", (project,))
        db.execute("UPDATE projects SET bid_count = 4 WHERE id = %s", (project,))
        row = db.execute(
            "SELECT updated_at > '2000-01-02' FROM projects WHERE id = %s", (project,)
        ).fetchone()
        assert row == (True,)
