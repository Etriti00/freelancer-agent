"""E2E: the core schema, constraints, roles and grants on real PostgreSQL 18."""

from __future__ import annotations

import uuid
from typing import Any, LiteralString

import psycopg
import pytest
from psycopg import errors

from freelancer_agent.store.migrate import downgrade, upgrade
from tests.fixtures.postgres import (
    as_role,
    insert_draft,
    insert_project,
    reset_role,
    start_neon_like,
)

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
PRIVILEGES = (
    "SELECT",
    "INSERT",
    "UPDATE",
    "DELETE",
    "TRUNCATE",
    "REFERENCES",
    "TRIGGER",
    "MAINTAIN",  # Allows a lock that stops everybody else.
)
HASH = "a" * 64
OTHER_HASH = "b" * 64
EMOJI = chr(0x1F600)

SEL, INS, UPD, DEL = "SELECT", "INSERT", "UPDATE", "DELETE"
# Table level privileges exactly as ADR 0002 grants them. Column level grants
# (checked separately) do not show up here.
EXPECTED: dict[str, dict[str, set[str]]] = {
    "fa_drafter": {
        "clients": {SEL, INS, UPD},
        "projects": {SEL, INS, UPD},
        "project_analyses": {SEL, INS},
        "drafts": {SEL, INS},
        "draft_revisions": {SEL, INS},
        "approval_tokens": {SEL, INS},
        "approvals": {SEL},
        "pending_prompts": {SEL},
        "audit_log": {SEL},
        "llm_calls": {SEL, INS},
        "runs": {SEL, INS, UPD},
        "runtime_state": {SEL},
    },
    "fa_approver": {
        "clients": {SEL},
        "projects": {SEL},
        "project_analyses": {SEL},
        "drafts": {SEL},
        "draft_revisions": {SEL, INS},
        "approval_tokens": {SEL, INS},
        "approvals": {SEL, INS},
        "telegram_updates": {SEL, INS},
        "pending_prompts": {SEL, INS},
        "audit_log": {SEL},
        "runs": {SEL},
        "runtime_state": {SEL},
    },
    "fa_mcp": {
        "clients": {SEL},
        "projects": {SEL},
        "project_analyses": {SEL},
        "drafts": {SEL},
        "draft_revisions": {SEL},
        "audit_log": {SEL},
        "llm_calls": {SEL},
        "runs": {SEL},
        "runtime_state": {SEL},
    },
    "fa_maintenance": {
        "clients": {SEL, UPD, DEL},
        "projects": {SEL, UPD, DEL},
        "project_analyses": {SEL, DEL},
        "drafts": {SEL, DEL},
        "draft_revisions": {SEL, DEL},
        "approval_tokens": {SEL, DEL},
        "approvals": {SEL, DEL},
        "telegram_updates": {SEL, DEL},
        "pending_prompts": {SEL, DEL},
        "audit_log": {SEL},
        "llm_calls": {SEL, DEL},
        "runs": {SEL, DEL},
        "runtime_state": {SEL},
    },
}
AUDIT_COLUMNS = {"actor", "event", "draft_id", "project_id", "trace_id", "details"}
# Column level grants exactly as ADR 0002 grants them, keyed (grantee, table, privilege).
EXPECTED_COLUMNS: dict[tuple[str, str, str], set[str]] = {
    **{(role, "audit_log", INS): AUDIT_COLUMNS for role in ROLES},
    ("fa_mcp", "drafts", INS): {
        "kind",
        "project_id",
        "thread_id",
        "source",
        "injection_flag",
        "expires_at",
    },
    ("fa_mcp", "draft_revisions", INS): {
        "draft_id",
        "rev",
        "amount_minor",
        "currency",
        "period_days",
        "text",
        "content_hash",
        "author",
        "floor_minor",
        "ceiling_minor",
        "exchange_rate",
        "hours_low_clamped",
        "policy_adjustments",
    },
    ("fa_mcp", "project_analyses", INS): {
        "project_id",
        "fit_score",
        "skill_overlap",
        "est_hours_low",
        "est_hours_high",
        "complexity",
        "worth_low_minor",
        "worth_high_minor",
        "budget_realism",
        "competition_summary",
        "red_flags",
        "prompt_versions",
        "trace_id",
    },
    ("fa_mcp", "llm_calls", INS): {
        "trace_id",
        "draft_id",
        "project_id",
        "role",
        "provider",
        "model",
        "prompt_version",
        "input_tokens",
        "output_tokens",
        "latency_ms",
        "cost_usd_micros",
        "outcome",
        "error",
    },
    ("fa_drafter", "drafts", UPD): {
        "status",
        "claimed_at",
        "submit_attempts",
        "unknown_recoveries",
        "submitted_remote_id",
        "telegram_chat_id",
        "telegram_message_id",
    },
    ("fa_drafter", "runtime_state", UPD): {"last_discovery_watermark"},
    ("fa_drafter", "approval_tokens", UPD): {"used_at"},
    ("fa_drafter", "pending_prompts", UPD): {"consumed_at"},
    ("fa_approver", "drafts", UPD): {"status", "current_rev", "telegram_message_id"},
    ("fa_approver", "runtime_state", UPD): {"paused", "pause_reason"},
    ("fa_approver", "approval_tokens", UPD): {"used_at"},
    ("fa_approver", "pending_prompts", UPD): {"prompt_message_id", "consumed_at"},
}


def privileges(db: Conn, role: str, table: str) -> set[str]:
    return {
        p
        for p in PRIVILEGES
        if db.execute("SELECT has_table_privilege(%s, %s, %s)", (role, table, p)).fetchone()
        == (True,)
    }


def fails(db: Conn, query: LiteralString, params: tuple[Any, ...], error: type[Exception]) -> None:
    with pytest.raises(error), db.transaction():
        db.execute(query, params)


def insert_revision(db: Conn, draft_id: str, *, rev: int = 1, **overrides: Any) -> None:
    values: dict[str, Any] = {
        "amount_minor": 12000,
        "currency": "USD",
        "period_days": 3,
        "text": "A proposal.",
        "content_hash": HASH,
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
            values["content_hash"],
            values["floor_minor"],
            values["ceiling_minor"],
            values["exchange_rate"],
        ),
    )


def insert_approval(db: Conn, draft_id: str, content_hash: str = HASH) -> None:
    db.execute(
        "INSERT INTO approvals (draft_id, rev, content_hash, telegram_user_id,"
        " telegram_update_id, github_run_id) VALUES (%s, 1, %s, 1, 1, 1)",
        (draft_id, content_hash),
    )


class TestMigrations:
    def test_upgrade_creates_every_table_and_nologin_role(self, db: Conn) -> None:
        tables = {
            row[0]
            for row in db.execute(
                "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'"
            )
        }
        assert set(TABLES) <= tables
        for role in ROLES:
            row = db.execute(
                "SELECT rolcanlogin, rolsuper, rolcreaterole, rolcreatedb, rolbypassrls"
                " FROM pg_roles WHERE rolname = %s",
                (role,),
            ).fetchone()
            assert row == (False, False, False, False, False), role

    def test_round_trip_as_a_non_superuser_owner_like_neon(self) -> None:
        container, database = start_neon_like()
        try:
            upgrade(database.owner_url)
            downgrade(database.owner_url, "base")
            with psycopg.connect(database.superuser_url) as conn:
                left = conn.execute(
                    "SELECT count(*) FROM information_schema.tables"
                    " WHERE table_schema = 'public' AND table_name <> 'alembic_version'"
                ).fetchone()
                roles = conn.execute(
                    "SELECT count(*) FROM pg_roles WHERE rolname LIKE 'fa\\_%'"
                ).fetchone()
                temporary = conn.execute(
                    "SELECT has_database_privilege('public', current_database(), 'TEMPORARY')"
                ).fetchone()
            assert left == (0,)
            assert roles == (0,)
            assert temporary == (True,), "downgrade must give TEMPORARY back to PUBLIC"
            upgrade(database.owner_url)  # and back again
        finally:
            container.stop()

    def test_an_existing_login_role_is_forced_back_to_nologin(self) -> None:
        container, database = start_neon_like()
        try:
            with psycopg.connect(database.owner_url, autocommit=True) as owner:
                owner.execute("CREATE ROLE fa_drafter LOGIN PASSWORD 'preexisting'")
            upgrade(database.owner_url)
            with psycopg.connect(database.superuser_url) as conn:
                row = conn.execute(
                    "SELECT rolcanlogin FROM pg_roles WHERE rolname = 'fa_drafter'"
                ).fetchone()
            assert row == (False,)
        finally:
            container.stop()

    def test_all_updated_at_triggers_exist(self, db: Conn) -> None:
        tables = {
            row[0]
            for row in db.execute(
                "SELECT c.relname FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid"
                " WHERE t.tgname LIKE '%%set_updated_at'"
            )
        }
        assert tables == {
            "clients",
            "projects",
            "drafts",
            "approval_tokens",
            "pending_prompts",
            "runs",
            "runtime_state",
        }


class TestGrants:
    @pytest.mark.parametrize("role", ROLES)
    def test_table_privileges_match_adr_0002_exactly(self, db: Conn, role: str) -> None:
        actual = {t: p for t in TABLES if (p := privileges(db, role, t))}
        assert actual == EXPECTED[role]

    def test_public_has_no_table_privileges(self, db: Conn) -> None:
        for table in TABLES:
            assert privileges(db, "public", table) == set(), table

    def test_column_grants_match_adr_0002_exactly(self, db: Conn) -> None:
        rows = db.execute(
            "SELECT x.grantee::regrole::text, c.relname, x.privilege_type, a.attname"
            " FROM pg_attribute AS a"
            " JOIN pg_class AS c ON c.oid = a.attrelid"
            " CROSS JOIN LATERAL aclexplode(a.attacl) AS x"
            " WHERE c.relnamespace = 'public'::regnamespace AND a.attacl IS NOT NULL"
        ).fetchall()
        actual: dict[tuple[str, str, str], set[str]] = {}
        for grantee, table, privilege, column in rows:
            actual.setdefault((grantee, table, privilege), set()).add(column)
        assert actual == EXPECTED_COLUMNS

    def test_no_role_can_pass_a_right_on(self, db: Conn) -> None:
        rows = db.execute(
            "WITH own AS (SELECT 'public'::regnamespace AS oid), acl AS ("
            " SELECT nspname::text AS name, nspowner AS owner, nspacl AS acl"
            "   FROM pg_namespace JOIN own USING (oid)"
            " UNION ALL SELECT proname, proowner, proacl"
            "   FROM pg_proc JOIN own ON pronamespace = own.oid"
            " UNION ALL SELECT relname, relowner, relacl"
            "   FROM pg_class JOIN own ON relnamespace = own.oid"
            " UNION ALL SELECT relname || '.' || attname, relowner, attacl"
            "   FROM pg_attribute JOIN pg_class c ON c.oid = attrelid"
            "   JOIN own ON relnamespace = own.oid)"
            " SELECT name, x.grantee::regrole::text, x.privilege_type"
            " FROM acl CROSS JOIN LATERAL aclexplode(acl) AS x"
            " WHERE x.is_grantable AND x.grantee <> owner"
        ).fetchall()
        assert rows == []

    def test_functions_pin_search_path_and_limit_execute(self, db: Conn) -> None:
        # A NULL ACL means the defaults, which include EXECUTE for PUBLIC.
        rows = db.execute(
            "SELECT p.proname, p.proconfig,"
            " array(SELECT x.grantee::regrole::text"
            "       FROM aclexplode(coalesce(p.proacl, acldefault('f', p.proowner))) AS x"
            "       WHERE x.privilege_type = 'EXECUTE' AND x.grantee <> p.proowner"
            "       ORDER BY 1)"
            " FROM pg_proc AS p WHERE p.pronamespace = 'public'::regnamespace"
        ).fetchall()
        functions = {name: (config, executors) for name, config, executors in rows}
        pinned = ["search_path=pg_catalog, pg_temp"]
        # Trigger functions need no EXECUTE grant to fire; helpers called inside
        # triggers and CHECKs are granted to the app roles only.
        assert functions == {
            "set_updated_at": (pinned, []),
            "utf16_length": (pinned, sorted(ROLES)),
            "caller_is": (pinned, sorted(ROLES)),
            "drafts_guard": (pinned, []),
            "draft_revisions_guard": (pinned, []),
            "approvals_guard": (pinned, []),
            "approval_tokens_guard": (pinned, []),
            "audit_log_actor": (pinned, []),
            "drafts_need_revision": (pinned, []),
            "drafts_laptop_limits": (pinned, []),
            "drafts_claim_guard": (pinned, []),
        }


class TestRoleBehaviour:
    def test_the_laptop_role_cannot_create_an_already_approved_draft(self, db: Conn) -> None:
        project = insert_project(db)
        as_role(db, "fa_mcp")
        fails(
            db,
            "INSERT INTO drafts (kind, project_id, status, source, expires_at)"
            " VALUES ('bid', %s, 'approved', 'mcp', now())",
            (project,),
            errors.InsufficientPrivilege,
        )
        db.execute(
            "INSERT INTO drafts (kind, project_id, source, expires_at)"
            " VALUES ('bid', %s, 'mcp', now() + interval '1 day')",
            (project,),
        )

    def test_the_laptop_role_cannot_reassign_a_draft(self, db: Conn) -> None:
        draft = insert_draft(db, insert_project(db))
        as_role(db, "fa_mcp")
        fails(
            db,
            "UPDATE drafts SET source = 'mcp' WHERE id = %s",
            (draft,),
            errors.InsufficientPrivilege,
        )

    def test_the_laptop_role_cannot_read_tokens_or_approve(self, db: Conn) -> None:
        draft = insert_draft(db, insert_project(db))
        insert_revision(db, draft)
        as_role(db, "fa_mcp")
        fails(db, "SELECT * FROM approval_tokens", (), errors.InsufficientPrivilege)
        with pytest.raises(errors.InsufficientPrivilege), db.transaction():
            insert_approval(db, draft)

    def test_no_role_can_create_temporary_tables(self, db: Conn) -> None:
        for role in ROLES:
            as_role(db, role)
            fails(db, "CREATE TEMP TABLE approvals (x int)", (), errors.InsufficientPrivilege)
            reset_role(db)

    def test_audit_rows_cannot_be_forged(self, db: Conn) -> None:
        as_role(db, "fa_mcp")
        fails(
            db,
            "INSERT INTO audit_log (id, at, actor, event) OVERRIDING SYSTEM VALUE"
            " VALUES (999999, '2020-01-01', 'owner', 'forged')",
            (),
            errors.InsufficientPrivilege,
        )
        db.execute("INSERT INTO audit_log (actor, event) VALUES ('mcp', 'drafted')")
        fails(db, "UPDATE audit_log SET event = 'x'", (), errors.InsufficientPrivilege)
        fails(db, "DELETE FROM audit_log", (), errors.InsufficientPrivilege)

    def test_the_approver_can_record_an_approval_for_the_exact_content(self, db: Conn) -> None:
        draft = insert_draft(db, insert_project(db))
        insert_revision(db, draft)
        as_role(db, "fa_approver")
        with pytest.raises(errors.ForeignKeyViolation), db.transaction():
            insert_approval(db, draft, content_hash=OTHER_HASH)
        insert_approval(db, draft)

    def test_the_laptop_role_can_write_a_revision_for_its_own_draft(self, db: Conn) -> None:
        draft = insert_draft(db, insert_project(db), source="mcp")
        as_role(db, "fa_mcp")
        insert_revision(db, draft, text=EMOJI * 1600)  # needs EXECUTE on utf16_length

    def test_the_approver_can_use_a_token_and_pause_the_agent(self, db: Conn) -> None:
        draft = insert_draft(db, insert_project(db))
        insert_revision(db, draft)
        db.execute(
            "INSERT INTO approval_tokens (token_hash, draft_id, rev, content_hash, action,"
            " expires_at) VALUES (%s, %s, 1, %s, 'approve', now() + interval '1 hour')",
            ("d" * 64, draft, HASH),
        )
        as_role(db, "fa_approver")
        db.execute("UPDATE approval_tokens SET used_at = now() WHERE token_hash = %s", ("d" * 64,))
        db.execute("UPDATE runtime_state SET paused = true, pause_reason = 'owner'")

    def test_the_runner_cannot_unpause_or_reattribute(self, db: Conn) -> None:
        draft = insert_draft(db, insert_project(db))
        as_role(db, "fa_drafter")
        db.execute("UPDATE runtime_state SET last_discovery_watermark = now()")
        fails(db, "UPDATE runtime_state SET paused = false", (), errors.InsufficientPrivilege)
        fails(
            db,
            "UPDATE drafts SET source = 'mcp' WHERE id = %s",
            (draft,),
            errors.InsufficientPrivilege,
        )
        fails(
            db,
            "UPDATE drafts SET current_rev = 2 WHERE id = %s",
            (draft,),
            errors.InsufficientPrivilege,
        )

    def test_maintenance_can_delete_a_draft_graph(self, db: Conn) -> None:
        draft = insert_draft(db, insert_project(db))
        insert_revision(db, draft)
        insert_approval(db, draft)
        db.execute("UPDATE drafts SET status = 'rejected' WHERE id = %s", (draft,))
        as_role(db, "fa_maintenance")
        db.execute("DELETE FROM approvals WHERE draft_id = %s", (draft,))
        db.execute("DELETE FROM draft_revisions WHERE draft_id = %s", (draft,))
        db.execute("DELETE FROM drafts WHERE id = %s", (draft,))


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
            {"text": EMOJI * 1601},
            {"text": ""},
            {"period_days": 366},
            {"amount_minor": 0},
            {"exchange_rate": 0},
            {"content_hash": "not-a-hash"},
        ],
    )
    def test_revision_values_are_checked(self, db: Conn, overrides: dict[str, Any]) -> None:
        draft = insert_draft(db, insert_project(db))
        with pytest.raises(errors.CheckViolation), db.transaction():
            insert_revision(db, draft, **overrides)

    def test_proposal_length_is_counted_in_utf16_units(self, db: Conn) -> None:
        assert db.execute("SELECT utf16_length(%s)", (EMOJI * 3 + "ab",)).fetchone() == (8,)
        draft = insert_draft(db, insert_project(db))
        insert_revision(db, draft, text=EMOJI * 1600)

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

    @pytest.mark.parametrize(("action", "bound"), [("approve", False), ("pause", True)])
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
            ("c" * 64, *params, action),
            errors.CheckViolation,
        )

    def test_a_token_must_name_the_revisions_exact_hash(self, db: Conn) -> None:
        draft = insert_draft(db, insert_project(db))
        insert_revision(db, draft)
        fails(
            db,
            "INSERT INTO approval_tokens (token_hash, draft_id, rev, content_hash, action,"
            " expires_at) VALUES (%s, %s, 1, %s, 'approve', now())",
            ("c" * 64, draft, OTHER_HASH),
            errors.ForeignKeyViolation,
        )

    def test_prompt_message_ids_are_unique_per_chat(self, db: Conn) -> None:
        draft = insert_draft(db, insert_project(db))
        insert_revision(db, draft)
        add = (
            "INSERT INTO pending_prompts (prompt_message_id, chat_id, draft_id, rev, action,"
            " expires_at) VALUES (5, %s, %s, 1, 'edit_price', now())"
        )
        db.execute(add, (100, draft))
        db.execute(add, (200, draft))  # same message id in another chat is fine
        fails(db, add, (100, draft), errors.UniqueViolation)

    @pytest.mark.parametrize(
        "query",
        [
            "INSERT INTO projects (id, type, budget_min_minor, budget_max_minor, currency,"
            " exchange_rate, bid_count, submitted_at, status)"
            " VALUES (9, 'fixed', 500, 100, 'USD', 1, 0, now(), 'active')",
            "INSERT INTO drafts (kind, project_id, status, source, expires_at)"
            " VALUES ('bid', 4242, 'pending', 'runner', now())",
            "INSERT INTO drafts (kind, project_id, source, unknown_recoveries, expires_at)"
            " VALUES ('bid', 4242, 'runner', 2, now())",
            "INSERT INTO project_analyses (project_id, fit_score, skill_overlap,"
            " prompt_versions, trace_id) VALUES (4242, 101, 0.5, 'v1', 't')",
            "INSERT INTO audit_log (actor, event) VALUES ('intruder', 'x')",
            "INSERT INTO runs (kind) VALUES ('weekly')",
            "INSERT INTO clients (id, country, fetched_at) VALUES (1, 'de', now())",
            "INSERT INTO runtime_state (id) VALUES (2)",
            "INSERT INTO project_analyses (project_id, fit_score, skill_overlap,"
            " prompt_versions, trace_id, price_rationale) VALUES (4242, 80, 0.5, 'v1', 't', '')",
            "INSERT INTO project_analyses (project_id, fit_score, skill_overlap,"
            " prompt_versions, trace_id, price_rationale)"
            " VALUES (4242, 80, 0.5, 'v1', 't', repeat('x', 1001))",
        ],
    )
    def test_enumerations_and_ranges_are_enforced(self, db: Conn, query: LiteralString) -> None:
        insert_project(db)
        fails(db, query, (), errors.CheckViolation)

    def test_the_runner_stores_a_price_rationale_and_the_laptop_cannot(self, db: Conn) -> None:
        insert_project(db)
        add = (
            "INSERT INTO project_analyses (project_id, fit_score, skill_overlap,"
            " prompt_versions, trace_id, price_rationale)"
            " VALUES (4242, 80, 0.5, 'v1', 't', 'Fair for the scope.')"
        )
        as_role(db, "fa_drafter")
        db.execute(add)
        reset_role(db)
        as_role(db, "fa_mcp")
        fails(db, add, (), errors.InsufficientPrivilege)

    def test_only_the_runner_names_the_analysis_behind_a_draft(self, db: Conn) -> None:
        insert_project(db)
        analysis = db.execute(
            "INSERT INTO project_analyses (project_id, fit_score, skill_overlap,"
            " prompt_versions, trace_id) VALUES (4242, 80, 0.5, 'v1', 't') RETURNING id"
        ).fetchone()
        assert analysis is not None
        add = (
            "INSERT INTO drafts (kind, project_id, source, expires_at, analysis_id)"
            " VALUES ('bid', 4242, %s, now() + interval '1 day', %s) RETURNING id"
        )
        as_role(db, "fa_mcp")
        fails(db, add, ("mcp", analysis[0]), errors.InsufficientPrivilege)
        reset_role(db)
        as_role(db, "fa_drafter")
        row = db.execute(add, ("runner", analysis[0])).fetchone()
        assert row is not None
        for role in ("fa_drafter", "fa_approver", "fa_mcp"):
            reset_role(db)
            as_role(db, role)
            fails(
                db,
                "UPDATE drafts SET analysis_id = NULL WHERE id = %s",
                (row[0],),
                errors.InsufficientPrivilege,
            )

    def test_purging_an_analysis_leaves_its_draft_without_one(self, db: Conn) -> None:
        insert_project(db)
        analysis = db.execute(
            "INSERT INTO project_analyses (project_id, fit_score, skill_overlap,"
            " prompt_versions, trace_id) VALUES (4242, 80, 0.5, 'v1', 't') RETURNING id"
        ).fetchone()
        assert analysis is not None
        draft = db.execute(
            "INSERT INTO drafts (kind, project_id, source, expires_at, analysis_id)"
            " VALUES ('bid', 4242, 'runner', now() + interval '1 day', %s) RETURNING id",
            (analysis[0],),
        ).fetchone()
        assert draft is not None
        db.execute("UPDATE drafts SET status = 'rejected' WHERE id = %s", (draft[0],))
        as_role(db, "fa_maintenance")
        db.execute("DELETE FROM project_analyses WHERE id = %s", (analysis[0],))
        reset_role(db)
        row = db.execute(
            "SELECT analysis_id, project_id FROM drafts WHERE id = %s", (draft[0],)
        ).fetchone()
        assert row == (None, 4242)

    def test_a_draft_names_only_an_existing_analysis(self, db: Conn) -> None:
        insert_project(db)
        fails(
            db,
            "INSERT INTO drafts (kind, project_id, source, expires_at, analysis_id)"
            " VALUES ('bid', 4242, 'runner', now(), '01900000-0000-7000-8000-000000000000')",
            (),
            errors.ForeignKeyViolation,
        )

    def test_a_reply_draft_names_no_analysis(self, db: Conn) -> None:
        as_role(db, "fa_drafter")
        fails(
            db,
            "INSERT INTO drafts (kind, thread_id, source, expires_at, analysis_id)"
            " VALUES ('reply', 99, 'runner', now() + interval '1 day',"
            " '01900000-0000-7000-8000-000000000000')",
            (),
            errors.CheckViolation,
        )

    def test_a_draft_names_only_an_analysis_of_its_own_project(self, db: Conn) -> None:
        insert_project(db)
        insert_project(db, 4343)
        other = db.execute(
            "INSERT INTO project_analyses (project_id, fit_score, skill_overlap,"
            " prompt_versions, trace_id) VALUES (4343, 80, 0.5, 'v1', 't') RETURNING id"
        ).fetchone()
        assert other is not None
        as_role(db, "fa_drafter")
        fails(
            db,
            "INSERT INTO drafts (kind, project_id, source, expires_at, analysis_id)"
            " VALUES ('bid', 4242, 'runner', now() + interval '1 day', %s)",
            (other[0],),
            errors.ForeignKeyViolation,
        )


class TestDefaults:
    def test_generated_ids_are_uuid_version_7(self, db: Conn) -> None:
        draft = insert_draft(db, insert_project(db))
        assert uuid.UUID(draft).version == 7

    def test_updates_refresh_updated_at(self, db: Conn) -> None:
        db.execute(
            "INSERT INTO projects (id, type, budget_min_minor, currency, exchange_rate,"
            " bid_count, submitted_at, status, updated_at)"
            " VALUES (7, 'fixed', 1, 'USD', 1, 0, now(), 'active', '2000-01-01')"
        )
        db.execute("UPDATE projects SET bid_count = 4 WHERE id = 7")
        row = db.execute("SELECT updated_at > '2000-01-02' FROM projects WHERE id = 7").fetchone()
        assert row == (True,)
