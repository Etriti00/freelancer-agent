"""Bid drafts in any unfinished status, with the ages reconcile judges them by."""

from __future__ import annotations

from datetime import timedelta
from typing import Any, Literal

import psycopg

from tests.fixtures.postgres import insert_draft, insert_project, reset_role

HASH = "a" * 64
# From a waiting, approved draft to each status, by allowed moves only.
_PATHS = {
    "approved": ("approved",),
    "submitting": ("approved", "submitting"),
    "submit_unknown": ("approved", "submitting", "submit_unknown"),
}


def insert_open_draft(
    db: psycopg.Connection[Any],
    project_id: int,
    status: Literal["awaiting_approval", "approved", "submitting", "submit_unknown"],
    *,
    approved_ago: timedelta = timedelta(0),
    claimed_ago: timedelta | None = None,
) -> str:
    """A draft of a new project with one revision; leaves the connection as the owner."""
    reset_role(db)
    draft_id = insert_draft(db, insert_project(db, project_id))
    db.execute("UPDATE projects SET disposition = 'drafted' WHERE id = %s", (project_id,))
    db.execute(
        "INSERT INTO draft_revisions (draft_id, rev, amount_minor, currency, period_days,"
        " text, content_hash, author, floor_minor, ceiling_minor, exchange_rate)"
        " VALUES (%s, 1, 12000, 'USD', 3, 'A proposal.', %s, 'llm', 3000, 37500, 1)",
        (draft_id, HASH),
    )
    if status == "awaiting_approval":
        return draft_id
    db.execute(
        "INSERT INTO approvals (draft_id, rev, content_hash, telegram_user_id,"
        " telegram_update_id, github_run_id, approved_at)"
        " VALUES (%s, 1, %s, 1, 1, 1, clock_timestamp() - %s)",
        (draft_id, HASH, approved_ago),
    )
    for step in _PATHS[status]:
        db.execute("UPDATE drafts SET status = %s WHERE id = %s", (step, draft_id))
    if claimed_ago is not None:
        db.execute(
            "UPDATE drafts SET claimed_at = clock_timestamp() - %s WHERE id = %s",
            (claimed_ago, draft_id),
        )
    return draft_id
