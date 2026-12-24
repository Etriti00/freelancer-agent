"""Let the laptop count what its model calls cost.

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-24

The tools on the owner's computer will call models too, and their cost must count in
the same daily budget as that of the runner. So fa_mcp may read ``llm_calls`` and add
rows. It may not change or remove one, and as with the other tables it cannot choose
the id or the time: a row gets the time its transaction began, so one kept open over
midnight counts for the day before, and none can count for a later day.

The rows hold no prompts and no answers, only names, numbers and codes. The laptop is
outside the trust boundary (ADR 0004): with a forged row it can use up the budget of a
day, so that the runner drafts nothing until midnight UTC, and nothing tells its rows
from those of the runner. It could always leave a call of its own out.

Only privileges change; no row of the application is read or written, a running job is
not held up, and older code is not affected. Reversible: downgrade takes the grants away
and keeps the rows.
"""

from __future__ import annotations

from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None

UPGRADE_SQL = """
GRANT SELECT ON public.llm_calls TO fa_mcp;
GRANT INSERT (trace_id, draft_id, project_id, role, provider, model, prompt_version,
    input_tokens, output_tokens, latency_ms, cost_usd_micros, outcome, error)
    ON public.llm_calls TO fa_mcp;
"""

# On the table, this also takes the privileges on its columns.
DOWNGRADE_SQL = "REVOKE ALL ON public.llm_calls FROM fa_mcp"


def upgrade() -> None:
    op.execute(UPGRADE_SQL)


def downgrade() -> None:
    op.execute(DOWNGRADE_SQL)
