"""Behavioural guards: status machine, approvals, revisions, role limits, audit.

Revision ID: 0002
Revises: 0001
Create Date: 2026-11-09

Implements the 0002 requirements recorded in revision 0001 (spec section 5,
ADR 0002, ADR 0004 and the PR 7 and PR 9 reviews):

* the draft status machine on UPDATE (mirrors domain/transitions.py ALLOWED; a
  test keeps the two identical) and on INSERT (new drafts start clean);
* approved only with an approval for the current revision and its exact hash,
  and not after the draft expired; an unknown submit outcome returns to approved
  once and must count the retry;
* revisions are immutable, numbered 1, 2, 3, keep the price snapshot of the
  previous revision, and cannot be added once a draft left awaiting_approval;
  current_rev cannot advance once an approval exists (an approval is final);
* the laptop role (fa_mcp) gets source and author forced to mcp, a capped expiry,
  revision 1 only on its own drafts, and may only cancel its own waiting drafts;
  the runner (fa_drafter) writes only revision 1, authored by the llm;
* approvals only for a waiting draft's current revision; approval_tokens.used_at
  is write once; audit_log.actor comes from the database role, one group per login.

Concurrency: the revision and approval guards lock the draft row (FOR NO KEY
UPDATE), so they serialise with status and current_rev changes on that draft and
cannot act on a stale view; NO KEY UPDATE avoids the deadlock two FOR SHARE
lockers that both update would hit, and does not block foreign key checks.

Every function is SECURITY INVOKER (the caller's own grants apply), pins
search_path and uses schema qualified names; EXECUTE is revoked from PUBLIC and
granted only on the caller_is helper. Every guard refusal at run time carries a
stable CONSTRAINT name (psycopg diag.constraint_name) so callers and tests can
tell rules apart; the one migration time precondition below is not a guard and
has none. Callers are identified by current_user through role privileges (USAGE),
and roles with SUPERUSER or CREATEROLE (the owner) are never app roles; the
upgrade refuses to run only if a migrating role without either attribute
inherits an fa_ role, since the guards would then mistake it for that app role.

Reversible only while the database holds no real data: downgrade drops the
triggers and functions and leaves 0001 exactly as it was. After go live roll back
by a forward fix.
"""

from __future__ import annotations

from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

PRECONDITIONS_SQL = """
DO $$
BEGIN
    -- caller_is never treats a superuser or a CREATEROLE role as an app role, so
    -- an owner with CREATEROLE may inherit fa_ roles (createrole_self_grant).
    -- An owner without CREATEROLE that inherits one would be mistaken for that
    -- app role by every guard, so refuse to continue in that case only.
    IF EXISTS (
        SELECT 1
        FROM unnest(ARRAY['fa_drafter', 'fa_approver', 'fa_mcp', 'fa_maintenance']) AS r
        WHERE pg_has_role(current_user, r, 'USAGE')
    ) AND NOT (
        SELECT rolsuper OR rolcreaterole FROM pg_catalog.pg_roles WHERE rolname = current_user
    ) THEN
        RAISE EXCEPTION 'the migrating role must not inherit an fa_ role';
    END IF;
END
$$;
"""

HELPERS_SQL = """
-- True when the current role acts with the privileges of app_role (directly or
-- through SET ROLE). Superusers and roles that can create roles (the owner) are
-- never app roles: that holds structurally, even if a provider setting such as
-- createrole_self_grant later makes the owner inherit logins it provisions. No
-- app login is ever given CREATEROLE.
CREATE FUNCTION public.caller_is(app_role text) RETURNS boolean
    LANGUAGE sql
    STABLE
    SET search_path = pg_catalog, pg_temp
AS $$
    SELECT pg_has_role(current_user, app_role, 'USAGE')
        AND NOT r.rolsuper
        AND NOT r.rolcreaterole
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
                USING ERRCODE = 'check_violation', CONSTRAINT = 'draft_insert_clean';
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
            USING ERRCODE = 'insufficient_privilege', CONSTRAINT = 'draft_laptop_cancel_only';
    END IF;

    IF NEW.current_rev <> OLD.current_rev THEN
        IF OLD.status <> 'awaiting_approval' OR NEW.status <> 'awaiting_approval'
            OR NEW.current_rev <> OLD.current_rev + 1 THEN
            RAISE EXCEPTION 'current_rev may only advance by one while awaiting approval'
                USING ERRCODE = 'check_violation', CONSTRAINT = 'draft_current_rev_rule';
        END IF;
        PERFORM 1 FROM public.draft_revisions
        WHERE draft_id = NEW.id AND rev = NEW.current_rev;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'current_rev must name an existing revision'
                USING ERRCODE = 'check_violation', CONSTRAINT = 'draft_current_rev_exists';
        END IF;
        -- An approval is final: moving on would leave a draft that can never be
        -- approved again (one immutable approval per draft).
        PERFORM 1 FROM public.approvals WHERE draft_id = NEW.id;
        IF FOUND THEN
            RAISE EXCEPTION 'current_rev cannot change once the draft has an approval'
                USING ERRCODE = 'check_violation',
                      CONSTRAINT = 'draft_current_rev_after_approval';
        END IF;
    END IF;

    IF NEW.unknown_recoveries <> OLD.unknown_recoveries
        AND NOT (
            OLD.status = 'submit_unknown' AND NEW.status = 'approved'
            AND NEW.unknown_recoveries = OLD.unknown_recoveries + 1
        ) THEN
        RAISE EXCEPTION 'unknown_recoveries changes only when an unknown outcome is retried'
            USING ERRCODE = 'check_violation', CONSTRAINT = 'draft_recoveries_rule';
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
                USING ERRCODE = 'check_violation', CONSTRAINT = 'draft_status_edge';
        END IF;

        -- Retrying an unknown outcome must count the retry, so the once only rule
        -- cannot be skipped by leaving the counter alone.
        IF OLD.status = 'submit_unknown' AND NEW.status = 'approved' AND (
            OLD.unknown_recoveries >= 1
            OR NEW.unknown_recoveries <> OLD.unknown_recoveries + 1
        ) THEN
            RAISE EXCEPTION 'an unknown outcome may be retried only once, counting the retry'
                USING ERRCODE = 'check_violation', CONSTRAINT = 'draft_retry_once';
        END IF;

        -- clock_timestamp(), not now(): a long open transaction must not freeze time.
        IF OLD.status = 'awaiting_approval' AND NEW.status = 'approved'
            AND OLD.expires_at < clock_timestamp() THEN
            RAISE EXCEPTION 'an expired draft cannot be approved'
                USING ERRCODE = 'check_violation', CONSTRAINT = 'draft_approval_expired';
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
                    USING ERRCODE = 'check_violation', CONSTRAINT = 'draft_approval_required';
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
            USING ERRCODE = 'insufficient_privilege', CONSTRAINT = 'revision_immutable';
    END IF;
    IF TG_OP = 'DELETE' THEN
        IF NOT public.caller_is('fa_maintenance') THEN
            RAISE EXCEPTION 'only maintenance may delete draft revisions'
                USING ERRCODE = 'insufficient_privilege',
                      CONSTRAINT = 'revision_delete_maintenance';
        END IF;
        -- Retention and erasure only touch finished drafts.
        PERFORM 1 FROM public.drafts
        WHERE id = OLD.draft_id
        AND status IN ('submitted', 'failed', 'rejected', 'expired', 'cancelled');
        IF NOT FOUND THEN
            RAISE EXCEPTION 'revisions of an unfinished draft cannot be deleted'
                USING ERRCODE = 'check_violation', CONSTRAINT = 'revision_delete_terminal';
        END IF;
        RETURN OLD;
    END IF;

    -- Lock the draft so a concurrent status or current_rev change waits for us,
    -- or we see its result.
    SELECT * INTO draft FROM public.drafts WHERE id = NEW.draft_id FOR NO KEY UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'revision for a missing draft'
            USING ERRCODE = 'foreign_key_violation', CONSTRAINT = 'revision_missing_draft';
    END IF;
    IF draft.status <> 'awaiting_approval' THEN
        RAISE EXCEPTION 'revisions can only be added while the draft awaits approval'
            USING ERRCODE = 'check_violation', CONSTRAINT = 'revision_draft_not_waiting';
    END IF;

    SELECT max(rev) INTO last_rev FROM public.draft_revisions WHERE draft_id = NEW.draft_id;
    IF NEW.rev <> coalesce(last_rev, 0) + 1 THEN
        RAISE EXCEPTION 'revisions are numbered 1, 2, 3 without gaps'
            USING ERRCODE = 'check_violation', CONSTRAINT = 'revision_numbering';
    END IF;

    IF public.caller_is('fa_mcp') THEN
        IF draft.source <> 'mcp' OR NEW.rev <> 1 THEN
            RAISE EXCEPTION 'the laptop role may only add the first revision of its own drafts'
                USING ERRCODE = 'insufficient_privilege', CONSTRAINT = 'revision_laptop_scope';
        END IF;
        NEW.author := 'mcp';
    ELSIF public.caller_is('fa_drafter') THEN
        -- The runner drafts; later revisions are the owner's edits through decide.
        IF NEW.rev <> 1 THEN
            RAISE EXCEPTION 'the runner may only add the first revision'
                USING ERRCODE = 'insufficient_privilege', CONSTRAINT = 'revision_runner_scope';
        END IF;
        NEW.author := 'llm';
    END IF;

    -- An approval is final: a revision added after it could never become current.
    -- The laptop may only add revision 1, and no approval can exist before a
    -- revision does (approvals reference one), so the laptop, which cannot read
    -- approvals, never needs this check.
    IF NOT public.caller_is('fa_mcp') THEN
        PERFORM 1 FROM public.approvals WHERE draft_id = NEW.draft_id;
        IF FOUND THEN
            RAISE EXCEPTION 'no revisions can be added once the draft has an approval'
                USING ERRCODE = 'check_violation', CONSTRAINT = 'revision_after_approval';
        END IF;
    END IF;

    IF draft.kind = 'bid' THEN
        IF NEW.amount_minor IS NULL OR NEW.floor_minor IS NULL OR NEW.exchange_rate IS NULL THEN
            RAISE EXCEPTION 'a bid revision needs a price and a price policy snapshot'
                USING ERRCODE = 'check_violation', CONSTRAINT = 'revision_bid_price';
        END IF;
    ELSIF NEW.amount_minor IS NOT NULL OR NEW.floor_minor IS NOT NULL
        OR NEW.exchange_rate IS NOT NULL OR NEW.hours_low_clamped IS NOT NULL THEN
        RAISE EXCEPTION 'a reply revision has no price'
            USING ERRCODE = 'check_violation', CONSTRAINT = 'revision_reply_price';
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
                USING ERRCODE = 'check_violation', CONSTRAINT = 'revision_snapshot';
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
        RAISE EXCEPTION 'approvals are immutable'
            USING ERRCODE = 'insufficient_privilege', CONSTRAINT = 'approval_immutable';
    END IF;
    IF TG_OP = 'DELETE' THEN
        IF NOT public.caller_is('fa_maintenance') THEN
            RAISE EXCEPTION 'only maintenance may delete approvals'
                USING ERRCODE = 'insufficient_privilege',
                      CONSTRAINT = 'approval_delete_maintenance';
        END IF;
        -- An approved but unsent draft must keep the approval it will be sent on.
        PERFORM 1 FROM public.drafts
        WHERE id = OLD.draft_id
        AND status IN ('submitted', 'failed', 'rejected', 'expired', 'cancelled');
        IF NOT FOUND THEN
            RAISE EXCEPTION 'the approval of an unfinished draft cannot be deleted'
                USING ERRCODE = 'check_violation', CONSTRAINT = 'approval_delete_terminal';
        END IF;
        RETURN OLD;
    END IF;
    -- Lock the draft so an edit moving current_rev cannot slip past this check.
    SELECT * INTO draft FROM public.drafts WHERE id = NEW.draft_id FOR NO KEY UPDATE;
    IF NOT FOUND OR draft.status <> 'awaiting_approval' OR NEW.rev <> draft.current_rev THEN
        RAISE EXCEPTION 'only the current revision of a waiting draft can be approved'
            USING ERRCODE = 'check_violation', CONSTRAINT = 'approval_current_waiting';
    END IF;
    -- Write the draft row (no change): a concurrent edit at REPEATABLE READ or
    -- SERIALIZABLE that cannot see this approval then fails to serialise instead
    -- of moving current_rev past it. At READ COMMITTED the lock alone suffices.
    UPDATE public.drafts SET status = status WHERE id = NEW.draft_id;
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
        RAISE EXCEPTION 'a used token stays used'
            USING ERRCODE = 'check_violation', CONSTRAINT = 'token_used_once';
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
DECLARE
    is_mcp boolean := public.caller_is('fa_mcp');
    is_approver boolean := public.caller_is('fa_approver');
    is_drafter boolean := public.caller_is('fa_drafter');
    is_maintenance boolean := public.caller_is('fa_maintenance');
BEGIN
    -- One fa_ group per login (ADR 0002): an ambiguous writer is refused rather
    -- than attributed by precedence.
    IF is_mcp::integer + is_approver::integer + is_drafter::integer
        + is_maintenance::integer > 1 THEN
        RAISE EXCEPTION 'a login must belong to exactly one fa_ group'
            USING ERRCODE = 'insufficient_privilege', CONSTRAINT = 'audit_one_group';
    END IF;
    -- The actor is who the database says is writing, not what the caller claims.
    IF is_mcp THEN
        NEW.actor := 'mcp';
    ELSIF is_approver THEN
        NEW.actor := 'owner';
    ELSIF is_drafter THEN
        NEW.actor := 'runner';
    ELSIF is_maintenance THEN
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
    op.execute(PRECONDITIONS_SQL)
    op.execute(HELPERS_SQL)
    op.execute(DRAFTS_SQL)
    op.execute(REVISIONS_SQL)
    op.execute(APPROVALS_SQL)
    op.execute(TOKENS_AND_AUDIT_SQL)


def downgrade() -> None:
    op.execute(DOWNGRADE_SQL)
