"""Store the value analyst's price rationale for the owner's card.

Revision ID: 0003
Revises: 0002
Create Date: 2026-11-24

The card shows "Why this price" (spec 4.6), and the cards service must rebuild a
card from the database alone when reconcile resends it, so the rationale the
value analysis wrote (step 9) is kept on its analysis row. Nullable, because
analyses made before this revision, and any that MCP inserts, have none; the
card then says so.

fa_drafter already holds INSERT on the whole table, so it can write the new
column. fa_mcp keeps its column list unchanged: drafts from the laptop have no
value analysis.

Expand only: a nullable column with no default, so the table is not rewritten
and older code keeps working. Reversible: downgrade drops the column and loses
only the stored rationales.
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
"""

DOWNGRADE_SQL = """
ALTER TABLE public.project_analyses DROP COLUMN IF EXISTS price_rationale;
"""


def upgrade() -> None:
    op.execute(UPGRADE_SQL)


def downgrade() -> None:
    op.execute(DOWNGRADE_SQL)
