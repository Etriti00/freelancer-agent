"""Behavioural guards: status machine, approvals, revisions, laptop limits, audit.

Revision ID: 0002
Revises: 0001
Create Date: 2026-11-09

Implements the 0002 requirements recorded in revision 0001 (spec section 5,
ADR 0002, ADR 0004 and the PR 7 reviews):

* the draft status machine on UPDATE (mirrors domain/transitions.py ALLOWED; a
  test keeps the two identical) and on INSERT (new drafts start clean);
* approved only with an approval for the current revision and its exact hash;
  an unknown submit outcome may return to approved once;
* revisions are immutable, numbered 1, 2, 3, keep the price snapshot of the
  previous revision, and cannot be added once a draft left awaiting_approval;
* the laptop role (fa_mcp) gets source and author forced to mcp, a capped expiry,
  revision 1 only on its own drafts, and may only cancel its own waiting drafts;
* approvals only for a waiting draft's current revision; approval_tokens.used_at
  is write once; audit_log.actor comes from the database role.

Every function is SECURITY INVOKER (the caller's own grants apply), pins
search_path and uses schema qualified names; EXECUTE is revoked from PUBLIC and
granted only where a trigger function calls a helper. Callers are identified by
current_user through role privileges (USAGE), never by membership alone: the
owner administers every fa_ role without inheriting it.

Reversible only while the database holds no real data: downgrade drops the
triggers and functions. After go live roll back by a forward fix.
"""

from __future__ import annotations

from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

HELPERS_SQL = """
-- True when the current role acts with the privileges of app_role (directly or
-- through SET ROLE). Superusers and the owner are not treated as app roles.
CREATE FUNCTION public.caller_is(app_role text) RETURNS boolean
    LANGUAGE sql
    STABLE
    SET search_path = pg_catalog, pg_temp
AS $$
    SELECT pg_has_role(current_user, app_role, 'USAGE') AND NOT r.rolsuper
    FROM pg_catalog.pg_roles AS r
    WHERE r.rolname = current_user
$$;
REVOKE ALL ON FUNCTION public.caller_is(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.caller_is(text)
    TO fa_drafter, fa_approver, fa_mcp, fa_maintenance;
"""

DRAFTS_SQL = """
CREATE FUNCTION public.drafts_guard() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    approved_hash char(64);
    revision_hash char(64);
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF NEW.status <> 'awaiting_approval' OR NEW.current_rev <> 1
            OR NEW.unknown_recoveries <> 0 OR NEW.submit_attempts <> 0
            OR NEW.claimed_at IS NOT NULL OR NEW.submitted_remote_id IS NOT NULL THEN
            RAISE EXCEPTION 'a new draft must start awaiting approval at revision 1'
                USING ERRCODE = 'check_violation';
        END IF;
        IF public.caller_is('fa_mcp') THEN
            NEW.source := 'mcp';
            NEW.expires_at := least(NEW.expires_at, now() + interval '7 days');
        END IF;
        RETURN NEW;
    END IF;

    -- The laptop may only cancel its own waiting drafts (column grants already
    -- limit it to the status column).
    IF public.caller_is('fa_mcp') AND NOT (
        OLD.source = 'mcp'
        AND OLD.status = 'awaiting_approval'
        AND NEW.status = 'cancelled'
    ) THEN
        RAISE EXCEPTION 'the laptop role may only cancel its own waiting drafts'
            USING ERRCODE = 'insufficient_privilege';
    END IF;

    IF NEW.current_rev <> OLD.current_rev THEN
        IF OLD.status <> 'awaiting_approval' OR NEW.status <> 'awaiting_approval'
            OR NEW.current_rev <> OLD.current_rev + 1 THEN
            RAISE EXCEPTION 'current_rev may only advance by one while awaiting approval'
                USING ERRCODE = 'check_violation';
        END IF;
        PERFORM 1 FROM public.draft_revisions
        WHERE draft_id = NEW.id AND rev = NEW.current_rev;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'current_rev must name an existing revision'
                USING ERRCODE = 'foreign_key_violation';
        END IF;
    END IF;

    IF NEW.unknown_recoveries <> OLD.unknown_recoveries
        AND NOT (
            OLD.status = 'submit_unknown' AND NEW.status = 'approved'
            AND NEW.unknown_recoveries = OLD.unknown_recoveries + 1
        ) THEN
        RAISE EXCEPTION 'unknown_recoveries changes only when an unknown outcome is retried'
            USING ERRCODE = 'check_violation';
    END IF;

    IF NEW.status IS DISTINCT FROM OLD.status THEN
        IF (OLD.status, NEW.status) NOT IN (
            ('awaiting_approval', 'approved'),
            ('awaiting_approval', 'rejected'),
            ('awaiting_approval', 'expired'),
            ('awaiting_approval', 'cancelled'),
            ('approved', 'submitting'),
            ('approved', 'cancelled'),
            ('submitting', 'submitted'),
            ('submitting', 'cancelled'),
            ('submitting', 'approved'),
            ('submitting', 'failed'),
            ('submitting', 'submit_unknown'),
            ('submit_unknown', 'submitted'),
            ('submit_unknown', 'approved'),
            ('submit_unknown', 'failed')
        ) THEN
            RAISE EXCEPTION 'draft status % -> % is not allowed', OLD.status, NEW.status
                USING ERRCODE = 'check_violation';
        END IF;

        -- Retrying an unknown outcome must count the retry, so the once only rule
        -- cannot be skipped by leaving the counter alone.
        IF OLD.status = 'submit_unknown' AND NEW.status = 'approved' AND (
            OLD.unknown_recoveries >= 1
            OR NEW.unknown_recoveries <> OLD.unknown_recoveries + 1
        ) THEN
            RAISE EXCEPTION 'an unknown outcome may be retried only once, counting the retry'
                USING ERRCODE = 'check_violation';
        END IF;

        IF NEW.status = 'approved' THEN
            SELECT a.content_hash INTO approved_hash
            FROM public.approvals AS a
            WHERE a.draft_id = NEW.id AND a.rev = NEW.current_rev;
            SELECT r.content_hash INTO revision_hash
            FROM public.draft_revisions AS r
            WHERE r.draft_id = NEW.id AND r.rev = NEW.current_rev;
            IF approved_hash IS NULL OR approved_hash IS DISTINCT FROM revision_hash THEN
                RAISE EXCEPTION 'approved needs an approval of the current revision content'
                    USING ERRCODE = 'check_violation';
            END IF;
        END IF;
    END IF;
    RETURN NEW;
END;
$$;
REVOKE ALL ON FUNCTION public.drafts_guard() FROM PUBLIC;
CREATE TRIGGER drafts_guard BEFORE INSERT OR UPDATE ON public.drafts
    FOR EACH ROW EXECUTE FUNCTION public.drafts_guard();
"""

REVISIONS_SQL = """
CREATE FUNCTION public.draft_revisions_guard() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    draft public.drafts%ROWTYPE;
    previous public.draft_revisions%ROWTYPE;
    last_rev integer;
BEGIN
    IF TG_OP = 'UPDATE' THEN
        RAISE EXCEPTION 'draft revisions are immutable'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF TG_OP = 'DELETE' THEN
        IF NOT public.caller_is('fa_maintenance') THEN
            RAISE EXCEPTION 'only maintenance may delete draft revisions'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        RETURN OLD;
    END IF;

    SELECT * INTO draft FROM public.drafts WHERE id = NEW.draft_id;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'revision for a missing draft' USING ERRCODE = 'foreign_key_violation';
    END IF;
    IF draft.status <> 'awaiting_approval' THEN
        RAISE EXCEPTION 'revisions can only be added while the draft awaits approval'
            USING ERRCODE = 'check_violation';
    END IF;

    SELECT max(rev) INTO last_rev FROM public.draft_revisions WHERE draft_id = NEW.draft_id;
    IF NEW.rev <> coalesce(last_rev, 0) + 1 THEN
        RAISE EXCEPTION 'revisions are numbered 1, 2, 3 without gaps'
            USING ERRCODE = 'check_violation';
    END IF;

    IF public.caller_is('fa_mcp') THEN
        IF draft.source <> 'mcp' OR NEW.rev <> 1 THEN
            RAISE EXCEPTION 'the laptop role may only add the first revision of its own drafts'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        NEW.author := 'mcp';
    END IF;

    IF draft.kind = 'bid' THEN
        IF NEW.amount_minor IS NULL OR NEW.floor_minor IS NULL OR NEW.exchange_rate IS NULL THEN
            RAISE EXCEPTION 'a bid revision needs a price and a price policy snapshot'
                USING ERRCODE = 'check_violation';
        END IF;
    ELSIF NEW.amount_minor IS NOT NULL OR NEW.floor_minor IS NOT NULL
        OR NEW.exchange_rate IS NOT NULL OR NEW.hours_low_clamped IS NOT NULL THEN
        RAISE EXCEPTION 'a reply revision has no price' USING ERRCODE = 'check_violation';
    END IF;

    IF NEW.rev > 1 THEN
        SELECT * INTO previous FROM public.draft_revisions
        WHERE draft_id = NEW.draft_id AND rev = NEW.rev - 1;
        IF NEW.floor_minor IS DISTINCT FROM previous.floor_minor
            OR NEW.ceiling_minor IS DISTINCT FROM previous.ceiling_minor
            OR NEW.exchange_rate IS DISTINCT FROM previous.exchange_rate
            OR NEW.hours_low_clamped IS DISTINCT FROM previous.hours_low_clamped
            OR NEW.currency IS DISTINCT FROM previous.currency THEN
            RAISE EXCEPTION 'a revision must keep the price snapshot of the one before'
                USING ERRCODE = 'check_violation';
        END IF;
    END IF;
    RETURN NEW;
END;
$$;
REVOKE ALL ON FUNCTION public.draft_revisions_guard() FROM PUBLIC;
CREATE TRIGGER draft_revisions_guard BEFORE INSERT OR UPDATE OR DELETE
    ON public.draft_revisions
    FOR EACH ROW EXECUTE FUNCTION public.draft_revisions_guard();
"""

APPROVALS_SQL = """
CREATE FUNCTION public.approvals_guard() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    draft public.drafts%ROWTYPE;
BEGIN
    IF TG_OP = 'UPDATE' THEN
        RAISE EXCEPTION 'approvals are immutable' USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF TG_OP = 'DELETE' THEN
        IF NOT public.caller_is('fa_maintenance') THEN
            RAISE EXCEPTION 'only maintenance may delete approvals'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        RETURN OLD;
    END IF;
    SELECT * INTO draft FROM public.drafts WHERE id = NEW.draft_id;
    IF NOT FOUND OR draft.status <> 'awaiting_approval' OR NEW.rev <> draft.current_rev THEN
        RAISE EXCEPTION 'only the current revision of a waiting draft can be approved'
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$;
REVOKE ALL ON FUNCTION public.approvals_guard() FROM PUBLIC;
CREATE TRIGGER approvals_guard BEFORE INSERT OR UPDATE OR DELETE ON public.approvals
    FOR EACH ROW EXECUTE FUNCTION public.approvals_guard();
"""

TOKENS_AND_AUDIT_SQL = """
CREATE FUNCTION public.approval_tokens_guard() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    IF OLD.used_at IS NOT NULL AND NEW.used_at IS DISTINCT FROM OLD.used_at THEN
        RAISE EXCEPTION 'a used token stays used' USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$;
REVOKE ALL ON FUNCTION public.approval_tokens_guard() FROM PUBLIC;
CREATE TRIGGER approval_tokens_guard BEFORE UPDATE ON public.approval_tokens
    FOR EACH ROW EXECUTE FUNCTION public.approval_tokens_guard();

CREATE FUNCTION public.audit_log_actor() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    -- The actor is who the database says is writing, not what the caller claims.
    IF public.caller_is('fa_mcp') THEN
        NEW.actor := 'mcp';
    ELSIF public.caller_is('fa_approver') THEN
        NEW.actor := 'owner';
    ELSIF public.caller_is('fa_drafter') THEN
        NEW.actor := 'runner';
    ELSIF public.caller_is('fa_maintenance') THEN
        NEW.actor := 'system';
    END IF;
    RETURN NEW;
END;
$$;
REVOKE ALL ON FUNCTION public.audit_log_actor() FROM PUBLIC;
CREATE TRIGGER audit_log_actor BEFORE INSERT ON public.audit_log
    FOR EACH ROW EXECUTE FUNCTION public.audit_log_actor();
"""

DOWNGRADE_SQL = """
DROP TRIGGER IF EXISTS audit_log_actor ON public.audit_log;
DROP TRIGGER IF EXISTS approval_tokens_guard ON public.approval_tokens;
DROP TRIGGER IF EXISTS approvals_guard ON public.approvals;
DROP TRIGGER IF EXISTS draft_revisions_guard ON public.draft_revisions;
DROP TRIGGER IF EXISTS drafts_guard ON public.drafts;
DROP FUNCTION IF EXISTS public.audit_log_actor(), public.approval_tokens_guard(),
    public.approvals_guard(), public.draft_revisions_guard(), public.drafts_guard(),
    public.caller_is(text);
"""


def upgrade() -> None:
    op.execute(HELPERS_SQL)
    op.execute(DRAFTS_SQL)
    op.execute(REVISIONS_SQL)
    op.execute(APPROVALS_SQL)
    op.execute(TOKENS_AND_AUDIT_SQL)


def downgrade() -> None:
    op.execute(DOWNGRADE_SQL)
