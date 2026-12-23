"""The buttons that confirm /pause and /resume, and the numbers of /status."""

from __future__ import annotations

import pytest

from freelancer_agent.store.decisions import DecisionRepository, Status, TapResult
from freelancer_agent.telegram.tokens import mint_token
from tests.e2e.test_store_decisions import Conn, as_owner, card, rows, tap, unused
from tests.fixtures.drafts import insert_open_draft
from tests.fixtures.postgres import as_role, insert_project, reset_role


@pytest.fixture
def repo(db: Conn) -> DecisionRepository:
    as_role(db, "fa_approver")
    return DecisionRepository(db)


def test_an_offer_changes_nothing_until_its_button_is_tapped(
    db: Conn, repo: DecisionRepository
) -> None:
    _, digest = mint_token()
    repo.offer_switch("pause", digest, 77)
    assert not repo.status().paused
    ((action, minutes),) = rows(
        db,
        "SELECT action, round(extract(epoch FROM expires_at - clock_timestamp()) / 60)"
        " FROM approval_tokens",
    )
    assert (action, minutes) == ("pause", 10)
    noted = "SELECT actor, details FROM audit_log WHERE event = 'switch_offered'"
    assert rows(db, noted) == [("owner", {"action": "pause", "github_run_id": 77})]
    assert repo.apply_tap(tap(digest)).result == TapResult.PAUSED
    assert repo.status().paused


@pytest.mark.parametrize(
    ("action", "other", "done"),
    [("pause", "resume", TapResult.PAUSED), ("resume", "pause", TapResult.RESUMED)],
)
def test_a_confirmation_ends_only_older_ones_of_its_kind(
    db: Conn, repo: DecisionRepository, action: str, other: str, done: TapResult
) -> None:
    """Commands can be forged, and none may take the owner's button for the opposite."""
    card(db)
    old, new, opposite = (mint_token()[1] for _ in range(3))
    repo.offer_switch(action, old, 77)
    repo.offer_switch(action, new, 78)
    repo.offer_switch(other, opposite, 79)
    # The four of the card, and one for each action.
    assert unused(db) == 6
    assert repo.apply_tap(tap(old, 1)).result == TapResult.OUTDATED
    assert repo.apply_tap(tap(new, 2)).result == done
    assert unused(db) == 5


@pytest.mark.parametrize(
    ("action", "digest", "run"),
    [("approve", "a" * 64, 1), ("pause", "raw", 1), ("pause", "a" * 64, 0)],
)
def test_nothing_else_can_be_offered(
    db: Conn, repo: DecisionRepository, action: str, digest: str, run: int
) -> None:
    with pytest.raises(ValueError, match=r"only|SHA|positive"):
        repo.offer_switch(action, digest, run)
    assert rows(db, "SELECT 1 FROM approval_tokens") == []


def test_the_status_counts_what_still_matters(db: Conn, repo: DecisionRepository) -> None:
    assert repo.status() == Status(False, 0, 0, 0, None, None)
    reset_role(db)
    for n, status in enumerate(("awaiting_approval", "awaiting_approval", "approved"), start=1):
        insert_open_draft(db, n, status)
    insert_open_draft(db, 4, "submitting")
    insert_open_draft(db, 5, "submit_unknown")
    insert_project(db, 6)
    as_owner(
        db,
        "UPDATE drafts SET expires_at = now() - interval '1 minute' WHERE project_id = 1;"
        " INSERT INTO runs (kind, started_at, outcome) VALUES"
        " ('hourly', '2026-12-23 10:00+00', 'ok'), ('hourly', '2026-12-23 11:00+00', 'discover:x'),"
        " ('event', '2026-12-23 12:00+00', 'ok')",
    )
    found = repo.status()
    assert (found.waiting, found.approved, found.unconfirmed) == (1, 1, 2)
    assert found.last_run is not None
    assert (found.last_run.hour, found.last_outcome) == (11, "discover:x")
