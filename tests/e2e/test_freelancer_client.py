"""E2E: the Freelancer client against a real local stub server."""

from __future__ import annotations

import gzip
import json
import random
import time
import tracemalloc
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr
from requests.utils import default_user_agent

from freelancer_agent.config import ConfigError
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
    client_json,
    project_json,
    self_json,
)

TOKEN = "test-token-not-real-1234"  # noqa: S105 (fake token for the stub server)
ACTIVE = "projects/0.1/projects/active/"
SELF = "users/0.1/self/"
BIDS = "projects/0.1/bids/"
CLIENT = "users/0.1/users/555/"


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
        deadline_s=options.get("deadline_s", 30.0),
        max_body_bytes=int(options.get("max_body_bytes", 5_000_000)),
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


class TestOwnBidsPaging:
    def test_all_pages_are_read_until_a_short_page(self, freelancer_stub: StubFreelancer) -> None:
        full: dict[str, object] = {"bids": [bid_json(1000 + i) for i in range(100)]}
        rest: dict[str, object] = {"bids": [bid_json(5000 + i) for i in range(3)]}
        freelancer_stub.reply(
            BIDS,
            Reply(body={"status": "success", "result": full}),
            Reply(body={"status": "success", "result": rest}),
        )
        bids = client(freelancer_stub, Sleeps()).own_bids(76352507)
        assert len(bids.bids) == 103
        offsets = [dict(r.query)["offset"] for r in freelancer_stub.requests]
        assert offsets == ["0", "100"]

    def test_too_many_bids_fails_instead_of_returning_a_partial_list(
        self, freelancer_stub: StubFreelancer
    ) -> None:
        full: dict[str, object] = {"bids": [bid_json(1000 + i) for i in range(100)]}
        freelancer_stub.success(BIDS, full)  # every page is full
        with pytest.raises(FreelancerApiError, match="partial list"):
            client(freelancer_stub, Sleeps()).own_bids(76352507)
        assert len(freelancer_stub.requests) == 20

    def test_more_project_ids_than_a_page_are_refused(
        self, freelancer_stub: StubFreelancer
    ) -> None:
        with pytest.raises(ValueError, match="at most 100"):
            client(freelancer_stub, Sleeps()).own_bids(1, project_ids=list(range(1, 102)))
        assert freelancer_stub.requests == []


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
            ("<html>maintenance</html>", "not usable JSON"),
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

    @pytest.mark.parametrize("value", ["nan", "inf", "-inf", "soon"])
    def test_unusable_retry_after_falls_back_to_backoff(
        self, freelancer_stub: StubFreelancer, value: str
    ) -> None:
        freelancer_stub.reply(
            SELF,
            Reply(status=429, body="", headers={"Retry-After": value}),
            Reply(body={"status": "success", "result": self_json()}),
        )
        sleeps = Sleeps()
        assert client(freelancer_stub, sleeps).get_self().id == 76352507
        assert len(sleeps.calls) == 1
        assert 1.0 <= sleeps.calls[0] <= 1.5

    def test_a_slow_trickle_cannot_outlast_the_deadline(
        self, freelancer_stub: StubFreelancer
    ) -> None:
        body = {"status": "success", "result": self_json()}
        freelancer_stub.reply(SELF, Reply(body=body, trickle_s=0.05))  # about 10 s in total
        started = time.monotonic()
        with pytest.raises(FreelancerApiError, match="deadline"):
            client(freelancer_stub, Sleeps(), deadline_s=0.6, max_get_attempts=1).get_self()
        assert time.monotonic() - started < 2.0

    def test_gzip_bodies_are_decoded(self, freelancer_stub: StubFreelancer) -> None:
        body = gzip.compress(json.dumps({"status": "success", "result": self_json()}).encode())
        freelancer_stub.reply(SELF, Reply(body=body, headers={"Content-Encoding": "gzip"}))
        assert client(freelancer_stub, Sleeps()).get_self().id == 76352507
        assert "gzip" in freelancer_stub.requests[0].headers["Accept-Encoding"]
        assert freelancer_stub.requests[0].headers["User-Agent"] == default_user_agent()

    def test_a_slow_gzip_header_cannot_outlast_the_deadline(
        self, freelancer_stub: StubFreelancer
    ) -> None:
        # A gzip header with the comment flag set, then comment bytes sent slowly:
        # a decoder would keep waiting for output, so only a real deadline helps.
        header = bytes([0x1F, 0x8B, 0x08, 0x10, 0, 0, 0, 0, 0, 0xFF])
        freelancer_stub.reply(
            SELF,
            Reply(body=header + b"c" * 40, headers={"Content-Encoding": "gzip"}, trickle_s=0.1),
        )
        started = time.monotonic()
        with pytest.raises(FreelancerApiError, match="deadline"):
            client(freelancer_stub, Sleeps(), deadline_s=0.8, max_get_attempts=1).get_self()
        assert time.monotonic() - started < 1.5

    def test_a_gzip_bomb_is_stopped_by_the_output_cap(
        self, freelancer_stub: StubFreelancer
    ) -> None:
        bomb = gzip.compress(b"0" * 2_000_000)  # about 2 KB on the wire
        freelancer_stub.reply(SELF, Reply(body=bomb, headers={"Content-Encoding": "gzip"}))
        with pytest.raises(FreelancerApiError, match="once decompressed"):
            client(freelancer_stub, Sleeps(), max_body_bytes=100_000).get_self()

    @pytest.mark.parametrize(
        ("body", "encoding", "message"),
        [
            (b"not gzip at all", "gzip", "corrupt gzip"),
            (gzip.compress(b'{"status": "success"}')[:-6], "gzip", "truncated gzip"),
            (b"{}", "br", "unsupported content encoding"),
            (gzip.compress(b'{"status": "success"}') + b"junk", "gzip", "trailing data"),
        ],
    )
    def test_bad_encodings_are_api_errors(
        self, freelancer_stub: StubFreelancer, body: bytes, encoding: str, message: str
    ) -> None:
        freelancer_stub.reply(SELF, Reply(body=body, headers={"Content-Encoding": encoding}))
        with pytest.raises(FreelancerApiError, match=message):
            client(freelancer_stub, Sleeps()).get_self()

    def test_a_truncated_body_is_retried(self, freelancer_stub: StubFreelancer) -> None:
        freelancer_stub.reply(
            SELF,
            Reply(body=b"abcd", declared_length=100),
            Reply(body={"status": "success", "result": self_json()}),
        )
        assert client(freelancer_stub, Sleeps()).get_self().id == 76352507
        assert len(freelancer_stub.requests) == 2

    def test_a_stalled_body_times_out_and_is_retried(self, freelancer_stub: StubFreelancer) -> None:
        freelancer_stub.reply(
            SELF,
            Reply(body=b"abcd", declared_length=100, stall_s=1.0),
            Reply(body={"status": "success", "result": self_json()}),
        )
        assert client(freelancer_stub, Sleeps(), timeout_s=0.3).get_self().id == 76352507
        assert len(freelancer_stub.requests) == 2

    def test_a_retry_after_beyond_the_deadline_gives_up_without_waiting(
        self, freelancer_stub: StubFreelancer
    ) -> None:
        freelancer_stub.reply(SELF, Reply(status=429, body="", headers={"Retry-After": "50"}))
        sleeps = Sleeps()
        with pytest.raises(FreelancerApiError) as caught:
            client(freelancer_stub, sleeps, deadline_s=5.0).get_self()
        assert caught.value.status == 429
        assert sleeps.calls == []

    def test_an_oversized_body_is_refused(self, freelancer_stub: StubFreelancer) -> None:
        freelancer_stub.reply(SELF, Reply(body={"status": "success", "pad": "x" * 5000}))
        with pytest.raises(FreelancerApiError, match="exceeds 1000 bytes"):
            client(freelancer_stub, Sleeps(), max_body_bytes=1000).get_self()

    def test_deeply_nested_json_is_an_api_error(self, freelancer_stub: StubFreelancer) -> None:
        freelancer_stub.reply(SELF, Reply(body="[" * 100_000 + "]" * 100_000))
        with pytest.raises(FreelancerApiError, match="not usable JSON"):
            client(freelancer_stub, Sleeps()).get_self()

    def test_ids_sent_as_strings_are_rejected(self, freelancer_stub: StubFreelancer) -> None:
        freelancer_stub.success(SELF, {**self_json(), "id": "76352507"})
        with pytest.raises(FreelancerApiError, match="did not match SelfUser"):
            client(freelancer_stub, Sleeps()).get_self()

    def test_proxy_settings_in_the_environment_are_ignored(
        self, freelancer_stub: StubFreelancer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # A proxy that does not exist: if it were used, the request would fail.
        monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
        monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
        monkeypatch.setenv("NO_PROXY", "")
        freelancer_stub.success(SELF, self_json())
        assert client(freelancer_stub, Sleeps()).get_self().id == 76352507

    def test_credentials_in_the_environment_are_ignored(
        self, freelancer_stub: StubFreelancer, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        netrc = tmp_path / "netrc"
        netrc.write_text("default login somebody password secret\n", encoding="utf-8")
        monkeypatch.setenv("NETRC", str(netrc))
        freelancer_stub.success(SELF, self_json())
        client(freelancer_stub, Sleeps()).get_self()
        (request,) = freelancer_stub.requests
        assert "Authorization" not in request.headers

    def test_a_redirect_that_unpacks_to_a_flood_is_never_read(
        self, freelancer_stub: StubFreelancer
    ) -> None:
        headers = {"Location": "/evil", "Content-Encoding": "gzip"}
        flood = gzip.compress(bytes(30_000_000))
        freelancer_stub.reply(SELF, Reply(status=302, body=flood, headers=headers))
        api = client(freelancer_stub, Sleeps())
        tracemalloc.start()
        try:
            with pytest.raises(FreelancerApiError) as caught:
                api.get_self()
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        assert (caught.value.status, len(freelancer_stub.requests)) == (302, 1)
        assert peak < 5_000_000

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
            "users/0.1/self/\n",
            "projects/0.1/projects/" + chr(0xFF11) + chr(0xFF12) + "/",  # fullwidth digits
            "projects/0.1/projects/" + chr(0x0661) + "/",  # Arabic Indic digit
            "projects/0.1/projects/%31/",
            "projects/0.1//projects/active/",
            "projects\\0.1\\bids\\",
            "users/0.1/self/#frag",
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


class TestClientProfile:
    def test_the_profile_is_read_with_its_details(self, freelancer_stub: StubFreelancer) -> None:
        freelancer_stub.reply(CLIENT, Reply(body={"status": "success", "result": client_json()}))
        profile = client(freelancer_stub, Sleeps()).get_client(555)
        assert (profile.id, profile.username) == (555, "acme")
        (request,) = freelancer_stub.requests
        assert sorted(request.query) == [
            ("employer_reputation", "true"),
            ("location_details", "true"),
            ("status", "true"),
        ]

    def test_a_bare_profile_is_accepted(self, freelancer_stub: StubFreelancer) -> None:
        freelancer_stub.reply(CLIENT, Reply(body={"status": "success", "result": {"id": 555}}))
        assert client(freelancer_stub, Sleeps()).get_client(555).username is None

    @pytest.mark.parametrize("result", [client_json(id=556), client_json(id="555"), {}])
    def test_another_or_no_user_is_refused(
        self, freelancer_stub: StubFreelancer, result: dict[str, Any]
    ) -> None:
        freelancer_stub.reply(CLIENT, Reply(body={"status": "success", "result": result}))
        with pytest.raises(FreelancerApiError):
            client(freelancer_stub, Sleeps()).get_client(555)

    @pytest.mark.parametrize("bad", [0, -1, True])
    def test_an_invalid_id_never_reaches_the_network(
        self, freelancer_stub: StubFreelancer, bad: int
    ) -> None:
        with pytest.raises(ValueError, match="positive"):
            client(freelancer_stub, Sleeps()).get_client(bad)
        assert freelancer_stub.requests == []


class TestProject:
    def test_an_answer_about_another_project_is_refused(
        self, freelancer_stub: StubFreelancer
    ) -> None:
        freelancer_stub.success("projects/0.1/projects/7/", project_json(id=8))
        with pytest.raises(FreelancerApiError, match="asked for project 7, got 8"):
            client(freelancer_stub, Sleeps()).get_project(7)


class TestConstruction:
    @pytest.mark.parametrize(
        "url",
        [
            "http://www.freelancer.com/api/",
            "ftp://www.freelancer.com/api/",
            "https://user:pw@www.freelancer.com/api/",
            "https://www.freelancer.com/api",
        ],
    )
    def test_only_https_base_urls_are_accepted(self, url: str) -> None:
        with pytest.raises(ValueError, match="base_url"):
            FreelancerClient(url, SecretStr(TOKEN))

    @pytest.mark.parametrize("bad", ["", "to\nken-value", "tökén-value"])
    def test_a_token_no_header_can_carry_is_refused_unseen(self, bad: str) -> None:
        with pytest.raises(ConfigError, match="malformed") as caught:
            FreelancerClient("https://www.freelancer.com/api/", SecretStr(bad))
        assert not bad or bad not in str(caught.value)

    @pytest.mark.parametrize("bad", [[0], [-1], [True]])
    def test_skill_ids_are_validated_before_sending(
        self, freelancer_stub: StubFreelancer, bad: list[int]
    ) -> None:
        with pytest.raises(ValueError, match="positive integers"):
            client(freelancer_stub, Sleeps()).search_active_projects(skill_ids=bad)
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

    @pytest.mark.parametrize(
        "changes",
        [
            {"budget": {"minimum": 500.0, "maximum": 100.0}},
            {"budget": {"minimum": 1.0, "maximum": 1e12}},
            {"currency": {"code": "USD", "exchange_rate": 1e-12}},
        ],
    )
    def test_client_set_nonsense_makes_the_project_unusable_not_the_run(
        self, changes: dict[str, object]
    ) -> None:
        project = Project.model_validate(project_json(**changes))
        with pytest.raises(UnusableProjectError, match="unusable pricing"):
            pricing_context(project)


def test_a_response_that_does_not_match_leaves_no_client_text_in_the_error(
    freelancer_stub: StubFreelancer,
) -> None:
    broken = project_json(description="private client text", budget={"maximum": 5})
    freelancer_stub.success("projects/0.1/projects/7/", broken)
    client = FreelancerClient(freelancer_stub.base_url, SecretStr("test-token"))
    with client, pytest.raises(FreelancerApiError) as caught:
        client.get_project(7)
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    assert "private" not in str(caught.value)


def test_an_address_no_request_can_use_is_an_api_error() -> None:
    client = FreelancerClient("https://*.example.test/api/", SecretStr("test-token"))
    with pytest.raises(FreelancerApiError, match="InvalidURL") as failure:
        client.get_self()
    assert failure.value.code == "unavailable"
