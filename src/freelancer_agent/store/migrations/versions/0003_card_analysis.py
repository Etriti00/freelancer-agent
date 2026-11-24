"""Keep the analysis a runner card shows: its price rationale and which row it is.

Revision ID: 0003
Revises: 0002
Create Date: 2026-11-24

The card shows "Why this price" (spec 4.6), and the cards service must rebuild a
card from the database alone when reconcile resends it, so the rationale the
value analysis wrote (step 9) is kept on its analysis row. Nullable, because
analyses made before this revision, and any that MCP inserts, have none; the
card then says so.

``drafts.analysis_id`` names the analysis the runner wrote in the same
transaction as the draft. The card reads exactly that row, never "the newest
analysis of the project": fa_mcp may insert analyses for any project, and the
laptop is outside the trust boundary (spec 8), so a newest row rule would let
it replace the fit, worth and red flags on a runner card. fa_drafter holds
INSERT on the whole drafts table; fa_mcp's column list and fa_approver's update
list leave the new column out, so only the runner sets it, and no role can
repoint it afterwards. MCP drafts carry none and show no analysis. Retention
(spec 5) purges a drafted project's analyses while its draft rows may remain,
and fa_maintenance holds no UPDATE on drafts, so the key is ``ON DELETE SET
NULL (analysis_id)`` (the referential action runs as the table owner, and the
column list keeps ``project_id``): a purged analysis leaves the draft with
none, never a failed purge.

The key is ``(analysis_id, project_id)`` against a new ``UNIQUE (id,
project_id)`` on project_analyses, so a draft can only name an analysis of its
own project; no role can update ``drafts.project_id``, so the pair cannot drift.
The key is MATCH SIMPLE, so it is not checked while ``project_id`` is null,
which only a reply draft allows; a CHECK keeps the link on bid drafts alone
(MATCH FULL would instead refuse MCP bid drafts, which have no analysis).

The column stays nullable, with no CHECK requiring an analysis on runner bid
drafts: reply drafts and MCP drafts have none, and a runner draft without one
can only come from a runner bug, which the card shows as a missing analysis rather than
borrowing another row.

fa_drafter already holds INSERT on the whole project_analyses table, so it can
write the rationale. fa_mcp keeps its column list unchanged.

Expand only: nullable columns with no default, so neither table is rewritten
and older code keeps working. The foreign key is checked against existing rows,
which are all null. The migration locks project_analyses, then drafts, for
milliseconds; run it while no runner job is live, since a reader taking them in
the other order can deadlock with it (PostgreSQL aborts one side; rerun).
Reversible: downgrade drops both columns and the unique constraint and loses
only the stored rationales and analysis links.
"""

from __future__ import annotations

from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

UPGRADE_SQL = """
ALTER TABLE public.project_analyses ADD COLUMN price_rationale text
    CONSTRAINT project_analyses_price_rationale_length
    CHECK (char_length(price_rationale) BETWEEN 1 AND 1000);

ALTER TABLE public.project_analyses
    ADD CONSTRAINT project_analyses_id_project_id_key UNIQUE (id, project_id);
ALTER TABLE public.drafts ADD COLUMN analysis_id uuid;
ALTER TABLE public.drafts ADD CONSTRAINT drafts_analysis_id_fkey
    FOREIGN KEY (analysis_id, project_id)
    REFERENCES public.project_analyses (id, project_id)
    ON DELETE SET NULL (analysis_id);
ALTER TABLE public.drafts ADD CONSTRAINT drafts_analysis_id_bid_only
    CHECK (analysis_id IS NULL OR kind = 'bid');
CREATE INDEX drafts_analysis_id_idx ON public.drafts (analysis_id);
"""

DOWNGRADE_SQL = """
DROP INDEX IF EXISTS public.drafts_analysis_id_idx;
ALTER TABLE public.drafts DROP COLUMN IF EXISTS analysis_id;
ALTER TABLE public.project_analyses
    DROP CONSTRAINT IF EXISTS project_analyses_id_project_id_key;
ALTER TABLE public.project_analyses DROP COLUMN IF EXISTS price_rationale;
"""


def upgrade() -> None:
    op.execute(UPGRADE_SQL)


def downgrade() -> None:
    op.execute(DOWNGRADE_SQL)
