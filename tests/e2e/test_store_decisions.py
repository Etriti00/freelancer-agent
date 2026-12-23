"""Taps of the owner against the real schema, acting as the decide job (fa_approver)."""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from typing import Any, LiteralString

import psycopg
import pytest

from freelancer_agent.domain import transitions
from freelancer_agent.domain.transitions import DraftStatus, InvalidTransitionError
from freelancer_agent.store.decisions import DecisionRepository, Tap, TapResult
from freelancer_agent.store.repository import DraftNotAwaitingError, StoreError
from freelancer_agent.telegram.render import Action
from freelancer_agent.telegram.tokens import mint_token_set
from tests.fixtures.drafts import HASH, insert_open_draft
from tests.fixtures.hourly_world import World, server, world
from tests.fixtures.postgres import as_role, reset_role

__all__ = ["server", "world"]

type Conn = psycopg.Connection[Any]
OWNER = 42
# In a private chat both are the same number; here not, so that no test takes one for the other.
CHAT = 4242


@pytest.fixture
def repo(db: Conn) -> DecisionRepository:
    return DecisionRepository(db)


def card(db: Conn, project_id: int = 1) -> tuple[str, dict[Action, str]]:
    """A waiting draft and the token hashes of its card, written by the runner."""
    draft_id = insert_open_draft(db, project_id, "awaiting_approval")
    hashes = mint_token_set().hashes
    as_role(db, "fa_drafter")
    DecisionRepository(db).replace_card_tokens(
        draft_id, 1, HASH, [(action.value, digest) for action, digest in hashes.items()]
    )
    reset_role(db)
    as_role(db, "fa_approver")
    return draft_id, hashes


def tap(token_hash: str, update_id: int = 501) -> Tap:
    return Tap(update_id, token_hash, user_id=OWNER, chat_id=CHAT, github_run_id=77)


def rows(db: Conn, query: LiteralString) -> list[tuple[Any, ...]]:
    return db.execute(query).fetchall()


def unused(db: Conn) -> int:
    return rows(db, "SELECT count(*) FROM approval_tokens WHERE used_at IS NULL")[0][0]


def as_owner(db: Conn, statement: LiteralString) -> None:
    reset_role(db)
    db.execute(statement)
    as_role(db, "fa_approver")


def test_an_approval_is_bound_to_the_card_and_ends_all_its_buttons(
    db: Conn, repo: DecisionRepository
) -> None:
    draft_id, hashes = card(db)
    done = repo.apply_tap(tap(hashes[Action.APPROVE]))
    assert (done.result, done.draft_id, done.rev) == (TapResult.APPROVED, draft_id, 1)
    assert rows(db, "SELECT status FROM drafts") == [("approved",)]
    assert rows(
        db,
        "SELECT draft_id::text, rev, content_hash, telegram_user_id, telegram_update_id,"
        " github_run_id FROM approvals",
    ) == [(draft_id, 1, HASH, OWNER, 501, 77)]
    assert unused(db) == 0
    ((actor, event, details),) = rows(
        db, "SELECT actor, event, details FROM audit_log WHERE event LIKE 'tap%'"
    )
    assert (actor, event) == ("owner", "tap_approved")
    assert details == {"update_id": 501, "github_run_id": 77, "rev": 1, "content_hash": HASH}


def test_a_rejection_is_final(db: Conn, repo: DecisionRepository) -> None:
    _, hashes = card(db)
    assert repo.apply_tap(tap(hashes[Action.REJECT])).result == TapResult.REJECTED
    assert repo.apply_tap(tap(hashes[Action.APPROVE], 2)).result == TapResult.OUTDATED
    assert rows(db, "SELECT status FROM drafts") == [("rejected",)]
    assert (rows(db, "SELECT * FROM approvals"), unused(db)) == ([], 0)


@pytest.mark.parametrize("action", [Action.EDIT_PRICE, Action.EDIT_TEXT])
def test_an_edit_opens_one_prompt_and_decides_nothing(
    db: Conn, repo: DecisionRepository, action: Action
) -> None:
    draft_id, hashes = card(db)
    done = repo.apply_tap(tap(hashes[action]))
    assert (done.result, done.draft_id, done.rev) == (action.value, draft_id, 1)
    ((prompt, *rest),) = rows(
        db,
        "SELECT p.id::text, p.chat_id, p.rev, p.action, p.prompt_message_id, p.consumed_at,"
        " p.expires_at <= d.expires_at AND p.expires_at <= now() + interval '61 minutes'"
        " AND p.expires_at > now() + interval '59 minutes'"
        " FROM pending_prompts p JOIN drafts d ON d.id = p.draft_id",
    )
    assert (prompt, rest) == (done.prompt_id, [CHAT, 1, action.value, None, None, True])
    assert rows(db, "SELECT status, current_rev FROM drafts") == [("awaiting_approval", 1)]
    # The other buttons go on working, but this one opens no second prompt.
    assert (unused(db), repo.apply_tap(tap(hashes[action], 2)).result) == (3, TapResult.OUTDATED)


def test_a_prompt_never_outlives_its_draft(db: Conn, repo: DecisionRepository) -> None:
    _, hashes = card(db)
    as_owner(db, "UPDATE drafts SET expires_at = now() + interval '5 minutes'")
    repo.apply_tap(tap(hashes[Action.EDIT_TEXT]))
    ends = "SELECT p.expires_at = d.expires_at FROM pending_prompts p, drafts d"
    assert rows(db, ends) == [(True,)]


def test_a_repeated_update_does_nothing(db: Conn, repo: DecisionRepository) -> None:
    _, hashes = card(db)
    assert repo.apply_tap(tap(hashes[Action.EDIT_TEXT])).result == TapResult.EDIT_TEXT
    # Even if it carried another token that would still work.
    assert repo.apply_tap(tap(hashes[Action.APPROVE])).result == TapResult.DUPLICATE
    assert (unused(db), rows(db, "SELECT count(*) FROM pending_prompts")) == (3, [(1,)])
    assert rows(db, "SELECT update_id, kind FROM telegram_updates") == [(501, "callback")]


def test_a_forged_token_is_noted_and_changes_nothing(db: Conn, repo: DecisionRepository) -> None:
    card(db)
    assert repo.apply_tap(tap("0" * 64)).result == TapResult.UNKNOWN_TOKEN
    assert (unused(db), rows(db, "SELECT status FROM drafts")) == (4, [("awaiting_approval",)])
    noted = "SELECT count(*) FROM audit_log WHERE event = 'tap_unknown_token'"
    assert rows(db, noted) == [(1,)]


def test_a_forged_event_cannot_use_up_the_number_of_a_real_one(
    db: Conn, repo: DecisionRepository
) -> None:
    """The numbers count up, so whoever forges one knows those of the next taps."""
    _, hashes = card(db)
    pause = command(db, "pause", "1" * 64)
    for update_id in (5, 6):
        assert repo.apply_tap(tap("0" * 64, update_id)).result == TapResult.UNKNOWN_TOKEN
    assert rows(db, "SELECT * FROM telegram_updates") == []
    assert repo.apply_tap(tap(hashes[Action.APPROVE], 5)).result == TapResult.APPROVED
    assert repo.apply_tap(tap(pause, 6)).result == TapResult.PAUSED


def test_an_old_button_cannot_use_up_the_number_of_a_real_tap(
    db: Conn, repo: DecisionRepository
) -> None:
    """The data of spent buttons stays readable in the chat and in the runs."""
    _, hashes = card(db)
    pause, resume = command(db, "pause", "1" * 64), command(db, "resume", "2" * 64)
    assert repo.apply_tap(tap(hashes[Action.EDIT_TEXT], 10)).result == TapResult.EDIT_TEXT
    assert repo.apply_tap(tap(hashes[Action.EDIT_TEXT], 11)).result == TapResult.OUTDATED
    assert repo.apply_tap(tap(pause, 11)).result == TapResult.PAUSED
    assert repo.apply_tap(tap(pause, 12)).result == TapResult.OUTDATED
    assert repo.apply_tap(tap(resume, 12)).result == TapResult.RESUMED
    # A second delivery of what did count is still told apart from an old button.
    for spent, update_id in ((hashes[Action.EDIT_TEXT], 10), (pause, 11), (resume, 12)):
        assert repo.apply_tap(tap(spent, update_id)).result == TapResult.DUPLICATE
    outdated = "SELECT count(*) FROM audit_log WHERE event = 'tap_outdated'"
    assert rows(db, outdated) == [(2,)]


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE approval_tokens SET expires_at = now() - interval '1 second'",
        "UPDATE approval_tokens SET used_at = now()",
        # With the token itself still good.
        "UPDATE drafts SET expires_at = now() - interval '1 second'",
        "UPDATE drafts SET status = 'cancelled'",
        "INSERT INTO draft_revisions (draft_id, rev, amount_minor, currency, period_days, text,"
        " content_hash, author, floor_minor, ceiling_minor, exchange_rate)"
        " SELECT draft_id, 2, 13000, currency, 3, text, repeat('b', 64), 'owner', floor_minor,"
        " ceiling_minor, exchange_rate FROM draft_revisions;"
        " UPDATE drafts SET current_rev = 2",
    ],
)
@pytest.mark.parametrize("action", list(Action))
def test_an_outdated_card_decides_nothing(
    db: Conn, repo: DecisionRepository, change: LiteralString, action: Action
) -> None:
    draft_id, hashes = card(db)
    as_owner(db, change)
    before = rows(db, "SELECT status, current_rev FROM drafts")
    done = repo.apply_tap(tap(hashes[action]))
    assert (done.result, done.draft_id) == (TapResult.OUTDATED, draft_id)
    assert rows(db, "SELECT status, current_rev FROM drafts") == before
    assert rows(db, "SELECT 1 FROM approvals UNION ALL SELECT 1 FROM pending_prompts") == []
    noted = (
        "SELECT event, draft_id::text, details->>'action' FROM audit_log WHERE event LIKE 'tap%'"
    )
    assert rows(db, noted) == [("tap_outdated", draft_id, action.value)]


def command(db: Conn, action: str, digest: str) -> str:
    reset_role(db)
    db.execute(
        "INSERT INTO approval_tokens (token_hash, action, expires_at)"
        " VALUES (%s, %s, now() + interval '10 minutes')",
        (digest, action),
    )
    as_role(db, "fa_approver")
    return digest


def test_pause_and_resume_work_once_each(db: Conn, repo: DecisionRepository) -> None:
    pause, resume = command(db, "pause", "1" * 64), command(db, "resume", "2" * 64)
    state = "SELECT paused, pause_reason FROM runtime_state"
    assert repo.apply_tap(tap(pause, 1)).result == TapResult.PAUSED
    assert rows(db, state) == [(True, "owner")]
    assert repo.apply_tap(tap(resume, 2)).result == TapResult.RESUMED
    assert rows(db, state) == [(False, None)]
    assert repo.apply_tap(tap(pause, 3)).result == TapResult.OUTDATED
    assert rows(db, state) == [(False, None)]
    noted = (
        "SELECT actor, event, details->>'action' FROM audit_log WHERE event LIKE 'tap%' ORDER BY id"
    )
    assert rows(db, noted) == [
        ("owner", "tap_paused", None),
        ("owner", "tap_resumed", None),
        ("owner", "tap_outdated", "pause"),
    ]


def test_a_failure_takes_everything_back(db: Conn, repo: DecisionRepository) -> None:
    """Then a second delivery of the same update can still decide."""
    _, hashes = card(db)
    as_owner(
        db,
        "CREATE FUNCTION refuse() RETURNS trigger LANGUAGE plpgsql AS"
        " $$ BEGIN RAISE EXCEPTION 'no'; END $$;"
        " CREATE TRIGGER refuse BEFORE INSERT ON audit_log FOR EACH ROW"
        " WHEN (NEW.event = 'tap_approved') EXECUTE FUNCTION refuse()",
    )
    with pytest.raises(StoreError):
        repo.apply_tap(tap(hashes[Action.APPROVE]))
    assert (unused(db), rows(db, "SELECT * FROM approvals")) == (4, [])
    as_owner(db, "DROP FUNCTION refuse CASCADE")
    assert repo.apply_tap(tap(hashes[Action.APPROVE])).result == TapResult.APPROVED


@pytest.mark.parametrize("bad", [0, -1, 2**63])
@pytest.mark.parametrize("name", ["update_id", "user_id", "chat_id", "github_run_id"])
def test_an_impossible_id_is_refused(name: str, bad: int) -> None:
    ids = {"update_id": 1, "user_id": 1, "chat_id": 1, "github_run_id": 1} | {name: bad}
    with pytest.raises(ValueError, match="positive"):
        Tap(token_hash="0" * 64, **ids)


@pytest.mark.parametrize("bad", ["", "0" * 63, "0" * 65, "A" * 64, "0" * 64 + "\n", "a:raw-token"])
def test_anything_but_a_hash_is_refused_and_not_repeated(bad: str) -> None:
    """A raw token passed by mistake would otherwise be noted as a forgery."""
    with pytest.raises(ValueError, match="SHA 256") as refused:
        tap(bad)
    assert not bad or bad not in str(refused.value)


@pytest.mark.parametrize(
    ("action", "target"),
    [(Action.APPROVE, DraftStatus.APPROVED), (Action.REJECT, DraftStatus.REJECTED)],
)
def test_a_decision_follows_the_status_rules_of_the_domain(
    db: Conn,
    repo: DecisionRepository,
    monkeypatch: pytest.MonkeyPatch,
    action: Action,
    target: DraftStatus,
) -> None:
    _, hashes = card(db)
    edge = (DraftStatus.AWAITING_APPROVAL, target)
    monkeypatch.setattr(
        transitions, "ALLOWED", {k: v for k, v in transitions.ALLOWED.items() if k != edge}
    )
    with pytest.raises(InvalidTransitionError):
        repo.apply_tap(tap(hashes[action]))
    assert (unused(db), rows(db, "SELECT status FROM drafts")) == (4, [("awaiting_approval",)])


def approver_login(world: World) -> str:
    # Roles belong to the server, which several tests share.
    if not rows(world.admin, "SELECT 1 FROM pg_roles WHERE rolname = 'approver'"):
        world.admin.execute("CREATE ROLE approver LOGIN PASSWORD 'throwaway' IN ROLE fa_approver")
    runner = world.runner_url.get_secret_value()
    approver = runner.replace("//runner:", "//approver:")
    assert approver != runner
    return approver


def test_one_update_delivered_twice_at_once_counts_once(world: World) -> None:
    """The one that comes second is a repetition, not an old card to tell the owner of."""
    approver = approver_login(world)
    with world.admin.transaction():
        draft_id = insert_open_draft(world.admin, 1, "awaiting_approval")
    hashes = mint_token_set().hashes
    with psycopg.connect(world.runner_url.get_secret_value(), autocommit=True) as db:
        pairs = [(action.value, digest) for action, digest in hashes.items()]
        DecisionRepository(db).replace_card_tokens(draft_id, 1, HASH, pairs)

    def press() -> TapResult:
        with psycopg.connect(approver, autocommit=True) as db:
            return DecisionRepository(db).apply_tap(tap(hashes[Action.APPROVE])).result

    waiting = (
        "SELECT count(*) FROM pg_stat_activity"
        " WHERE usename = 'approver' AND wait_event_type = 'Lock'"
    )
    with ThreadPoolExecutor(2) as pool:
        with world.admin.transaction():
            world.admin.execute("SELECT 1 FROM drafts FOR UPDATE")
            taps = [pool.submit(press), pool.submit(press)]
            deadline = time.monotonic() + 15
            while rows(world.admin, waiting) != [(2,)]:
                assert time.monotonic() < deadline, "both deliveries should wait for the draft"
                # The view is a snapshot, kept until the transaction ends or this.
                world.admin.execute("SELECT pg_stat_clear_snapshot()")
                time.sleep(0.02)
        results = {one.result() for one in taps}
    assert results == {TapResult.APPROVED, TapResult.DUPLICATE}
    noted = "SELECT event FROM audit_log WHERE event LIKE 'tap%'"
    assert rows(world.admin, noted) == [("tap_approved",)]


def test_taps_at_the_same_time_decide_once(world: World) -> None:
    """Each from a job of its own, while the runner renews the card."""
    approver = approver_login(world)
    runner = world.runner_url.get_secret_value()
    decided = {TapResult.APPROVED: "approved", TapResult.REJECTED: "rejected"}
    for n in range(1, 11):
        with world.admin.transaction():
            draft_id = insert_open_draft(world.admin, n, "awaiting_approval")
        hashes = mint_token_set().hashes
        pairs = [(action.value, digest) for action, digest in hashes.items()]
        with psycopg.connect(runner, autocommit=True) as db:
            DecisionRepository(db).replace_card_tokens(draft_id, 1, HASH, pairs)

        def press(action: Action, update_id: int, hashes: dict[Action, str] = hashes) -> TapResult:
            with psycopg.connect(approver, autocommit=True) as db:
                return DecisionRepository(db).apply_tap(tap(hashes[action], update_id)).result

        def renew(draft_id: str = draft_id) -> None:
            fresh = [(a.value, digest) for a, digest in mint_token_set().hashes.items()]
            with psycopg.connect(runner, autocommit=True) as db, suppress(DraftNotAwaitingError):
                DecisionRepository(db).replace_card_tokens(draft_id, 1, HASH, fresh)

        with ThreadPoolExecutor(4) as pool:
            taps = [
                pool.submit(press, Action.APPROVE, 10 * n),
                pool.submit(press, Action.APPROVE, 10 * n),
                pool.submit(press, Action.REJECT, 10 * n + 1),
            ]
            pool.submit(renew).result()
            results = [one.result() for one in taps]
        won = [result for result in results if result in decided]
        others = {TapResult.DUPLICATE, TapResult.OUTDATED}
        assert (len(won) <= 1, set(results) - set(won) <= others) == (True, True)
        expected = decided[won[0]] if won else "awaiting_approval"
        assert dict(world.drafts())[n] == expected
