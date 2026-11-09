"""E2E: the Freelancer client against a real local stub server."""

from __future__ import annotations

import random
from decimal import Decimal

import pytest
from pydantic import SecretStr

from freelancer_agent.domain.selection import SkipReason, prefilter
from freelancer_agent.freelancer.client import (
    AUTH_HEADER,
    ForbiddenEndpointError,
    FreelancerApiError,
    FreelancerClient,
)
from freelancer_agent.freelancer.mapping import (
    UnusableProjectError,
    pricing_context,
    project_facts,
    projects_already_bid,
)
from freelancer_agent.freelancer.schemas import Project
from tests.fixtures.config_factory import make_config
from tests.fixtures.freelancer_stub import (
    Reply,
    StubFreelancer,
    bid_json,
    project_json,
    self_json,
)

TOKEN = "test-token-not-real-1234"  # noqa: S105 (fake token for the stub server)
ACTIVE = "projects/0.1/projects/active/"
SELF = "users/0.1/self/"
BIDS = "projects/0.1/bids/"


class Sleeps:
    def __init__(self) -> None:
        self.calls: list[float] = []

    def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)


def client(stub: StubFreelancer, sleeps: Sleeps, **options: float) -> FreelancerClient:
    return FreelancerClient(
        stub.base_url,
        SecretStr(TOKEN),
        sleep=sleeps,
        rng=random.Random(1),
        timeout_s=options.get("timeout_s", 2.0),
        max_get_attempts=int(options.get("max_get_attempts", 3)),
    )


class TestReads:
    def test_search_sends_auth_and_skills_and_parses_exact_money(
        self, freelancer_stub: StubFreelancer
    ) -> None:
        freelancer_stub.success(ACTIVE, {"projects": [project_json()], "total_count": 1})
        page = client(freelancer_stub, Sleeps()).search_active_projects(skill_ids=[13, 95])

        project = page.projects[0]
        assert project.currency.exchange_rate == Decimal("0.010684")  # exact, not a float
        assert project.budget.maximum == Decimal("12500.0")
        assert (project.bid_stats.bid_count, [j.id for j in project.jobs]) == (3, [13, 95])
        sent = freelancer_stub.requests[0]
        assert sent.headers[AUTH_HEADER] == TOKEN
        assert ("jobs[]", "13") in sent.query
        assert ("jobs[]", "95") in sent.query

    def test_self_reports_the_bid_allowance(self, freelancer_stub: StubFreelancer) -> None:
        freelancer_stub.success(SELF, self_json())
        me = client(freelancer_stub, Sleeps()).get_self()
        assert me.membership_package is not None
        assert (me.id, me.membership_package.bid_limit) == (76352507, 6)

    def test_own_bids_ignore_retracted_ones(self, freelancer_stub: StubFreelancer) -> None:
        freelancer_stub.success(
            BIDS, {"bids": [bid_json(11), bid_json(22, retracted=True)], "users": {}}
        )
        bids = client(freelancer_stub, Sleeps()).own_bids(76352507, project_ids=[11, 22])
        assert projects_already_bid(bids) == frozenset({11})
        assert ("projects[]", "22") in freelancer_stub.requests[0].query


class TestFailures:
    def test_not_found_fails_without_retrying(self, freelancer_stub: StubFreelancer) -> None:
        sleeps = Sleeps()
        with pytest.raises(FreelancerApiError) as caught:
            client(freelancer_stub, sleeps).get_project(999)
        assert caught.value.status == 404
        assert len(freelancer_stub.requests) == 1
        assert sleeps.calls == []

    def test_rate_limit_waits_for_retry_after_then_succeeds(
        self, freelancer_stub: StubFreelancer
    ) -> None:
        freelancer_stub.reply(
            SELF,
            Reply(status=429, body="", headers={"Retry-After": "2"}),
            Reply(body={"status": "success", "result": self_json()}),
        )
        sleeps = Sleeps()
        assert client(freelancer_stub, sleeps).get_self().id == 76352507
        assert sleeps.calls == [2.0]
        assert len(freelancer_stub.requests) == 2

    def test_server_errors_retry_with_backoff_then_give_up(
        self, freelancer_stub: StubFreelancer
    ) -> None:
        freelancer_stub.reply(SELF, Reply(status=503, body=""))
        sleeps = Sleeps()
        with pytest.raises(FreelancerApiError) as caught:
            client(freelancer_stub, sleeps).get_self()
        assert caught.value.status == 503
        assert len(freelancer_stub.requests) == 3
        assert len(sleeps.calls) == 2
        assert 1.0 <= sleeps.calls[0] <= 1.5
        assert 2.0 <= sleeps.calls[1] <= 3.0

    def test_a_hanging_server_times_out_and_retries(self, freelancer_stub: StubFreelancer) -> None:
        freelancer_stub.reply(SELF, Reply(body={"status": "success"}, delay_s=0.6))
        with pytest.raises(FreelancerApiError, match="Timeout"):
            client(freelancer_stub, Sleeps(), timeout_s=0.2, max_get_attempts=2).get_self()
        assert len(freelancer_stub.requests) == 2

    @pytest.mark.parametrize(
        ("body", "message"),
        [
            ({"status": "error", "message": "nope"}, "unsuccessful envelope"),
            ("<html>maintenance</html>", "not JSON"),
            ({"status": "success", "result": [1, 2]}, "no result object"),
            ({"status": "success", "result": {"id": 1}}, "did not match SelfUser"),
        ],
    )
    def test_untrustworthy_bodies_are_rejected(
        self, freelancer_stub: StubFreelancer, body: object, message: str
    ) -> None:
        freelancer_stub.reply(SELF, Reply(body=body))
        with pytest.raises(FreelancerApiError, match=message):
            client(freelancer_stub, Sleeps()).get_self()

    def test_redirects_are_not_followed(self, freelancer_stub: StubFreelancer) -> None:
        freelancer_stub.reply(SELF, Reply(status=302, body="", headers={"Location": "/evil"}))
        with pytest.raises(FreelancerApiError) as caught:
            client(freelancer_stub, Sleeps()).get_self()
        assert caught.value.status == 302
        assert len(freelancer_stub.requests) == 1

    def test_the_token_never_appears_in_errors_or_repr(
        self, freelancer_stub: StubFreelancer
    ) -> None:
        freelancer_stub.reply(SELF, Reply(status=500, body=TOKEN))
        api = client(freelancer_stub, Sleeps(), max_get_attempts=1)
        with pytest.raises(FreelancerApiError) as caught:
            api.get_self()
        assert TOKEN not in str(caught.value)
        assert TOKEN not in repr(api)


class TestAllowlist:
    @pytest.mark.parametrize(
        "path",
        [
            "projects/0.1/milestones/",
            "projects/0.1/milestone_requests/",
            "users/0.1/self/withdrawals/",
            "payments/0.1/payments/",
            "projects/0.1/projects/",
            "projects/0.1/projects/1/../../milestones/",
            "users/0.1/self/?x=../../payments",
            "messages/0.1/messages/",
        ],
    )
    def test_money_and_unlisted_endpoints_are_never_sent(
        self, freelancer_stub: StubFreelancer, path: str
    ) -> None:
        api = client(freelancer_stub, Sleeps())
        with pytest.raises(ForbiddenEndpointError):
            api._get(path, [])  # pyright: ignore[reportPrivateUsage]
        assert freelancer_stub.requests == []

    @pytest.mark.parametrize("bad", [0, -5, True])
    def test_ids_must_be_positive_integers(self, freelancer_stub: StubFreelancer, bad: int) -> None:
        with pytest.raises(ValueError, match="positive integers"):
            client(freelancer_stub, Sleeps()).get_project(bad)
        assert freelancer_stub.requests == []


class TestMappingIntoTheDomain:
    def test_a_fetched_project_feeds_the_prefilter(self, freelancer_stub: StubFreelancer) -> None:
        freelancer_stub.success(ACTIVE, {"projects": [project_json()], "total_count": 1})
        project = (
            client(freelancer_stub, Sleeps()).search_active_projects(skill_ids=[13]).projects[0]
        )
        config = make_config()

        fresh = project_facts(project, already_bid=False, client_country=None)
        assert fresh.pricing.usd_per_unit == Decimal("0.010684")
        assert prefilter(fresh, config) is None  # about 16 to 134 USD, inside the window
        assert (
            prefilter(project_facts(project, already_bid=True, client_country=None), config)
            is SkipReason.ALREADY_BID
        )

    def test_project_without_maximum_budget_is_unusable(self) -> None:
        project = Project.model_validate(project_json(budget={"minimum": 10.0}))
        with pytest.raises(UnusableProjectError, match="no maximum budget"):
            pricing_context(project)
