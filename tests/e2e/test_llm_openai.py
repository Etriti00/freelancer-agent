"""The OpenAI adapter end to end: real SDK, real HTTP to a stub, real call log in Postgres.

The service rules (budget, backoff, correction) are covered once, in the
Anthropic suite; this suite covers what is specific to the Responses API and
the classification of its replies, through the same service.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import pytest
from pydantic import BaseModel, ConfigDict, Field

from freelancer_agent.config import ConfigError, ModelConfig
from freelancer_agent.llm.openai_adapter import OpenAIAdapter, strict_schema
from freelancer_agent.llm.policy import cost_usd_micros, json_schema_for, worst_case_input_tokens
from freelancer_agent.llm.service import LLMService, RoleModel
from freelancer_agent.llm.types import MAX_TOKEN_COUNT, LLMUnavailableError, Role
from freelancer_agent.store.repository import Repository
from tests.fixtures.llm_service import (
    CONTEXT,
    VALID,
    Conn,
    Sleeps,
    Triage,
    call,
    llm_service,
    logged,
    model_config,
)
from tests.fixtures.llm_stub import (
    Reply,
    StubLLM,
    openai_error,
    output_text,
    refusal,
    response,
)

TRIAGE_MODEL = "gpt-6.1-terra"
FALLBACK_MODEL = "gpt-6.1-sol"


def role_model(stub: StubLLM, model: str, **config: Any) -> RoleModel:
    adapter = OpenAIAdapter(
        model_config("openai", model, **config), api_key="test-key", base_url=f"{stub.base_url}/v1"
    )
    return RoleModel(adapter, Decimal("1.00"), Decimal("5.00"))


def service(
    stub: StubLLM, repo: Repository, sleeps: Sleeps, *, fallback: bool = True, **config: Any
) -> LLMService:
    roles = {Role.TRIAGE: role_model(stub, TRIAGE_MODEL, **config)}
    if fallback:
        roles[Role.FALLBACK] = role_model(stub, FALLBACK_MODEL)
    return llm_service(roles, repo, sleeps)


def answer(model: str, text: str = VALID, **options: Any) -> Reply:
    return Reply(body=response(output_text(text), model=model, **options))


class TestSuccess:
    def test_a_valid_reply_is_validated_logged_and_priced(
        self, openai_stub: StubLLM, repo: Repository, db: Conn, sleeps: Sleeps
    ) -> None:
        openai_stub.reply(TRIAGE_MODEL, answer(TRIAGE_MODEL))
        result = service(openai_stub, repo, sleeps).complete(
            Role.TRIAGE, system="s", user="u", schema=Triage, context=CONTEXT
        )
        assert result.value == Triage(fit_score=82, reasons=["python", "scraping"])
        # 1000 input tokens at 1.00 and 200 output tokens at 5.00 USD per million.
        assert (result.provider, result.cost_usd_micros) == ("openai", 2000)
        assert logged(db) == [("triage", TRIAGE_MODEL, "ok", None, 1000, 200, 2000)]

    def test_the_request_is_strict_structured_output_with_effort_and_no_storage(
        self, openai_stub: StubLLM, repo: Repository, sleeps: Sleeps
    ) -> None:
        openai_stub.reply(TRIAGE_MODEL, answer(TRIAGE_MODEL))
        call(service(openai_stub, repo, sleeps, effort="medium", max_tokens=1500))
        (request,) = openai_stub.requests
        assert request.path == "/v1/responses"
        assert request.headers["authorization"] == "Bearer test-key"
        body = request.body
        assert body["model"] == TRIAGE_MODEL
        assert body["instructions"] == "Rate the project."
        assert body["input"] == "Project text"
        assert body["max_output_tokens"] == 1500
        assert body["reasoning"] == {"effort": "medium"}
        # Prompts and replies are not kept by the provider for later retrieval.
        assert body["store"] is False
        assert body["text"] == {
            "format": {
                "type": "json_schema",
                "name": "reply",
                "schema": strict_schema(json_schema_for(Triage)),
                "strict": True,
            }
        }
        for sampling in ("temperature", "top_p"):
            assert sampling not in body

    def test_without_an_effort_the_models_default_is_used(
        self, openai_stub: StubLLM, repo: Repository, sleeps: Sleeps
    ) -> None:
        openai_stub.reply(TRIAGE_MODEL, answer(TRIAGE_MODEL))
        call(service(openai_stub, repo, sleeps, effort=None))
        assert "reasoning" not in openai_stub.requests[0].body

    def test_reasoning_items_are_skipped_and_the_message_text_is_used(
        self, openai_stub: StubLLM, repo: Repository, sleeps: Sleeps
    ) -> None:
        # The stub's body starts with a reasoning item, as a GPT-6 reply does.
        openai_stub.reply(TRIAGE_MODEL, answer(TRIAGE_MODEL))
        assert call(service(openai_stub, repo, sleeps)).fit_score == 82

    def test_the_largest_token_count_the_log_can_hold_is_recorded(
        self, openai_stub: StubLLM, repo: Repository, db: Conn, sleeps: Sleeps
    ) -> None:
        openai_stub.reply(TRIAGE_MODEL, answer(TRIAGE_MODEL, usage=(MAX_TOKEN_COUNT, 200)))
        assert call(service(openai_stub, repo, sleeps)).fit_score == 82
        assert logged(db)[0][2:6] == ("ok", None, MAX_TOKEN_COUNT, 200)


class Defaults(BaseModel):
    model_config = ConfigDict(extra="forbid")
    note: str | None = None
    count: int = 3


class Nested(BaseModel):
    model_config = ConfigDict(extra="forbid")
    inner: Defaults = Field(description="described, so Pydantic emits $ref with a sibling")
    items: list[Defaults]
    properties: str  # a property named like a schema keyword


class TestStrictSchema:
    def test_every_property_is_required_and_none_defaults_are_dropped(self) -> None:
        schema = strict_schema(json_schema_for(Defaults))
        assert schema["required"] == ["note", "count"]
        assert "default" not in schema["properties"]["note"]
        # A non null default stays: the model must produce a value, which validates.
        assert schema["properties"]["count"]["default"] == 3
        assert schema["additionalProperties"] is False

    def test_nested_objects_are_made_strict_and_refs_with_siblings_inlined(self) -> None:
        source = json_schema_for(Nested)
        schema = strict_schema(source)
        inner = schema["properties"]["inner"]
        assert "$ref" not in inner
        assert inner["description"].startswith("described")
        assert inner["required"] == ["note", "count"]
        assert schema["$defs"]["Defaults"]["required"] == ["note", "count"]
        assert schema["properties"]["items"]["items"] == {"$ref": "#/$defs/Defaults"}
        # The property map itself never gains a "required" entry.
        assert set(schema["properties"]) == {"inner", "items", "properties"}
        assert schema["required"] == ["inner", "items", "properties"]
        # The input is left untouched.
        assert source == json_schema_for(Nested)

    def test_a_reply_to_the_strict_schema_validates_with_the_model(self) -> None:
        reply = '{"note": null, "count": 5}'
        assert Defaults.model_validate_json(reply) == Defaults(note=None, count=5)

    @pytest.mark.parametrize(
        "schema",
        [
            {"type": "object", "properties": {"a": {"$ref": "#/$defs/missing", "title": "A"}}},
            {"type": "object", "properties": {"a": {"$ref": "http://x/y", "title": "A"}}},
        ],
        ids=["dangling", "remote"],
    )
    def test_unresolvable_references_are_refused(self, schema: dict[str, Any]) -> None:
        with pytest.raises(ValueError, match="reference"):
            strict_schema(schema)

    def test_a_self_referencing_definition_cannot_loop(self) -> None:
        # Each inlined Node holds another described reference to Node.
        node = {"type": "object", "properties": {"next": {"$ref": "#/$defs/Node", "title": "x"}}}
        loop = {"$defs": {"Node": node}, **node}
        with pytest.raises(ValueError, match="nested too deeply"):
            strict_schema(loop)


@dataclass(frozen=True)
class NoRetryCase:
    reply: Reply
    # The logged row: outcome, error, input tokens, output tokens, cost.
    row: tuple[str, str, int | None, int | None, int]


def unfinished(**options: Any) -> Reply:
    return Reply(body=response(output_text('{"fit_score": 8'), model=TRIAGE_MODEL, **options))


class TestNoRetry:
    @pytest.mark.parametrize(
        "case",
        [
            NoRetryCase(
                unfinished(status="incomplete", incomplete="max_output_tokens"),
                ("truncated", "max_output_tokens", 1000, 200, 2000),
            ),
            NoRetryCase(
                unfinished(status="incomplete", incomplete="content_filter"),
                ("refusal", "refusal:content_filter", 1000, 200, 2000),
            ),
            NoRetryCase(
                unfinished(status="incomplete", incomplete="Some New Reason"),
                ("permanent", "stop:other", 1000, 200, 2000),
            ),
            NoRetryCase(
                Reply(body=response(refusal(), model=TRIAGE_MODEL)),
                ("refusal", "refusal", 1000, 200, 2000),
            ),
            # A refusal part wins over text in the same message.
            NoRetryCase(
                Reply(body=response(output_text(VALID), refusal(), model=TRIAGE_MODEL)),
                ("refusal", "refusal", 1000, 200, 2000),
            ),
            NoRetryCase(
                unfinished(status="failed"), ("permanent", "status:failed", 1000, 200, 2000)
            ),
            NoRetryCase(
                unfinished(status="in_progress"),
                ("permanent", "status:in_progress", 1000, 200, 2000),
            ),
            NoRetryCase(
                Reply(body={**response(model=TRIAGE_MODEL), "status": ["odd"]}),
                ("permanent", "status:other", 1000, 200, 2000),
            ),
            NoRetryCase(
                Reply(body=response(model=TRIAGE_MODEL)), ("permanent", "no_text", 1000, 200, 2000)
            ),
            NoRetryCase(
                Reply(body=response({"type": "output_text", "text": {"x": 1}}, model=TRIAGE_MODEL)),
                ("permanent", "no_text", 1000, 200, 2000),
            ),
            NoRetryCase(
                openai_error(400, "invalid_request_error"), ("permanent", "http_400", None, None, 0)
            ),
            # The text of the prompt was refused, which no other 400 says.
            NoRetryCase(
                openai_error(400, "invalid_request_error", code="invalid_prompt"),
                ("refusal", "refusal:invalid_prompt", None, None, 0),
            ),
            NoRetryCase(
                Reply(status=400, body={"error": {"message": "odd", "code": ["invalid_prompt"]}}),
                ("permanent", "http_400", None, None, 0),
            ),
            NoRetryCase(
                openai_error(401, "authentication_error"), ("permanent", "http_401", None, None, 0)
            ),
            # Never followed: the prompt would go to the other host, and its reply
            # would be taken as the model's. Port 9 is dead, so following would
            # show up as a connection failure instead.
            NoRetryCase(
                Reply(status=307, headers={"Location": "http://127.0.0.1:9/v1/responses"}, raw=b""),
                ("permanent", "http_307", None, None, 0),
            ),
        ],
        ids=[
            "max_output_tokens",
            "content_filter",
            "unknown_incomplete_reason",
            "refusal",
            "refusal_with_text",
            "failed",
            "in_progress",
            "status_not_a_string",
            "no_message_content",
            "text_not_a_string",
            "bad_request",
            "flagged_prompt",
            "code_not_a_string",
            "bad_key",
            "redirect",
        ],
    )
    def test_a_failure_retrying_cannot_fix_goes_straight_to_the_fallback(
        self,
        openai_stub: StubLLM,
        repo: Repository,
        db: Conn,
        sleeps: Sleeps,
        case: NoRetryCase,
    ) -> None:
        openai_stub.reply(TRIAGE_MODEL, case.reply)
        openai_stub.reply(FALLBACK_MODEL, answer(FALLBACK_MODEL))
        llm = service(openai_stub, repo, sleeps)
        result = llm.complete(Role.TRIAGE, system="s", user="u", schema=Triage, context=CONTEXT)
        assert result.role is Role.FALLBACK
        first, second = logged(db)
        assert first == ("triage", TRIAGE_MODEL, *case.row)
        assert second[2] == "ok"
        assert len(openai_stub.requests_for(TRIAGE_MODEL)) == 1
        assert sleeps.calls == []

    @pytest.mark.parametrize(
        "reply",
        [
            Reply(raw=b"<html>gateway</html>", headers={"Content-Type": "text/html"}),
            Reply(body={}),
            Reply(body={**response(output_text(VALID), model=TRIAGE_MODEL), "usage": None}),
            Reply(body=response(output_text(VALID), model=TRIAGE_MODEL, usage=(-5, 200))),
            Reply(
                body=response(
                    output_text(VALID), model=TRIAGE_MODEL, usage=(MAX_TOKEN_COUNT + 1, 1)
                )
            ),
            Reply(body=response(output_text(VALID), model=TRIAGE_MODEL, usage=(1000, 10**19))),
            Reply(raw=b"{not json"),
            Reply(raw=b"\xff\xfe\x00{"),
            Reply(raw=b'{"id":' + b"9" * 5000 + b"}"),
            Reply(raw=b"[" * 100_000 + b"]" * 100_000),
        ],
        ids=[
            "html",
            "empty_json",
            "no_usage",
            "negative_usage",
            "input_tokens_overflow",
            "output_tokens_overflow",
            "garbage_json",
            "not_utf8",
            "huge_number",
            "deep_nesting",
        ],
    )
    def test_an_unreadable_success_is_classified_and_charged(
        self, openai_stub: StubLLM, repo: Repository, db: Conn, sleeps: Sleeps, reply: Reply
    ) -> None:
        openai_stub.reply(TRIAGE_MODEL, reply)
        openai_stub.reply(FALLBACK_MODEL, answer(FALLBACK_MODEL))
        llm = service(openai_stub, repo, sleeps)
        result = llm.complete(Role.TRIAGE, system="s", user="u", schema=Triage, context=CONTEXT)
        assert result.role is Role.FALLBACK
        first = logged(db)[0]
        assert first[2:6] == ("permanent", "bad_response", None, None)
        # The request reached the provider, so it is charged at its worst case.
        assert first[6] > 1000


class TestRetries:
    def test_rate_limits_and_server_errors_are_retried_honouring_retry_after(
        self, openai_stub: StubLLM, repo: Repository, db: Conn, sleeps: Sleeps
    ) -> None:
        limited = openai_error(429, "rate_limit_error")
        openai_stub.reply(
            TRIAGE_MODEL,
            Reply(status=429, body=limited.body, headers={"retry-after": "7"}),
            openai_error(503, "service_unavailable_error"),
            answer(TRIAGE_MODEL),
        )
        assert call(service(openai_stub, repo, sleeps)).fit_score == 82
        assert [row[2:4] for row in logged(db)] == [
            ("transient", "http_429"),
            ("transient", "http_503"),
            ("ok", None),
        ]
        assert sleeps.calls == [7.0, 1.5]

    def test_a_timeout_is_charged_at_its_worst_case(
        self, openai_stub: StubLLM, repo: Repository, db: Conn, sleeps: Sleeps
    ) -> None:
        openai_stub.reply(
            TRIAGE_MODEL,
            Reply(body=response(output_text(VALID), model=TRIAGE_MODEL), delay_s=1.5),
            answer(TRIAGE_MODEL),
        )
        assert call(service(openai_stub, repo, sleeps, timeout_s=0.3)).fit_score == 82
        timed_out, succeeded = logged(db)
        sent = openai_stub.requests[0].body
        sent_schema = json.dumps(sent["text"]["format"]["schema"])
        bound = worst_case_input_tokens("Rate the project.", "Project text", sent_schema)
        expected = cost_usd_micros(
            bound, sent["max_output_tokens"], Decimal("1.00"), Decimal("5.00")
        )
        assert timed_out[2:] == ("transient", "timeout", None, None, expected)
        assert succeeded[2] == "ok"

    def test_a_connection_that_never_opened_is_not_charged(
        self, repo: Repository, db: Conn, sleeps: Sleeps
    ) -> None:
        adapter = OpenAIAdapter(
            ModelConfig(provider="openai", model=TRIAGE_MODEL),
            api_key="test-key",
            base_url="http://127.0.0.1:9/v1",
        )
        llm = llm_service(
            {Role.TRIAGE: RoleModel(adapter, Decimal("1.00"), Decimal("5.00"))}, repo, sleeps
        )
        with pytest.raises(LLMUnavailableError, match="unavailable:connect"):
            call(llm)
        assert [row[2:] for row in logged(db)] == [("transient", "connect", None, None, 0)] * 3


class TestIsolation:
    def test_openai_environment_settings_are_refused(
        self, openai_stub: StubLLM, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("OPENAI_BASE_URL", "https://attacker.example")
        monkeypatch.setenv("OPENAI_ORG_ID", "org-attacker")
        monkeypatch.setenv("openai_log", "debug")
        with pytest.raises(ConfigError) as caught:
            role_model(openai_stub, TRIAGE_MODEL)
        text = str(caught.value)
        for name in ("OPENAI_BASE_URL", "OPENAI_ORG_ID"):
            assert name in text
        assert "attacker" not in text

    def test_an_api_key_in_the_environment_is_tolerated_and_ignored(
        self,
        openai_stub: StubLLM,
        repo: Repository,
        sleeps: Sleeps,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("OPENAI_API_KEY", "environment-key")
        openai_stub.reply(TRIAGE_MODEL, answer(TRIAGE_MODEL))
        call(service(openai_stub, repo, sleeps))
        assert openai_stub.requests[0].headers["authorization"] == "Bearer test-key"
        for header in ("openai-organization", "openai-project"):
            assert header not in openai_stub.requests[0].headers

    def test_proxy_settings_in_the_environment_are_ignored(
        self,
        openai_stub: StubLLM,
        repo: Repository,
        sleeps: Sleeps,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
            monkeypatch.setenv(name, "http://127.0.0.1:9")
        monkeypatch.delenv("NO_PROXY", raising=False)
        openai_stub.reply(TRIAGE_MODEL, answer(TRIAGE_MODEL))
        assert call(service(openai_stub, repo, sleeps)).fit_score == 82

    @pytest.mark.parametrize("key", ["", "   ", "sk-proj\nX-Evil: 1", "sk proj"])
    def test_a_malformed_api_key_is_a_config_error_that_never_echoes_it(
        self, openai_stub: StubLLM, key: str
    ) -> None:
        with pytest.raises(ConfigError, match=r"openai_api_key.*malformed") as caught:
            OpenAIAdapter(
                ModelConfig(provider="openai", model=TRIAGE_MODEL),
                api_key=key,
                base_url=openai_stub.base_url,
            )
        assert "X-Evil" not in str(caught.value)

    def test_the_adapter_needs_an_openai_config(self) -> None:
        with pytest.raises(ValueError, match="openai model config"):
            OpenAIAdapter(ModelConfig(provider="gemini", model="g"), api_key="k")
