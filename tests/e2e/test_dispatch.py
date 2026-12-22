"""The submit workflow dispatch over real HTTP to a local server."""

from __future__ import annotations

import json
import logging

import pytest
from pydantic import SecretStr

from freelancer_agent.config import ConfigError
from freelancer_agent.runner.dispatch import DispatchError, WorkflowDispatcher
from tests.fixtures.http_stub import StubHttp

TOKEN = "fake-token-for-the-stub"  # noqa: S105
DRAFT = "550e8400-e29b-41d4-a716-446655440000"


def dispatcher(base_url: str, timeout_s: float = 5.0) -> WorkflowDispatcher:
    return WorkflowDispatcher(
        "owner/some.repo", SecretStr(TOKEN), base_url=base_url, timeout_s=timeout_s
    )


@pytest.mark.parametrize("status", [200, 204])
def test_a_dispatch_names_the_workflow_the_task_and_the_draft(
    http_stub: StubHttp, status: int
) -> None:
    http_stub.status = status
    dispatcher(http_stub.base_url).submit(DRAFT)
    (request,) = http_stub.requests
    assert (request.method, request.path) == (
        "POST",
        "/repos/owner/some.repo/actions/workflows/mcp-dispatch.yml/dispatches",
    )
    assert json.loads(request.body) == {
        "ref": "main",
        "inputs": {"task": "submit", "draft_id": DRAFT},
    }
    assert request.headers["authorization"] == f"Bearer {TOKEN}"
    assert request.headers["accept"] == "application/vnd.github+json"
    assert request.headers["x-github-api-version"] == "2022-11-28"


@pytest.mark.parametrize("status", [302, 401, 422, 500])
def test_a_refused_dispatch_is_an_error_and_is_not_repeated(
    http_stub: StubHttp, caplog: pytest.LogCaptureFixture, status: int
) -> None:
    caplog.set_level(logging.DEBUG)
    http_stub.status = status
    http_stub.headers = {"Location": f"{http_stub.base_url}/elsewhere"}
    sender = dispatcher(http_stub.base_url)
    with pytest.raises(DispatchError) as caught:
        sender.submit(DRAFT)
    assert caught.value.code == f"http_{status}"
    assert len(http_stub.requests) == 1
    # A chained library exception would carry the request and its token.
    assert (caught.value.__cause__, caught.value.__context__) == (None, None)
    assert TOKEN not in caplog.text + repr(caught.value) + repr(sender) + repr(vars(sender))


def test_a_github_that_does_not_answer_is_an_error(http_stub: StubHttp, closed_url: str) -> None:
    http_stub.delay_s = 1.0
    with pytest.raises(DispatchError, match=r"^timeout$") as slow:
        dispatcher(http_stub.base_url, timeout_s=0.2).submit(DRAFT)
    with pytest.raises(DispatchError, match=r"^connect$") as closed:
        dispatcher(closed_url).submit(DRAFT)
    assert (slow.value.__context__, closed.value.__context__) == (None, None)


@pytest.mark.parametrize("repository", ["", "x", "a/", "a/b/c", "a/..", "./b", "a/b?c", "a/b\n"])
def test_a_malformed_repository_is_refused_up_front(repository: str) -> None:
    with pytest.raises(ConfigError, match="owner/name"):
        WorkflowDispatcher(repository, SecretStr(TOKEN))


@pytest.mark.parametrize("draft_id", ["", "../x", DRAFT.upper(), DRAFT.replace("-", "")])
def test_anything_but_a_draft_id_is_refused_and_nothing_is_sent(
    http_stub: StubHttp, draft_id: str
) -> None:
    with pytest.raises(ValueError, match="UUID"):
        dispatcher(http_stub.base_url).submit(draft_id)
    assert http_stub.requests == []
