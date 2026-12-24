"""Submitting one approved bid: real database, real clients against local stub servers."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pydantic import SecretStr

from freelancer_agent.domain.schedule import local_day_start
from freelancer_agent.domain.transitions import Reason
from freelancer_agent.freelancer.bids import BidSender
from freelancer_agent.freelancer.client import FreelancerClient
from freelancer_agent.freelancer.schemas import Project
from freelancer_agent.pipeline.cards import CardsService
from freelancer_agent.pipeline.submit import Lost, Submitted, Submitter, submit_news
from freelancer_agent.store import submits
from freelancer_agent.store.submits import ClaimRefusal, SubmitRepository
from freelancer_agent.telegram.alerts import SubmitNews
from freelancer_agent.telegram.client import TelegramClient
from freelancer_agent.telegram.render import StatusNote
from tests.e2e.test_pipeline_reconcile import BIDS, SELF, bid, give_card, project_path, status
from tests.fixtures.config_factory import make_config
from tests.fixtures.drafts import insert_open_draft
from tests.fixtures.freelancer_stub import Reply, StubFreelancer, project_json, self_json
from tests.fixtures.llm_service import Conn
from tests.fixtures.postgres import as_role, reset_role
from tests.fixtures.telegram_stub import BOT_TOKEN, OWNER_CHAT_ID, StubTelegram, api_error

R = Reason
POST = f"POST {BIDS}"
OWNER = 76352507
USD: dict[str, Any] = {
    "currency": {"id": 1, "code": "USD", "exchange_rate": 1.0},
    "budget": {"minimum": 30.0, "maximum": 250.0},
}
PLACED = Reply(
    body={"status": "success", "result": {"id": 991, "project_id": 1, "bidder_id": OWNER}}
)


class Reader(FreelancerClient):
    """``meanwhile`` happens during the preflight, after the claim."""

    meanwhile: Callable[[], object] | None = None

    def get_project(self, project_id: int) -> Project:
        if self.meanwhile is not None:
            self.meanwhile()
        return super().get_project(project_id)


@pytest.fixture
def reader(freelancer_stub: StubFreelancer) -> Iterator[Reader]:
    freelancer_stub.success(SELF, self_json())
    freelancer_stub.success(BIDS, {"bids": []})
    freelancer_stub.success(project_path(1), project_json(id=1, **USD))
    freelancer_stub.reply(POST, PLACED)
    with Reader(freelancer_stub.base_url, SecretStr("t"), sleep=lambda _: None) as client:
        yield client


@pytest.fixture
def submitter(
    db: Conn, reader: Reader, freelancer_stub: StubFreelancer, telegram_stub: StubTelegram
) -> Submitter:
    repo = SubmitRepository(db)
    telegram = TelegramClient(BOT_TOKEN, OWNER_CHAT_ID, base_url=telegram_stub.base_url)
    return Submitter(
        repo,
        reader,
        BidSender(freelancer_stub.base_url, SecretStr("t")),
        CardsService(repo, telegram, (), sleep=lambda _: None),
        make_config(),
        clock=lambda: datetime.now(UTC),
    )


@pytest.fixture
def draft(db: Conn) -> str:
    draft_id = insert_open_draft(db, 1, "approved", approved_ago=timedelta(minutes=30), honest=True)
    give_card(db, draft_id)
    as_role(db, "fa_drafter")
    return draft_id


def posts(stub: StubFreelancer) -> int:
    return sum(request.method == "POST" for request in stub.requests)


def note(telegram: StubTelegram) -> str:
    """What the card says at the end; it has no buttons and nothing else was sent."""
    (call,) = telegram.calls
    assert call.method == "editMessageText"
    assert not call.body.get("reply_markup", {}).get("inline_keyboard")
    return next(n for n in StatusNote if n.value in call.body["text"]).value


def test_an_approved_bid_is_sent_once(
    db: Conn,
    submitter: Submitter,
    draft: str,
    freelancer_stub: StubFreelancer,
    telegram_stub: StubTelegram,
) -> None:
    assert submitter.submit(draft) == Submitted(R.BID_PLACED, 1)
    assert note(telegram_stub) == "Submitted"
    row = db.execute("SELECT status, submitted_remote_id, submit_attempts FROM drafts").fetchone()
    assert row == ("submitted", 991, 1)
    # The same job again.
    assert submitter.submit(draft) == Submitted(ClaimRefusal.NOT_APPROVED)
    assert posts(freelancer_stub) == 1


@pytest.mark.parametrize(
    ("reply", "outcome", "ends", "says"),
    [
        (
            Reply(400, {"error_code": "Codes.OUT_OF_BIDS"}),
            Submitted(R.API_REJECTED, 1, "400:Codes.OUT_OF_BIDS"),
            "failed",
            StatusNote.REFUSED,
        ),
        (Reply(403, ""), Submitted(R.API_REJECTED, 1, "403"), "failed", StatusNote.REFUSED),
        (Reply(429), Submitted(R.OUTCOME_UNKNOWN, 1), "submit_unknown", StatusNote.UNCONFIRMED),
        (Reply(502), Submitted(R.OUTCOME_UNKNOWN, 1), "submit_unknown", StatusNote.UNCONFIRMED),
        (Reply(200, ""), Submitted(R.OUTCOME_UNKNOWN, 1), "submit_unknown", StatusNote.UNCONFIRMED),
    ],
)
def test_after_sending_only_the_answer_counts(  # noqa: PLR0913, PLR0917
    db: Conn,
    submitter: Submitter,
    draft: str,
    freelancer_stub: StubFreelancer,
    telegram_stub: StubTelegram,
    reply: Reply,
    outcome: Submitted,
    ends: str,
    says: StatusNote,
) -> None:
    freelancer_stub.reply(POST, reply)
    assert submitter.submit(draft) == outcome
    assert (status(db, draft), note(telegram_stub)) == (ends, says.value)
    assert posts(freelancer_stub) == 1


CLOSED = {**USD, "status": "closed"}
POOR = {**USD, "budget": {"minimum": 5.0, "maximum": 60.0}}
EUROS = {**USD, "currency": {"id": 8, "code": "EUR", "exchange_rate": 1.0}}
UNPRICED = {**USD, "budget": {"minimum": 5.0}}
# The approved price would now be one for each hour.
HOURLY = {**USD, "type": "hourly"}


@pytest.mark.parametrize(
    ("project", "reason", "says"),
    [
        (CLOSED, R.PROJECT_CLOSED, StatusNote.PROJECT_CLOSED),
        (POOR, R.PRICE_POLICY, StatusNote.PRICE_POLICY),
        (EUROS, R.PRICE_POLICY, StatusNote.PRICE_POLICY),
        (UNPRICED, R.PRICE_POLICY, StatusNote.PRICE_POLICY),
        (HOURLY, R.PRICE_POLICY, StatusNote.PRICE_POLICY),
    ],
    ids=["closed", "budget", "currency", "no budget", "type"],
)
def test_a_project_that_changed_cancels_the_bid(  # noqa: PLR0913, PLR0917
    db: Conn,
    submitter: Submitter,
    draft: str,
    freelancer_stub: StubFreelancer,
    telegram_stub: StubTelegram,
    project: dict[str, Any],
    reason: Reason,
    says: StatusNote,
) -> None:
    freelancer_stub.success(project_path(1), project_json(id=1, **project))
    assert submitter.submit(draft) == Submitted(reason, 1)
    assert (status(db, draft), note(telegram_stub)) == ("cancelled", says.value)
    assert posts(freelancer_stub) == 0


@pytest.mark.parametrize(
    ("stored", "rate", "allowed"),
    [
        # Four hours at 25 USD are 100 of the project's currency, then 125.
        ({"hours": 4}, 1.0, True),
        ({"hours": 4}, 0.8, False),
        ({"limits": (12000, 12000)}, 1.0, True),
        ({"limits": (12001, 37500)}, 1.0, False),
        ({"limits": (3000, 11999)}, 1.0, False),
    ],
    ids=["hours", "weaker currency", "at the limits", "below the floor", "above the ceiling"],
)
def test_the_limits_stored_with_the_draft_still_count(  # noqa: PLR0913, PLR0917
    db: Conn,
    submitter: Submitter,
    freelancer_stub: StubFreelancer,
    stored: dict[str, Any],
    rate: float,
    allowed: bool,
) -> None:
    draft_id = insert_open_draft(db, 1, "approved", honest=True, **stored)
    as_role(db, "fa_drafter")
    currency = {"id": 1, "code": "USD", "exchange_rate": rate}
    freelancer_stub.success(project_path(1), project_json(id=1, **{**USD, "currency": currency}))
    assert submitter.submit(draft_id).outcome is (R.BID_PLACED if allowed else R.PRICE_POLICY)
    assert posts(freelancer_stub) == allowed


def test_a_bid_that_is_not_what_was_approved_is_cancelled(
    db: Conn, submitter: Submitter, freelancer_stub: StubFreelancer
) -> None:
    forged = insert_open_draft(db, 1, "approved", honest=False)
    as_role(db, "fa_drafter")
    done = submitter.submit(forged)
    says = StatusNote.APPROVAL_MISMATCH
    assert done == Submitted(R.APPROVAL_MISMATCH, 1, card_problem="no_card", unshown=says)
    assert submit_news(done) is SubmitNews.MISMATCH
    assert status(db, forged) == "cancelled"
    assert freelancer_stub.requests == []


@pytest.mark.parametrize(
    ("ago", "retracted", "says"),
    [
        # From an earlier attempt of this very draft.
        (timedelta(minutes=5), False, StatusNote.SUBMITTED),
        (timedelta(minutes=5), True, StatusNote.SUBMITTED),
        (timedelta(hours=2), False, StatusNote.ALREADY_BID),
        # Taken back before the owner approved this one.
        (timedelta(hours=2), True, None),
    ],
)
def test_a_bid_that_exists_is_never_followed_by_another(  # noqa: PLR0913, PLR0917
    db: Conn,
    submitter: Submitter,
    draft: str,
    freelancer_stub: StubFreelancer,
    telegram_stub: StubTelegram,
    ago: timedelta,
    retracted: bool,
    says: StatusNote | None,
) -> None:
    freelancer_stub.success(BIDS, {"bids": [bid(2), bid(1, id=55, ago=ago, retracted=retracted)]})
    done = submitter.submit(draft)
    found = db.execute("SELECT status, submitted_remote_id FROM drafts").fetchone()
    if says is None:
        assert (done.outcome, found) == (R.BID_PLACED, ("submitted", 991))
    else:
        assert (done.outcome, found) == (R.OWN_BID_FOUND, ("submitted", 55))
        assert note(telegram_stub) == says.value
    assert posts(freelancer_stub) == (says is None)


def test_the_newest_of_several_bids_is_the_one_recorded(
    db: Conn, submitter: Submitter, draft: str, freelancer_stub: StubFreelancer
) -> None:
    ago = timedelta(minutes=5)
    bids = [bid(1, id=55, ago=ago), bid(1, id=54, ago=2 * ago, retracted=True)]
    freelancer_stub.success(BIDS, {"bids": bids})
    submitter.submit(draft)
    assert db.execute("SELECT submitted_remote_id FROM drafts").fetchone() == (55,)


def released(db: Conn, draft_id: str, stub: StubFreelancer) -> bool:
    return status(db, draft_id) == "approved" and posts(stub) == 0


@pytest.mark.parametrize("left", [1, 2])
def test_the_reserve_is_never_spent(  # noqa: PLR0913, PLR0917
    db: Conn,
    submitter: Submitter,
    draft: str,
    freelancer_stub: StubFreelancer,
    telegram_stub: StubTelegram,
    left: int,
) -> None:
    spent = [bid(10 + n) for n in range(6 - left)]
    freelancer_stub.success(BIDS, {"bids": spent})
    done = submitter.submit(draft)
    if left == 1:
        assert done == Submitted(R.NO_BIDS_LEFT, 1)
        assert note(telegram_stub) == StatusNote.NO_BIDS_LEFT.value
        assert released(db, draft, freelancer_stub)
    else:
        assert done.outcome is R.BID_PLACED


def test_a_bid_that_may_be_on_its_way_counts_as_spent(
    db: Conn, submitter: Submitter, draft: str, freelancer_stub: StubFreelancer
) -> None:
    freelancer_stub.success(BIDS, {"bids": [bid(10 + n) for n in range(4)]})
    insert_open_draft(db, 2, "submit_unknown")
    as_role(db, "fa_drafter")
    assert submitter.submit(draft).outcome is R.NO_BIDS_LEFT
    assert released(db, draft, freelancer_stub)


@pytest.mark.parametrize("listed", [False, True])
def test_a_bid_another_job_places_meanwhile_counts_once(  # noqa: PLR0913, PLR0917
    db: Conn,
    submitter: Submitter,
    reader: Reader,
    draft: str,
    freelancer_stub: StubFreelancer,
    listed: bool,
) -> None:
    # Of the six bids one is kept in reserve.
    spent = [bid(10 + n) for n in range(4 if not listed else 3)]
    freelancer_stub.success(BIDS, {"bids": [*spent, *([bid(2, id=77)] if listed else [])]})

    def another_job() -> None:
        other = insert_open_draft(db, 2, "submitting", claimed_ago=timedelta(0))
        db.execute(
            "UPDATE drafts SET status = 'submitted', submitted_remote_id = 77 WHERE id = %s",
            (other,),
        )
        as_role(db, "fa_drafter")

    reader.meanwhile = another_job
    done = submitter.submit(draft)
    if listed:
        assert done.outcome is R.BID_PLACED
    else:
        assert done.outcome is R.NO_BIDS_LEFT
        assert released(db, draft, freelancer_stub)


@pytest.mark.parametrize(
    ("since_midnight", "outcome"),
    [(timedelta(seconds=1), R.CAPS_REACHED), (timedelta(minutes=-1), R.BID_PLACED)],
)
def test_the_daily_limit_starts_anew_at_the_owners_midnight(
    db: Conn, submitter: Submitter, draft: str, since_midnight: timedelta, outcome: R
) -> None:
    now = datetime.now(UTC)
    ago = now - local_day_start(now, make_config()) - since_midnight
    for number in range(4):
        other = insert_open_draft(
            db, 10 + number, "submitting", claimed_ago=ago, approved_ago=ago + timedelta(minutes=1)
        )
        db.execute(
            "UPDATE drafts SET status = 'submitted', submitted_remote_id = 1 WHERE id = %s",
            (other,),
        )
    as_role(db, "fa_drafter")
    assert submitter.submit(draft).outcome is outcome


@pytest.mark.parametrize("sent", [3, 4])
def test_the_daily_limit_makes_a_bid_wait(  # noqa: PLR0913, PLR0917
    db: Conn,
    submitter: Submitter,
    draft: str,
    freelancer_stub: StubFreelancer,
    telegram_stub: StubTelegram,
    sent: int,
) -> None:
    for number in range(sent):
        other = insert_open_draft(db, 10 + number, "submitting", claimed_ago=timedelta(0))
        db.execute(
            "UPDATE drafts SET status = 'submitted', submitted_remote_id = 1 WHERE id = %s",
            (other,),
        )
    as_role(db, "fa_drafter")
    done = submitter.submit(draft)
    if sent == 4:
        assert done == Submitted(R.CAPS_REACHED, 1)
        assert note(telegram_stub) == StatusNote.CAPS_REACHED.value
        assert released(db, draft, freelancer_stub)
    else:
        assert done.outcome is R.BID_PLACED


@pytest.mark.parametrize(
    ("path", "reply", "fault", "news"),
    [
        (SELF, Reply(401), "account:401", SubmitNews.NO_ACCESS),
        (SELF, Reply(403), "account:403", SubmitNews.NO_ACCESS),
        (BIDS, Reply(403), "account:403", SubmitNews.NO_ACCESS),
        (project_path(1), Reply(401), "preflight:401", SubmitNews.NO_ACCESS),
        # About the project alone: no reason to replace the token.
        (project_path(1), Reply(403), "preflight:403", SubmitNews.PROJECT_UNREAD),
        (SELF, Reply(503), "account:503", None),
        (
            SELF,
            Reply(body={"status": "success", "result": {"id": OWNER, "username": "o"}}),
            "preflight:allowance_unknown",
            None,
        ),
        (BIDS, Reply(500), "account:500", None),
        (project_path(1), Reply(404), "preflight:404", SubmitNews.PROJECT_UNREAD),
        (project_path(1), Reply(body="<html>"), "preflight:bad_answer", None),
    ],
)
def test_what_cannot_be_checked_is_not_sent(  # noqa: PLR0913, PLR0917
    db: Conn,
    submitter: Submitter,
    draft: str,
    freelancer_stub: StubFreelancer,
    telegram_stub: StubTelegram,
    path: str,
    reply: Reply,
    fault: str,
    news: SubmitNews | None,
) -> None:
    freelancer_stub.reply(path, reply)
    done = submitter.submit(draft)
    assert done == Submitted(R.PREFLIGHT_TRANSIENT, 1, faults=(fault,))
    assert submit_news(done) is news
    assert note(telegram_stub) == StatusNote.NOT_SENT_YET.value
    assert released(db, draft, freelancer_stub)


def test_a_pause_after_the_claim_still_stops_the_bid(  # noqa: PLR0913, PLR0917
    db: Conn,
    submitter: Submitter,
    draft: str,
    reader: Reader,
    freelancer_stub: StubFreelancer,
    telegram_stub: StubTelegram,
) -> None:
    def pause() -> None:
        reset_role(db)
        db.execute("UPDATE runtime_state SET paused = true")
        as_role(db, "fa_drafter")

    reader.meanwhile = pause
    assert submitter.submit(draft) == Submitted(R.KILL_SWITCH, 1)
    assert note(telegram_stub) == StatusNote.PAUSED.value
    assert released(db, draft, freelancer_stub)
    assert submitter.submit(draft) == Submitted(ClaimRefusal.PAUSED)


def test_a_job_that_is_too_late_puts_the_draft_back(
    db: Conn,
    submitter: Submitter,
    draft: str,
    freelancer_stub: StubFreelancer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(submits, "SEND_WITHIN", timedelta(0))
    assert submitter.submit(draft) == Submitted(R.PREFLIGHT_TRANSIENT, 1, faults=("not_sent",))
    assert released(db, draft, freelancer_stub)


def test_a_database_error_before_the_request_puts_the_draft_back(  # noqa: PLR0913, PLR0917
    db: Conn,
    submitter: Submitter,
    draft: str,
    reader: Reader,
    freelancer_stub: StubFreelancer,
    telegram_stub: StubTelegram,
) -> None:
    def close_the_switch() -> None:
        reset_role(db)
        db.execute("REVOKE SELECT ON runtime_state FROM fa_drafter")
        as_role(db, "fa_drafter")

    reader.meanwhile = close_the_switch
    done = submitter.submit(draft)
    assert done == Submitted(R.PREFLIGHT_TRANSIENT, 1, faults=("preflight:store:42501",))
    assert note(telegram_stub) == StatusNote.NOT_SENT_YET.value
    assert released(db, draft, freelancer_stub)


def test_a_claim_that_cannot_be_checked_sends_nothing(
    db: Conn,
    submitter: Submitter,
    draft: str,
    freelancer_stub: StubFreelancer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # PostgreSQL cannot add this much to a time.
    monkeypatch.setattr(submits, "SEND_WITHIN", timedelta(days=200_000_000))
    done = submitter.submit(draft)
    assert done == Submitted(R.PREFLIGHT_TRANSIENT, 1, faults=("fence:store:22008",))
    assert released(db, draft, freelancer_stub)


def test_a_job_that_lost_its_claim_does_nothing_more(  # noqa: PLR0913, PLR0917
    db: Conn,
    submitter: Submitter,
    draft: str,
    reader: Reader,
    freelancer_stub: StubFreelancer,
    telegram_stub: StubTelegram,
) -> None:
    def judged_by_the_hourly_run() -> None:
        db.execute("UPDATE drafts SET status = 'submit_unknown'")

    reader.meanwhile = judged_by_the_hourly_run
    done = submitter.submit(draft)
    assert done == Submitted(Lost.CLAIM_LOST, 1, faults=("not_sent",))
    assert done.not_saved
    assert submit_news(done) is SubmitNews.NOT_SAVED
    assert (status(db, draft), posts(freelancer_stub)) == ("submit_unknown", 0)
    assert telegram_stub.calls == []


def test_a_placed_bid_stands_when_its_card_cannot_be_changed(
    db: Conn, submitter: Submitter, draft: str, telegram_stub: StubTelegram
) -> None:
    telegram_stub.queue("editMessageText", api_error(400, "message to edit not found"))
    done = submitter.submit(draft)
    assert (done.outcome, status(db, draft)) == (R.BID_PLACED, "submitted")
    assert (done.card_problem, done.unshown) == ("api_400", StatusNote.SUBMITTED)


def test_a_bid_that_cannot_be_recorded_stays_open_for_the_hourly_run(  # noqa: PLR0913, PLR0917
    db: Conn,
    submitter: Submitter,
    draft: str,
    reader: Reader,
    freelancer_stub: StubFreelancer,
    telegram_stub: StubTelegram,
) -> None:
    def break_the_log() -> None:
        reset_role(db)
        db.execute("REVOKE INSERT ON audit_log FROM fa_drafter")
        as_role(db, "fa_drafter")

    reader.meanwhile = break_the_log
    done = submitter.submit(draft)
    assert done == Submitted(R.BID_PLACED, 1, faults=("settle:store:42501",))
    assert (status(db, draft), posts(freelancer_stub)) == ("submitting", 1)
    assert telegram_stub.calls == []
