"""Core schema: tables, constraints, indexes, application roles and grants.

Revision ID: 0001
Revises:
Create Date: 2026-11-09

Spec section 5 and ADR 0002. Behavioural guards that need triggers arrive in
revision 0002, which must cover (from the PR 7 reviews):
* the status machine on UPDATE and on INSERT (new drafts only awaiting_approval);
* immutable revisions, rev numbering and snapshot pinning on INSERT, and no
  revisions once a draft left awaiting_approval;
* the approval check with a pinned search_path, schema qualified names and EXECUTE
  revoked from PUBLIC (0002 implements it as SECURITY INVOKER: every role that
  reaches it can read what it needs, and fa_mcp is refused before reaching it);
* for fa_mcp: force source = 'mcp' and author = 'mcp', clamp expires_at, refuse
  revisions on drafts it did not create, allow only cancelling its own drafts;
* derive audit_log.actor from current_user; make approval_tokens.used_at write once;
* identify callers by current_user and role privileges (USAGE): the owner holds
  ADMIN on every fa_ role without inheriting it, so membership alone is not enough.
Apply 0001 and 0002 together and create no login users before 0002 is in place.

The roles are NOLOGIN groups. Login users with passwords are provisioned outside
migrations, so no secret lives in the repository. Grants are column level where a
role must not choose some columns (ids, statuses, audit attribution).

Reversible only while the database holds no real data: downgrade drops every
table and the four group roles (it assumes this migration created them). After go
live, roll back by a Neon point in time restore or a forward fix, never downgrade.
"""

from __future__ import annotations

from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

ROLES_SQL = """
DO $$
DECLARE
    role_name text;
BEGIN
    FOREACH role_name IN ARRAY ARRAY['fa_drafter', 'fa_approver', 'fa_mcp', 'fa_maintenance']
    LOOP
        -- Roles are cluster wide: create once, never with LOGIN or a password.
        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = role_name) THEN
            EXECUTE format('CREATE ROLE %I NOLOGIN', role_name);
        END IF;
        -- An existing role (from a branch or by hand) loses LOGIN; this fails loudly
        -- if the owner may not administer it. A CREATEROLE owner (Neon) cannot
        -- change the superuser, replication or bypass attributes, so those are
        -- checked instead of set.
        EXECUTE format('ALTER ROLE %I NOLOGIN', role_name);
        IF EXISTS (
            SELECT 1 FROM pg_roles
            WHERE rolname = role_name
            AND (rolsuper OR rolreplication OR rolbypassrls OR rolcreatedb OR rolcreaterole)
        ) THEN
            RAISE EXCEPTION 'role % has privileged attributes', role_name;
        END IF;
    END LOOP;
    -- The group roles must not inherit anything from other roles.
    IF EXISTS (
        SELECT 1
        FROM pg_auth_members AS m
        JOIN pg_roles AS r ON r.oid = m.member
        WHERE r.rolname IN ('fa_drafter', 'fa_approver', 'fa_mcp', 'fa_maintenance')
    ) THEN
        RAISE EXCEPTION 'an fa_ group role is a member of another role';
    END IF;
END
$$;
"""

DATABASE_HARDENING_SQL = """
-- Temporary tables shadow real ones on an unpinned search_path, so no app role
-- may create them; nor may anyone but the owner create objects in public.
DO $$
BEGIN
    EXECUTE format('REVOKE TEMPORARY ON DATABASE %I FROM PUBLIC', current_database());
END
$$;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
"""

TABLES_SQL = """
CREATE FUNCTION set_updated_at() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    NEW.updated_at := now();
    RETURN NEW;
END;
$$;

-- Telegram counts message length in UTF-16 code units: characters outside the
-- basic multilingual plane (most emoji) count twice.
CREATE FUNCTION utf16_length(value text) RETURNS integer
    LANGUAGE sql
    IMMUTABLE
    STRICT
    PARALLEL SAFE
    SET search_path = pg_catalog, pg_temp
AS $$
    SELECT char_length(value) + count(*)::integer
    FROM unnest(string_to_array(value, NULL)) AS c
    WHERE ascii(c) > 65535
$$;

CREATE TABLE clients (
    id bigint PRIMARY KEY CHECK (id > 0),
    username text,
    country char(2) CHECK (country ~ '^[A-Z]{2}$'),
    rating numeric(3, 2) CHECK (rating BETWEEN 0 AND 5),
    review_count integer CHECK (review_count >= 0),
    payment_verified boolean,
    fetched_at timestamptz NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE projects (
    id bigint PRIMARY KEY CHECK (id > 0),
    client_id bigint REFERENCES clients (id),
    title text,
    description text,
    type text NOT NULL CHECK (type IN ('fixed', 'hourly')),
    budget_min_minor bigint NOT NULL CHECK (budget_min_minor >= 0),
    budget_max_minor bigint CHECK (budget_max_minor > 0),
    currency char(3) NOT NULL CHECK (currency ~ '^[A-Z]{3}$'),
    exchange_rate numeric NOT NULL CHECK (exchange_rate > 0),
    skill_ids integer[] NOT NULL DEFAULT '{}',
    bid_count integer NOT NULL CHECK (bid_count >= 0),
    bid_avg_minor bigint CHECK (bid_avg_minor >= 0),
    submitted_at timestamptz NOT NULL,
    status text NOT NULL,
    disposition text NOT NULL DEFAULT 'new' CHECK (disposition IN (
        'new', 'drafted', 'skipped_filter', 'skipped_low_fit', 'rejected', 'expired',
        'bid_submitted', 'bid_exists', 'closed')),
    skip_reason text,
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    fetched_at timestamptz NOT NULL DEFAULT now(),
    purged_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CHECK (budget_max_minor IS NULL OR budget_min_minor <= budget_max_minor)
);
CREATE INDEX projects_disposition_first_seen_idx ON projects (disposition, first_seen_at);
CREATE INDEX projects_client_id_idx ON projects (client_id);

CREATE TABLE project_analyses (
    id uuid PRIMARY KEY DEFAULT uuidv7(),
    project_id bigint NOT NULL REFERENCES projects (id),
    fit_score integer NOT NULL CHECK (fit_score BETWEEN 0 AND 100),
    skill_overlap numeric(4, 3) NOT NULL CHECK (skill_overlap BETWEEN 0 AND 1),
    est_hours_low numeric CHECK (est_hours_low >= 0),
    est_hours_high numeric CHECK (est_hours_high >= est_hours_low),
    complexity text,
    worth_low_minor bigint CHECK (worth_low_minor >= 0),
    worth_high_minor bigint CHECK (worth_high_minor >= worth_low_minor),
    budget_realism text,
    competition_summary text,
    red_flags text[] NOT NULL DEFAULT '{}',
    prompt_versions text NOT NULL,
    trace_id text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX project_analyses_project_id_idx ON project_analyses (project_id);
COMMENT ON COLUMN project_analyses.worth_low_minor IS
    'Estimated worth in minor units of the project currency (projects.currency).';
COMMENT ON COLUMN project_analyses.worth_high_minor IS
    'Estimated worth in minor units of the project currency (projects.currency).';

CREATE TABLE drafts (
    id uuid PRIMARY KEY DEFAULT uuidv7(),
    kind text NOT NULL CHECK (kind IN ('bid', 'reply')),
    project_id bigint REFERENCES projects (id),
    thread_id bigint CHECK (thread_id > 0),
    status text NOT NULL DEFAULT 'awaiting_approval' CHECK (status IN (
        'awaiting_approval', 'approved', 'submitting', 'submitted', 'submit_unknown',
        'failed', 'rejected', 'expired', 'cancelled')),
    current_rev integer NOT NULL DEFAULT 1 CHECK (current_rev >= 1),
    source text NOT NULL CHECK (source IN ('runner', 'mcp')),
    injection_flag boolean NOT NULL DEFAULT false,
    telegram_chat_id bigint,
    telegram_message_id bigint,
    submitted_remote_id bigint,
    submit_attempts integer NOT NULL DEFAULT 0 CHECK (submit_attempts >= 0),
    unknown_recoveries integer NOT NULL DEFAULT 0 CHECK (unknown_recoveries BETWEEN 0 AND 1),
    expires_at timestamptz NOT NULL,
    claimed_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CHECK ((kind = 'reply') = (thread_id IS NOT NULL)),
    CHECK (kind <> 'bid' OR project_id IS NOT NULL)
);
-- At most one live or sent bid draft per project.
CREATE UNIQUE INDEX drafts_one_live_bid_per_project_idx ON drafts (project_id)
    WHERE kind = 'bid'
    AND status IN ('awaiting_approval', 'approved', 'submitting', 'submit_unknown', 'submitted');
CREATE INDEX drafts_status_expires_idx ON drafts (status, expires_at);
CREATE INDEX drafts_project_id_idx ON drafts (project_id);

CREATE TABLE draft_revisions (
    draft_id uuid NOT NULL REFERENCES drafts (id),
    rev integer NOT NULL CHECK (rev >= 1),
    amount_minor bigint CHECK (amount_minor > 0),
    currency char(3) CHECK (currency ~ '^[A-Z]{3}$'),
    period_days integer CHECK (period_days BETWEEN 1 AND 365),
    text text NOT NULL CHECK (utf16_length(text) BETWEEN 1 AND 3200),
    content_hash char(64) NOT NULL CHECK (content_hash ~ '^[0-9a-f]{64}$'),
    author text NOT NULL CHECK (author IN ('llm', 'owner', 'mcp')),
    floor_minor bigint CHECK (floor_minor > 0),
    ceiling_minor bigint CHECK (ceiling_minor > 0),
    exchange_rate numeric CHECK (exchange_rate > 0),
    hours_low_clamped numeric CHECK (hours_low_clamped >= 0),
    policy_adjustments jsonb NOT NULL DEFAULT '[]',
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (draft_id, rev),
    -- Approvals and tokens reference the exact hashed content of a revision.
    UNIQUE (draft_id, rev, content_hash),
    -- A price is all three of amount, currency and period, or none (replies).
    CHECK ((amount_minor IS NULL) = (currency IS NULL)),
    CHECK ((amount_minor IS NULL) = (period_days IS NULL)),
    CHECK ((floor_minor IS NULL) = (ceiling_minor IS NULL)),
    CHECK (floor_minor IS NULL OR floor_minor <= ceiling_minor)
);

CREATE TABLE approval_tokens (
    token_hash char(64) PRIMARY KEY CHECK (token_hash ~ '^[0-9a-f]{64}$'),
    draft_id uuid,
    rev integer,
    content_hash char(64) CHECK (content_hash ~ '^[0-9a-f]{64}$'),
    action text NOT NULL CHECK (
        action IN ('approve', 'edit_price', 'edit_text', 'reject', 'pause', 'resume')
    ),
    expires_at timestamptz NOT NULL,
    used_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (draft_id, rev, content_hash)
        REFERENCES draft_revisions (draft_id, rev, content_hash),
    CHECK ((action IN ('pause', 'resume')) = (draft_id IS NULL)),
    CHECK ((draft_id IS NULL) = (rev IS NULL)),
    CHECK ((draft_id IS NULL) = (content_hash IS NULL))
);
CREATE INDEX approval_tokens_draft_id_idx ON approval_tokens (draft_id);

CREATE TABLE approvals (
    draft_id uuid PRIMARY KEY,
    rev integer NOT NULL,
    content_hash char(64) NOT NULL CHECK (content_hash ~ '^[0-9a-f]{64}$'),
    telegram_user_id bigint NOT NULL,
    telegram_update_id bigint NOT NULL,
    github_run_id bigint NOT NULL,
    approved_at timestamptz NOT NULL DEFAULT now(),
    created_at timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (draft_id, rev, content_hash)
        REFERENCES draft_revisions (draft_id, rev, content_hash)
);

CREATE TABLE telegram_updates (
    update_id bigint PRIMARY KEY,
    kind text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE pending_prompts (
    id uuid PRIMARY KEY DEFAULT uuidv7(),
    prompt_message_id bigint,
    chat_id bigint NOT NULL,
    draft_id uuid NOT NULL,
    rev integer NOT NULL,
    action text NOT NULL CHECK (action IN ('edit_price', 'edit_text')),
    expires_at timestamptz NOT NULL,
    consumed_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    -- Telegram message ids are unique per chat, not globally.
    UNIQUE (chat_id, prompt_message_id),
    FOREIGN KEY (draft_id, rev) REFERENCES draft_revisions (draft_id, rev)
);
CREATE INDEX pending_prompts_draft_id_idx ON pending_prompts (draft_id);

-- Append only and without foreign keys, so purges never touch it.
CREATE TABLE audit_log (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    at timestamptz NOT NULL DEFAULT now(),
    actor text NOT NULL CHECK (actor IN ('runner', 'owner', 'mcp', 'system')),
    event text NOT NULL,
    draft_id uuid,
    project_id bigint,
    trace_id text,
    details jsonb NOT NULL DEFAULT '{}'
);
CREATE INDEX audit_log_draft_id_at_idx ON audit_log (draft_id, at);

CREATE TABLE llm_calls (
    id uuid PRIMARY KEY DEFAULT uuidv7(),
    created_at timestamptz NOT NULL DEFAULT now(),
    trace_id text NOT NULL,
    draft_id uuid,
    project_id bigint,
    role text NOT NULL,
    provider text NOT NULL,
    model text NOT NULL,
    prompt_version text NOT NULL,
    input_tokens integer CHECK (input_tokens >= 0),
    output_tokens integer CHECK (output_tokens >= 0),
    latency_ms integer CHECK (latency_ms >= 0),
    cost_usd_micros bigint CHECK (cost_usd_micros >= 0),
    outcome text NOT NULL,
    error text
);
CREATE INDEX llm_calls_created_at_idx ON llm_calls (created_at);

CREATE TABLE runs (
    id uuid PRIMARY KEY DEFAULT uuidv7(),
    kind text NOT NULL CHECK (kind IN ('hourly', 'event', 'reconcile', 'mcp_task')),
    github_run_id bigint,
    started_at timestamptz NOT NULL DEFAULT now(),
    finished_at timestamptz,
    outcome text,
    capped boolean NOT NULL DEFAULT false,
    projects_seen integer NOT NULL DEFAULT 0 CHECK (projects_seen >= 0),
    projects_triaged integer NOT NULL DEFAULT 0 CHECK (projects_triaged >= 0),
    drafts_created integer NOT NULL DEFAULT 0 CHECK (drafts_created >= 0),
    llm_cost_usd_micros bigint NOT NULL DEFAULT 0 CHECK (llm_cost_usd_micros >= 0),
    error text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX runs_kind_started_at_idx ON runs (kind, started_at DESC);

CREATE TABLE runtime_state (
    id integer PRIMARY KEY CHECK (id = 1),
    paused boolean NOT NULL DEFAULT false,
    pause_reason text,
    last_discovery_watermark timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);
INSERT INTO runtime_state (id) VALUES (1);

CREATE TRIGGER clients_set_updated_at BEFORE UPDATE ON clients
    FOR EACH ROW EXECUTE FUNCTION set_updated_at();
CREATE TRIGGER projects_set_updated_at BEFORE UPDATE ON projects
    FOR EACH ROW EXECUTE FUNCTION set_updated_at();
CREATE TRIGGER drafts_set_updated_at BEFORE UPDATE ON drafts
    FOR EACH ROW EXECUTE FUNCTION set_updated_at();
CREATE TRIGGER approval_tokens_set_updated_at BEFORE UPDATE ON approval_tokens
    FOR EACH ROW EXECUTE FUNCTION set_updated_at();
CREATE TRIGGER pending_prompts_set_updated_at BEFORE UPDATE ON pending_prompts
    FOR EACH ROW EXECUTE FUNCTION set_updated_at();
CREATE TRIGGER runs_set_updated_at BEFORE UPDATE ON runs
    FOR EACH ROW EXECUTE FUNCTION set_updated_at();
CREATE TRIGGER runtime_state_set_updated_at BEFORE UPDATE ON runtime_state
    FOR EACH ROW EXECUTE FUNCTION set_updated_at();
"""

# ADR 0002 grant matrix. Column lists keep roles from choosing columns they must
# not control: the laptop role creates drafts only with the columns a new draft
# needs and may only change status (0002 restricts which statuses); nobody sets
# audit ids, timestamps or (from 0002) the actor; token and prompt updates are
# limited to consuming them.
GRANTS_SQL = """
REVOKE ALL ON clients, projects, project_analyses, drafts, draft_revisions,
    approval_tokens, approvals, telegram_updates, pending_prompts, audit_log,
    llm_calls, runs, runtime_state FROM PUBLIC;
REVOKE ALL ON FUNCTION set_updated_at(), utf16_length(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION utf16_length(text)
    TO fa_drafter, fa_approver, fa_mcp, fa_maintenance;

GRANT USAGE ON SCHEMA public TO fa_drafter, fa_approver, fa_mcp, fa_maintenance;

GRANT INSERT (actor, event, draft_id, project_id, trace_id, details) ON audit_log
    TO fa_drafter, fa_approver, fa_mcp, fa_maintenance;
GRANT SELECT ON audit_log TO fa_drafter, fa_approver, fa_mcp, fa_maintenance;

GRANT SELECT, INSERT, UPDATE ON clients, projects, runs TO fa_drafter;
GRANT SELECT, INSERT ON drafts TO fa_drafter;
-- The runner claims, submits, reconciles and records card messages; it never
-- re-attributes a draft or changes which revision is current.
GRANT UPDATE (status, claimed_at, submit_attempts, unknown_recoveries, submitted_remote_id,
    telegram_chat_id, telegram_message_id) ON drafts TO fa_drafter;
GRANT SELECT, INSERT ON project_analyses, draft_revisions, llm_calls TO fa_drafter;
GRANT SELECT, INSERT ON approval_tokens TO fa_drafter;
GRANT UPDATE (used_at) ON approval_tokens TO fa_drafter;
GRANT SELECT ON approvals TO fa_drafter;
GRANT SELECT ON pending_prompts TO fa_drafter;
GRANT UPDATE (consumed_at) ON pending_prompts TO fa_drafter;
GRANT SELECT ON runtime_state TO fa_drafter;
-- The runner only advances the discovery watermark; only decide may pause or resume.
GRANT UPDATE (last_discovery_watermark) ON runtime_state TO fa_drafter;

GRANT SELECT ON clients, projects, project_analyses, runs TO fa_approver;
GRANT SELECT ON drafts, runtime_state TO fa_approver;
-- Decide applies the owner's decisions and edits (a new current revision and card).
GRANT UPDATE (status, current_rev, telegram_message_id) ON drafts TO fa_approver;
GRANT UPDATE (paused, pause_reason) ON runtime_state TO fa_approver;
GRANT SELECT, INSERT ON draft_revisions, approvals, telegram_updates TO fa_approver;
GRANT SELECT, INSERT ON approval_tokens, pending_prompts TO fa_approver;
GRANT UPDATE (used_at) ON approval_tokens TO fa_approver;
GRANT UPDATE (prompt_message_id, consumed_at) ON pending_prompts TO fa_approver;

GRANT SELECT ON clients, projects, project_analyses, drafts, draft_revisions, runs,
    runtime_state TO fa_mcp;
GRANT INSERT (project_id, fit_score, skill_overlap, est_hours_low, est_hours_high,
    complexity, worth_low_minor, worth_high_minor, budget_realism, competition_summary,
    red_flags, prompt_versions, trace_id) ON project_analyses TO fa_mcp;
GRANT INSERT (kind, project_id, thread_id, source, injection_flag, expires_at) ON drafts
    TO fa_mcp;
GRANT UPDATE (status) ON drafts TO fa_mcp;
GRANT INSERT (draft_id, rev, amount_minor, currency, period_days, text, content_hash,
    author, floor_minor, ceiling_minor, exchange_rate, hours_low_clamped,
    policy_adjustments) ON draft_revisions TO fa_mcp;

GRANT SELECT, UPDATE, DELETE ON clients, projects TO fa_maintenance;
GRANT SELECT, DELETE ON project_analyses, drafts, draft_revisions, approval_tokens,
    approvals, telegram_updates, pending_prompts, llm_calls, runs TO fa_maintenance;
GRANT SELECT ON runtime_state TO fa_maintenance;
"""

DOWNGRADE_SQL = """
DROP TABLE IF EXISTS runtime_state, runs, llm_calls, audit_log, pending_prompts,
    telegram_updates, approvals, approval_tokens, draft_revisions, drafts,
    project_analyses, projects, clients;
DROP FUNCTION IF EXISTS set_updated_at(), utf16_length(text);
REVOKE ALL ON SCHEMA public FROM fa_drafter, fa_approver, fa_mcp, fa_maintenance;
DROP ROLE IF EXISTS fa_drafter, fa_approver, fa_mcp, fa_maintenance;
DO $$
BEGIN
    EXECUTE format('GRANT TEMPORARY ON DATABASE %I TO PUBLIC', current_database());
END
$$;
"""


PRECONDITIONS_SQL = """
DO $$
BEGIN
    -- utf16_length relies on ascii() returning code points, true for UTF8 only;
    -- uuidv7() exists from PostgreSQL 18.
    IF current_setting('server_encoding') <> 'UTF8' THEN
        RAISE EXCEPTION 'the database must use UTF8 encoding';
    END IF;
    IF current_setting('server_version_num')::integer < 180000 THEN
        RAISE EXCEPTION 'PostgreSQL 18 or later is required';
    END IF;
END
$$;
"""


def upgrade() -> None:
    op.execute(PRECONDITIONS_SQL)
    op.execute(ROLES_SQL)
    op.execute(DATABASE_HARDENING_SQL)
    op.execute(TABLES_SQL)
    op.execute(GRANTS_SQL)


def downgrade() -> None:
    op.execute(DOWNGRADE_SQL)
