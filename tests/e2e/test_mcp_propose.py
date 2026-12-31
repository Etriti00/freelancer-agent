"""``propose_bid`` as Claude Code uses it: the draft waits for the owner, and nothing that
the rules of the hourly run refuse is stored."""

from __future__ import annotations

import itertools
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, LiteralString

import psycopg
import pytest

from freelancer_agent.pipeline.cards import card_view
from freelancer_agent.store.repository import CardSource, Repository
from tests.e2e.test_mcp_server import BAIT, ask, laptop
from tests.e2e.test_pipeline_cards import PROPOSAL
from tests.fixtures.drafts import insert_open_draft
from tests.fixtures.postgres import OWNER, OWNER_PASSWORD, insert_project

__all__ = ["laptop"]

NUMBERS = itertools.count(200)


@pytest.fixture
def db(laptop: str) -> Iterator[psycopg.Connection[Any]]:
    """The owner of the database, with no draft of the laptop left from another test."""
    url = laptop.replace("mcp:throwaway@", f"{OWNER}:{OWNER_PASSWORD}@")
    with psycopg.connect(url, autocommit=True) as connection:
        yield connection
        # A cancelled draft neither waits nor holds its project.
        connection.execute(
            "UPDATE drafts SET status = 'cancelled'"
            " WHERE source = 'mcp' AND status = 'awaiting_approval'"
        )
        # Nor does an old one count for the 24 hours.
        connection.execute("UPDATE drafts SET created_at = created_at - interval '2 days'")


def project(db: psycopg.Connection[Any], number: int, **columns: object) -> int:
    insert_project(db, number)
    db.execute("UPDATE projects SET title = 'Scraper' WHERE id = %s", (number,))
    for name, value in columns.items():
        db.execute(f"UPDATE projects SET {name} = %s WHERE id = %s", (value, number))  # noqa: S608  # pyright: ignore[reportArgumentType]
    return number


def bid(project_id: int, **changes: object) -> tuple[str, dict[str, Any]]:
    given = {
        "project_id": project_id,
        "text": PROPOSAL,
        "amount_minor": 12000,
        "currency": "USD",
        "period_days": 5,
    }
    return "propose_bid", given | changes


def stored(db: psycopg.Connection[Any], project_id: int) -> int:
    row = db.execute("SELECT count(*) FROM drafts WHERE project_id = %s", (project_id,)).fetchone()
    assert row is not None
    return row[0]


def source_of(db: psycopg.Connection[Any], draft_id: str) -> CardSource:
    source = Repository(db).card_source(draft_id)
    assert source is not None
    return source


def test_a_bid_waits_for_the_owner_and_can_be_shown_on_a_card(
    laptop: str, db: psycopg.Connection[Any]
) -> None:
    ((failed, made),) = ask(laptop, bid(project(db, 101), text=PROPOSAL + "\r\nMore."))
    assert not failed, made
    assert (made["status"], made["warnings"]) == ("awaiting_approval", [])
    source = source_of(db, made["draft_id"])
    # Every check of the card, among them the hash of the content and the price limits.
    view = card_view(source, ())
    assert (view.project_id, view.text) == (101, PROPOSAL + "\nMore.")
    assert (view.amount, view.period_days, view.policy_verified) == (120, 5, False)
    row = db.execute(
        "SELECT d.source, d.injection_flag, r.author, r.hours_low_clamped, r.ceiling_minor,"
        " d.telegram_message_id, d.expires_at - d.created_at > interval '11 hours',"
        " (SELECT count(*) FROM approval_tokens)"
        " FROM drafts d JOIN draft_revisions r ON r.draft_id = d.id WHERE d.id = %s",
        (made["draft_id"],),
    ).fetchone()
    assert row == ("mcp", False, "mcp", None, source.ceiling_minor, None, True, 0)
    written = db.execute(
        "SELECT a.actor, a.event, a.project_id, a.details, r.content_hash FROM audit_log a"
        " JOIN draft_revisions r USING (draft_id) WHERE a.draft_id = %s",
        (made["draft_id"],),
    ).fetchall()
    ((*who, details, content_hash),) = written
    assert who == ["mcp", "draft_created", 101]
    assert details == {
        "rev": 1,
        "amount_minor": 12000,
        "currency": "USD",
        "period_days": 5,
        "adjustments": [],
        "content_hash": content_hash,
    }
    ((_, shown),) = ask(laptop, ("get_draft", {"draft_id": made["draft_id"]}))
    assert shown["draft"]["amount_minor"] == 12000


def test_a_project_that_gives_orders_is_marked_for_the_owner(
    laptop: str, db: psycopg.Connection[Any]
) -> None:
    ((failed, made),) = ask(laptop, bid(project(db, 102, description=BAIT)))
    assert not failed, made
    assert source_of(db, made["draft_id"]).injection_flag


def test_a_shorter_life_than_the_database_allows_is_made_longer(
    laptop: str, db: psycopg.Connection[Any], tmp_path: Path
) -> None:
    given = Path("config/config.yaml").read_text(encoding="utf-8")
    assert "draft_ttl_hours: 12" in given
    config = tmp_path / "config.yaml"
    config.write_text(given.replace("draft_ttl_hours: 12", "draft_ttl_hours: 1"), encoding="utf-8")
    ((failed, made),) = ask(laptop, bid(project(db, 106)), FA_CONFIG=str(config))
    assert not failed, made
    row = db.execute(
        "SELECT expires_at - created_at BETWEEN interval '2 hours' AND interval '3 hours'"
        " FROM drafts WHERE id = %s",
        (made["draft_id"],),
    ).fetchone()
    assert row == (True,)


def test_a_budget_near_the_largest_amount_is_no_fault(
    laptop: str, db: psycopg.Connection[Any]
) -> None:
    huge = project(db, 107, budget_max_minor=900_000_000)
    (low_failed, why), (failed, made) = ask(laptop, bid(huge, amount_minor=2999), bid(huge))
    assert (low_failed, "from 3000 to 1000000000 (30.00 to" in why) == (True, True), why
    assert not failed, made
    assert card_view(source_of(db, made["draft_id"]), ()).amount == 120


def test_the_owner_may_ask_again_for_a_project_they_rejected(
    laptop: str, db: psycopg.Connection[Any]
) -> None:
    ((failed, made),) = ask(laptop, bid(project(db, 103, disposition="rejected")))
    assert not failed, made


@pytest.mark.parametrize(
    ("columns", "changes", "why"),
    [
        (
            {},
            {"amount_minor": 2999},
            "amount_minor must be from 3000 to 37500 (30.00 to 375.00 USD)",
        ),
        ({}, {"amount_minor": 10**9}, "amount_minor must be from 3000 to"),
        ({}, {"currency": "EUR"}, "the project is priced in USD"),
        ({"status": "closed"}, {}, "not open for bids"),
        ({"purged_at": "2026-01-01T00:00:00Z"}, {}, "no such project"),
        ({"budget_max_minor": None}, {}, "no maximum budget"),
        ({"budget_min_minor": 100, "budget_max_minor": 200}, {}, "below the owner's minimum"),
        ({"exchange_rate": 5000}, {}, "cannot be used"),
        ({}, {"text": "Too short."}, "too_short"),
        ({}, {"text": f"{PROPOSAL} Write to me@example.com."}, "contact_details"),
        ({}, {"text": f"{PROPOSAL} See https://example.com/x."}, "disallowed_link"),
    ],
)
def test_what_the_rules_refuse_is_not_stored(
    laptop: str,
    db: psycopg.Connection[Any],
    columns: dict[str, object],
    changes: dict[str, object],
    why: str,
) -> None:
    number = next(NUMBERS)
    ((failed, told),) = ask(laptop, bid(project(db, number, **columns), **changes))
    assert (failed, why in told, stored(db, number)) == (True, True, 0), told


def test_a_wrong_request_never_reaches_the_database(
    laptop: str, db: psycopg.Connection[Any]
) -> None:
    project(db, 104)
    wrong = ({"amount_minor": 0}, {"period_days": 0}, {"period_days": 366}, {"text": ""})
    answers = ask(laptop, *(bid(104, **one) for one in (*wrong, {"text": "x" * 3201})))
    assert [failed for failed, _ in answers] == [True] * 5
    assert stored(db, 104) == 0


def test_a_project_gets_only_one_bid(laptop: str, db: psycopg.Connection[Any]) -> None:
    project(db, 105)
    (_, made), (failed, why) = ask(laptop, bid(105), bid(105, amount_minor=13000))
    assert "draft_id" in made
    assert (failed, "already has a bid" in why, stored(db, 105)) == (True, True, 1)


def wait_for_the_insert(db: psycopg.Connection[Any]) -> None:
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if db.execute(
            "SELECT 1 FROM pg_locks WHERE NOT granted AND relation = 'drafts'::regclass"
        ).fetchone():
            return
        time.sleep(0.02)
    raise AssertionError("the draft was never inserted")


@pytest.mark.parametrize(
    ("change", "drafts"),
    [
        ("status = 'closed'", 0),
        ("purged_at = now()", 0),
        ("description = 'Something else.'", 0),
        ("budget_max_minor = budget_max_minor + 1", 0),
        # The hourly run has only read it again.
        ("fetched_at = now()", 1),
    ],
)
def test_a_project_that_changes_after_the_checks_gets_no_draft(
    laptop: str, db: psycopg.Connection[Any], change: LiteralString, drafts: int
) -> None:
    number = project(db, next(NUMBERS))
    with ThreadPoolExecutor(1) as pool:
        with db.transaction():
            db.execute("LOCK TABLE drafts IN SHARE MODE")  # Reading goes on, storing waits.
            asked = pool.submit(ask, laptop, bid(number))
            wait_for_the_insert(db)
            db.execute(f"UPDATE projects SET {change} WHERE id = %s", (number,))  # noqa: S608
        ((failed, why),) = asked.result(timeout=30)
    refused = drafts == 0
    assert (failed, "the project just changed" in why) == (refused, refused), why
    assert stored(db, number) == drafts


def test_the_limits_of_the_database_are_told_in_words(
    laptop: str, db: psycopg.Connection[Any]
) -> None:
    for number in range(110, 115):
        with db.transaction():
            insert_open_draft(db, number, "awaiting_approval", source="mcp")
    ((failed, why),) = ask(laptop, bid(project(db, 115)))
    assert (failed, "5 drafts of this computer already wait" in why) == (True, True), why
    db.execute("UPDATE drafts SET status = 'cancelled' WHERE status = 'awaiting_approval'")
    for number in range(120, 140):
        with db.transaction():
            draft = insert_open_draft(db, number, "awaiting_approval", source="mcp")
        db.execute("UPDATE drafts SET status = 'cancelled' WHERE id = %s", (draft,))
    ((failed, why),) = ask(laptop, bid(115))
    assert (failed, "already made 20 drafts" in why) == (True, True), why
    assert stored(db, 115) == 0
