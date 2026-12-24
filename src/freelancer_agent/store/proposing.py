"""Storing a bid draft from the owner's computer, as the laptop's role (fa_mcp).

The draft waits for the owner like any other. The laptop is outside the trust boundary
(ADR 0004), so nothing here is a control: the grants and triggers of the database decide
what it may store, and card, approval and submit check the draft again.
"""

from __future__ import annotations

import json
from collections.abc import Generator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Final

from psycopg.rows import dict_row
from pydantic import SecretStr

from freelancer_agent.domain.content_hash import ApprovedContent
from freelancer_agent.domain.money import exact_minor, from_minor
from freelancer_agent.domain.pricing_policy import PriceBounds
from freelancer_agent.store.connection import Connection, connect
from freelancer_agent.store.reading import LaptopReader, Row
from freelancer_agent.store.repository import in_transaction

# The database refuses less than 2 hours, counted a moment later than here.
MIN_TTL: Final = timedelta(hours=2, minutes=1)


class ProjectChangedError(Exception):
    """The project is no longer the one the bid was checked against."""


@dataclass(frozen=True, slots=True)
class LaptopBid:
    """A bid that passed every check, with the limits its price was checked against."""

    project_id: int
    text: str
    amount_minor: int
    currency: str
    period_days: int
    bounds: PriceBounds
    usd_per_unit: Decimal
    injection_flag: bool
    ttl: timedelta
    # Which version of the project the checks saw.
    status: str
    fetched_at: datetime


@contextmanager
def laptop_writer(url: SecretStr) -> Generator[LaptopWriter]:
    with closing(connect(url)) as connection:
        LaptopReader(connection).check_login()
        yield LaptopWriter(connection)


class LaptopWriter:
    def __init__(self, connection: Connection) -> None:
        self._db = connection

    def project_to_price(self, project_id: int) -> Row | None:
        def read() -> Row | None:
            with self._db.cursor(row_factory=dict_row) as cursor:
                return cursor.execute(
                    "SELECT type, currency, exchange_rate, budget_min_minor, budget_max_minor,"
                    " status, title, description, fetched_at"
                    " FROM projects WHERE id = %s AND purged_at IS NULL",
                    (project_id,),
                ).fetchone()

        return in_transaction(self._db, "read_project", read)

    def store(self, bid: LaptopBid) -> tuple[str, datetime]:
        """The id of the new draft and when it expires. ``DraftConflictError`` if the
        project has a bid that waits or was sent, ``ProjectChangedError`` if it was
        refreshed, closed or purged since the bid was checked."""

        def work() -> tuple[str, datetime]:
            row = self._db.execute(
                "INSERT INTO drafts (kind, project_id, source, injection_flag, expires_at)"
                " SELECT 'bid', id, 'mcp', %s, clock_timestamp() + %s FROM projects"
                " WHERE id = %s AND status = %s AND fetched_at = %s AND purged_at IS NULL"
                " RETURNING id::text, expires_at",
                (
                    bid.injection_flag,
                    max(bid.ttl, MIN_TTL),
                    bid.project_id,
                    bid.status,
                    bid.fetched_at,
                ),
            ).fetchone()
            if row is None:
                raise ProjectChangedError
            draft_id, expires_at = row
            content_hash = ApprovedContent(
                kind="bid",
                target_id=bid.project_id,
                draft_id=draft_id,
                rev=1,
                amount=from_minor(bid.amount_minor),
                currency=bid.currency,
                period_days=bid.period_days,
                text=bid.text,
            ).content_hash()
            self._db.execute(
                "INSERT INTO draft_revisions (draft_id, rev, amount_minor, currency,"
                " period_days, text, content_hash, author, floor_minor, ceiling_minor,"
                " exchange_rate) VALUES (%s, 1, %s, %s, %s, %s, %s, 'mcp', %s, %s, %s)",
                (
                    draft_id,
                    bid.amount_minor,
                    bid.currency,
                    bid.period_days,
                    bid.text,
                    content_hash,
                    exact_minor(bid.bounds.floor),
                    exact_minor(bid.bounds.ceiling),
                    bid.usd_per_unit,
                ),
            )
            details: dict[str, object] = {
                "rev": 1,
                "amount_minor": bid.amount_minor,
                "currency": bid.currency,
                "period_days": bid.period_days,
                "adjustments": [],
                "content_hash": content_hash,
            }
            # The database replaces the actor by the one its login stands for.
            self._db.execute(
                "INSERT INTO audit_log (actor, event, draft_id, project_id, details)"
                " VALUES ('mcp', 'draft_created', %s, %s, %s)",
                (draft_id, bid.project_id, json.dumps(details)),
            )
            return draft_id, expires_at

        return in_transaction(self._db, "store_draft", work)
