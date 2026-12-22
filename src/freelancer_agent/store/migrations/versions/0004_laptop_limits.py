"""Limit what the laptop role can hold up, and age claims by the database clock.

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-22

The laptop (fa_mcp) is outside the trust boundary (ADR 0004). It could not approve
or send anything, but it could stop others from doing so:

* **Row locks.** ``UPDATE (status)`` on drafts also allowed ``SELECT ... FOR UPDATE``
  on every draft, so an open transaction could freeze card sending and approvals.
  The privilege is gone, and with it cancelling: any way to change a committed draft
  is a way to lock it. The owner rejects a laptop draft on its card. The laptop rule
  in ``drafts_guard`` (0002) is now out of reach and no second safeguard. The
  revisions guard no longer locks the draft for this role.
* **Drafts without a revision.** They have no card, yet held the one live bid slot of
  their project. A deferred constraint trigger refuses to commit any draft without
  revision 1, for every role. Laptop drafts must also last 2 hours, since an expired
  draft gets no card either.
* **Floods.** At most 5 laptop drafts may wait and at most 20 may be created in 24
  hours, so bad drafts and their notices cannot bury the owner's cards. Writers take
  a transaction level advisory lock, so parallel transactions cannot each see room;
  a snapshot older than that lock would, so this role must use READ COMMITTED. The
  creation time is the insert time, not the start of a transaction kept open.

What the role can still do is hold locks on rows it has just written itself: the
shared lock its foreign keys take on a project (which does not conflict with ``FOR NO
KEY UPDATE``), and the unique index entries of its at most 5 uncommitted drafts. The
connections of the other roles must bound that last wait with ``lock_timeout``.

Only the runner claims, and the database stamps the claim. An unknown outcome is
judged, and a released draft is claimed again, only once the last claim is 10 minutes old (the copy of
``CLAIM_STALLED_AFTER``; a test keeps the two equal): before that the first submit may
still reach Freelancer, and a retry could place a second bid. A bid that was found
settles the draft at any time.

Refuses to run while an unfinished draft without a revision, or a claimed draft
without a claim time, exists: such a draft needs a decision first.

Upgrade and downgrade lock drafts and draft_revisions completely until they commit,
and give up after the usual ``lock_timeout``: run them while no job is live. A later
migration that inserts drafts and then alters the table must first run ``SET
CONSTRAINTS drafts_need_revision IMMEDIATE``. Reversible: downgrade restores the grant
and the old guard and deletes no data.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from alembic import op

if TYPE_CHECKING:
    from alembic.script import ScriptDirectory

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None

# Locked first: a writer still open must not slip in between the check and the triggers.
PRECONDITIONS_SQL = """
LOCK TABLE public.drafts, public.draft_revisions IN ACCESS EXCLUSIVE MODE;
DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM public.drafts AS d
        WHERE d.status NOT IN ('submitted', 'failed', 'rejected', 'expired', 'cancelled')
        AND NOT EXISTS (
            SELECT 1 FROM public.draft_revisions AS r WHERE r.draft_id = d.id AND r.rev = 1
        )
    ) THEN
        RAISE EXCEPTION 'an unfinished draft has no revision: cancel it before this upgrade';
    END IF;
    IF EXISTS (
        SELECT 1 FROM public.drafts
        WHERE status IN ('submitting', 'submit_unknown') AND claimed_at IS NULL
    ) THEN
        RAISE EXCEPTION 'a claimed draft has no claim time: settle it before this upgrade';
    END IF;
END
$$;
"""

LOCKS_SQL = "REVOKE UPDATE (status) ON public.drafts FROM fa_mcp"

REVISIONS_GUARD_SQL = """
CREATE OR REPLACE FUNCTION public.draft_revisions_guard() RETURNS trigger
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

    IF public.caller_is('fa_mcp') THEN
        -- No lock: this role may not lock drafts, and needs none. A committed draft
        -- always has revision 1 (draft_has_revision), so the only draft it can add
        -- one to is the draft its own transaction has just created.
        SELECT * INTO draft FROM public.drafts WHERE id = NEW.draft_id;
    ELSE
        -- Lock the draft so a concurrent status or current_rev change waits for us,
        -- or we see its result.
        SELECT * INTO draft FROM public.drafts WHERE id = NEW.draft_id FOR NO KEY UPDATE;
    END IF;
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
"""

NEEDS_REVISION_SQL = """
CREATE FUNCTION public.drafts_need_revision() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    -- The draft may be gone again by the end of its own transaction.
    IF EXISTS (SELECT 1 FROM public.drafts WHERE id = NEW.id) AND NOT EXISTS (
        SELECT 1 FROM public.draft_revisions WHERE draft_id = NEW.id AND rev = 1
    ) THEN
        RAISE EXCEPTION 'a draft must be stored together with its first revision'
            USING ERRCODE = 'check_violation', CONSTRAINT = 'draft_has_revision';
    END IF;
    RETURN NULL;
END;
$$;
REVOKE ALL ON FUNCTION public.drafts_need_revision() FROM PUBLIC;
CREATE CONSTRAINT TRIGGER drafts_need_revision AFTER INSERT ON public.drafts
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION public.drafts_need_revision();
"""

LAPTOP_LIMITS_SQL = """
CREATE FUNCTION public.drafts_laptop_limits() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    waiting bigint;
    recent bigint;
BEGIN
    IF NOT public.caller_is('fa_mcp') THEN
        RETURN NEW;
    END IF;
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION 'laptop drafts must be created at READ COMMITTED'
            USING ERRCODE = 'insufficient_privilege', CONSTRAINT = 'draft_laptop_isolation';
    END IF;
    IF NEW.expires_at < clock_timestamp() + interval '2 hours' THEN
        RAISE EXCEPTION 'a laptop draft must last at least 2 hours'
            USING ERRCODE = 'check_violation', CONSTRAINT = 'draft_laptop_expiry';
    END IF;
    -- An arbitrary key, reserved for counting laptop drafts; used nowhere else.
    PERFORM pg_advisory_xact_lock(4604, 1);
    -- The column default is the start of the transaction, which can be days ago.
    NEW.created_at := clock_timestamp();
    SELECT count(*) FILTER (WHERE status = 'awaiting_approval'),
        count(*) FILTER (WHERE created_at > clock_timestamp() - interval '24 hours')
    INTO waiting, recent
    FROM public.drafts WHERE source = 'mcp';
    IF waiting >= 5 THEN
        RAISE EXCEPTION 'at most 5 laptop drafts may wait for the owner'
            USING ERRCODE = 'check_violation', CONSTRAINT = 'draft_laptop_waiting_limit';
    END IF;
    IF recent >= 20 THEN
        RAISE EXCEPTION 'at most 20 laptop drafts may be created in 24 hours'
            USING ERRCODE = 'check_violation', CONSTRAINT = 'draft_laptop_daily_limit';
    END IF;
    RETURN NEW;
END;
$$;
REVOKE ALL ON FUNCTION public.drafts_laptop_limits() FROM PUBLIC;
CREATE TRIGGER drafts_laptop_limits BEFORE INSERT ON public.drafts
    FOR EACH ROW EXECUTE FUNCTION public.drafts_laptop_limits();
"""

CLAIMS_SQL = """
CREATE FUNCTION public.drafts_claim_guard() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    IF ((OLD.status = 'approved' AND NEW.status = 'submitting')
        OR (OLD.status = 'submit_unknown' AND NEW.status IN ('approved', 'failed')))
        AND OLD.claimed_at > clock_timestamp() - interval '10 minutes' THEN
        RAISE EXCEPTION 'the submit of the last claim may still reach Freelancer'
            USING ERRCODE = 'check_violation', CONSTRAINT = 'draft_claim_too_fresh';
    END IF;
    -- Only the runner submits. No other application role could stamp its claim, and
    -- a claim without a time counts as dead at once.
    IF OLD.status = 'approved' AND NEW.status = 'submitting'
        AND public.caller_is('fa_approver') THEN
        RAISE EXCEPTION 'only the runner claims a draft'
            USING ERRCODE = 'insufficient_privilege', CONSTRAINT = 'draft_claim_runner_only';
    END IF;
    IF public.caller_is('fa_drafter') THEN
        IF OLD.status = 'approved' AND NEW.status = 'submitting' THEN
            NEW.claimed_at := clock_timestamp();
        ELSIF NEW.claimed_at IS DISTINCT FROM OLD.claimed_at THEN
            RAISE EXCEPTION 'only a claim sets the claim time'
                USING ERRCODE = 'check_violation', CONSTRAINT = 'draft_claim_time';
        END IF;
    END IF;
    RETURN NEW;
END;
$$;
REVOKE ALL ON FUNCTION public.drafts_claim_guard() FROM PUBLIC;
CREATE TRIGGER drafts_claim_guard BEFORE UPDATE ON public.drafts
    FOR EACH ROW EXECUTE FUNCTION public.drafts_claim_guard();
"""

DOWNGRADE_SQL = """
LOCK TABLE public.drafts, public.draft_revisions IN ACCESS EXCLUSIVE MODE;
DROP TRIGGER IF EXISTS drafts_claim_guard ON public.drafts;
DROP TRIGGER IF EXISTS drafts_laptop_limits ON public.drafts;
DROP TRIGGER IF EXISTS drafts_need_revision ON public.drafts;
DROP TRIGGER IF EXISTS draft_revisions_guard ON public.draft_revisions;
DROP FUNCTION IF EXISTS public.drafts_claim_guard(), public.drafts_laptop_limits(),
    public.drafts_need_revision(), public.draft_revisions_guard();
GRANT UPDATE (status) ON public.drafts TO fa_mcp;
"""


def upgrade() -> None:
    op.execute(PRECONDITIONS_SQL)
    op.execute(LOCKS_SQL)
    op.execute(REVISIONS_GUARD_SQL)
    op.execute(NEEDS_REVISION_SQL)
    op.execute(LAPTOP_LIMITS_SQL)
    op.execute(CLAIMS_SQL)


def downgrade() -> None:
    op.execute(DOWNGRADE_SQL)
    # The guard exactly as 0002 created it; an applied migration never changes.
    script: ScriptDirectory = op.get_context().opts["script"]
    op.execute(script.get_revision("0002").module.REVISIONS_SQL)
