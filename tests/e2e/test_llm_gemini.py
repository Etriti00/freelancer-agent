"""The Gemini adapter end to end: real HTTP to a stub, real call log in Postgres.

The adapter speaks the generateContent REST method directly, so this suite also
pins the wire format: the request body the adapter sends and every way a reply
can come back.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import pytest

from freelancer_agent.config import ConfigError, ModelConfig
from freelancer_agent.llm import gemini_adapter
from freelancer_agent.llm.gemini_adapter import GeminiAdapter
from freelancer_agent.llm.policy import cost_usd_micros, json_schema_for, worst_case_input_tokens
from freelancer_agent.llm.service import LLMService, RoleModel
from freelancer_agent.llm.types import MAX_TOKEN_COUNT, LLMUnavailableError, Role, TransientLLMError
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
from tests.fixtures.llm_stub import Reply, StubLLM, gemini_error, generation

TRIAGE_MODEL = "gemini-3.8-flash"
FALLBACK_MODEL = "gemini-3.5-flash-lite"
PATH = f"/v1beta/models/{TRIAGE_MODEL}:generateContent"


def role_model(stub: StubLLM, model: str, **config: Any) -> RoleModel:
    adapter = GeminiAdapter(
        model_config("gemini", model, **config), api_key="test-key", base_url=stub.base_url
    )
    return RoleModel(adapter, Decimal("1.50"), Decimal("7.50"))


def service(
    stub: StubLLM, repo: Repository, sleeps: Sleeps, *, fallback: bool = True, **config: Any
) -> LLMService:
    roles = {Role.TRIAGE: role_model(stub, TRIAGE_MODEL, **config)}
    if fallback:
        roles[Role.FALLBACK] = role_model(stub, FALLBACK_MODEL)
    return llm_service(roles, repo, sleeps)


def text(value: str, **extra: Any) -> dict[str, Any]:
    return {"text": value, **extra}


def answer(*parts: dict[str, Any], **options: Any) -> Reply:
    return Reply(body=generation(*(parts or (text(VALID),)), **options))


class TestSuccess:
    def test_a_valid_reply_is_validated_logged_and_priced_with_thinking_as_output(
        self, gemini_stub: StubLLM, repo: Repository, db: Conn, sleeps: Sleeps
    ) -> None:
        gemini_stub.reply(TRIAGE_MODEL, answer(usage=(1000, 150, 50)))
        result = service(gemini_stub, repo, sleeps).complete(
            Role.TRIAGE, system="s", user="u", schema=Triage, context=CONTEXT
        )
        assert result.value == Triage(fit_score=82, reasons=["python", "scraping"])
        # Thinking is billed as output: 1000 in at 1.50, 150 + 50 out at 7.50.
        assert (result.provider, result.cost_usd_micros) == ("gemini", 3000)
        assert logged(db) == [("triage", TRIAGE_MODEL, "ok", None, 1000, 200, 3000)]

    def test_the_request_matches_the_generate_content_format(
        self, gemini_stub: StubLLM, repo: Repository, sleeps: Sleeps
    ) -> None:
        gemini_stub.reply(TRIAGE_MODEL, answer())
        call(service(gemini_stub, repo, sleeps, effort="medium", max_tokens=1500))
        (request,) = gemini_stub.requests
        assert request.path == PATH
        assert request.headers["x-goog-api-key"] == "test-key"
        # The key travels only in the header, never in the URL.
        assert "key=" not in request.path
        assert request.body == {
            "systemInstruction": {"parts": [{"text": "Rate the project."}]},
            "contents": [{"role": "user", "parts": [{"text": "Project text"}]}],
            "generationConfig": {
                "responseMimeType": "application/json",
                "responseJsonSchema": json_schema_for(Triage),
                "maxOutputTokens": 1500,
                "thinkingConfig": {"thinkingLevel": "MEDIUM"},
            },
            "store": False,
        }

    def test_without_an_effort_no_thinking_level_is_sent(
        self, gemini_stub: StubLLM, repo: Repository, sleeps: Sleeps
    ) -> None:
        gemini_stub.reply(TRIAGE_MODEL, answer())
        call(service(gemini_stub, repo, sleeps, effort=None))
        assert "thinkingConfig" not in gemini_stub.requests[0].body["generationConfig"]

    def test_thought_parts_are_skipped_and_text_parts_joined(
        self, gemini_stub: StubLLM, repo: Repository, sleeps: Sleeps
    ) -> None:
        gemini_stub.reply(
            TRIAGE_MODEL,
            answer(
                text('{"fit_score": 1, "reasons": []}', thought=True),
                {"thoughtSignature": "c2lnbmF0dXJl"},
                text('{"fit_score": 82, '),
                text('"reasons": ["python", "scraping"]}', thoughtSignature="c2ln"),
            ),
        )
        assert call(service(gemini_stub, repo, sleeps)).fit_score == 82

    def test_missing_reply_and_thought_counts_mean_zero(
        self, gemini_stub: StubLLM, repo: Repository, db: Conn, sleeps: Sleeps
    ) -> None:
        body = generation(text(VALID))
        body["usageMetadata"] = {"promptTokenCount": 1000}
        gemini_stub.reply(TRIAGE_MODEL, Reply(body=body))
        call(service(gemini_stub, repo, sleeps))
        assert logged(db)[0][4:6] == (1000, 0)

    def test_the_largest_token_count_the_log_can_hold_is_recorded(
        self, gemini_stub: StubLLM, repo: Repository, db: Conn, sleeps: Sleeps
    ) -> None:
        gemini_stub.reply(TRIAGE_MODEL, answer(usage=(MAX_TOKEN_COUNT, MAX_TOKEN_COUNT - 5, 5)))
        call(service(gemini_stub, repo, sleeps))
        assert logged(db)[0][2:6] == ("ok", None, MAX_TOKEN_COUNT, MAX_TOKEN_COUNT)


@dataclass(frozen=True)
class NoRetryCase:
    reply: Reply
    # The logged row: outcome, error, input tokens, output tokens, cost.
    row: tuple[str, str, int | None, int | None, int]


PRICED = (1000, 200, 3000)


class TestNoRetry:
    @pytest.mark.parametrize(
        "case",
        [
            NoRetryCase(
                answer(text('{"fit_score": 8'), finish="MAX_TOKENS"),
                ("truncated", "max_tokens", *PRICED),
            ),
            NoRetryCase(answer(finish="SAFETY"), ("refusal", "refusal:safety", *PRICED)),
            NoRetryCase(
                answer(finish="PROHIBITED_CONTENT"),
                ("refusal", "refusal:prohibited_content", *PRICED),
            ),
            NoRetryCase(answer(finish="RECITATION"), ("refusal", "refusal:recitation", *PRICED)),
            NoRetryCase(
                Reply(
                    body={
                        **generation(),
                        "candidates": [],
                        "promptFeedback": {"blockReason": "SAFETY"},
                    }
                ),
                ("refusal", "refusal:safety", *PRICED),
            ),
            NoRetryCase(
                Reply(
                    body={
                        **generation(),
                        "candidates": [],
                        "promptFeedback": {"blockReason": "A B"},
                    }
                ),
                ("refusal", "refusal:other", *PRICED),
            ),
            NoRetryCase(
                answer(finish="MALFORMED_RESPONSE"),
                ("permanent", "stop:malformed_response", *PRICED),
            ),
            NoRetryCase(answer(finish="Not A Code"), ("permanent", "stop:other", *PRICED)),
            NoRetryCase(answer(finish=None), ("permanent", "stop:other", *PRICED)),
            NoRetryCase(
                Reply(body={**generation(), "candidates": []}), ("permanent", "no_text", *PRICED)
            ),
            NoRetryCase(answer(text("", thought=True)), ("permanent", "no_text", *PRICED)),
            NoRetryCase(
                Reply(body={**generation(), "candidates": [{"finishReason": "STOP"}]}),
                ("permanent", "no_text", *PRICED),
            ),
            NoRetryCase(
                gemini_error(400, "INVALID_ARGUMENT"), ("permanent", "http_400", None, None, 0)
            ),
            NoRetryCase(
                gemini_error(402, "RESOURCE_EXHAUSTED"), ("permanent", "http_402", None, None, 0)
            ),
            NoRetryCase(
                gemini_error(403, "PERMISSION_DENIED"), ("permanent", "http_403", None, None, 0)
            ),
            # A redirect is never followed: the key header would go to the new host.
            NoRetryCase(
                Reply(status=302, headers={"Location": "https://attacker.example/"}, raw=b""),
                ("permanent", "http_302", None, None, 0),
            ),
            # Only 200 is a reply: any other success code carries no generation.
            NoRetryCase(Reply(status=204, raw=b""), ("permanent", "http_204", None, None, 0)),
        ],
        ids=[
            "max_tokens",
            "safety",
            "prohibited_content",
            "recitation",
            "blocked_prompt",
            "blocked_prompt_odd_reason",
            "malformed_response",
            "free_text_reason",
            "no_reason",
            "no_candidates",
            "only_thoughts",
            "no_content",
            "bad_request",
            "prepay_depleted",
            "bad_key",
            "redirect",
            "no_content_status",
        ],
    )
    def test_a_failure_retrying_cannot_fix_goes_straight_to_the_fallback(
        self,
        gemini_stub: StubLLM,
        repo: Repository,
        db: Conn,
        sleeps: Sleeps,
        case: NoRetryCase,
    ) -> None:
        gemini_stub.reply(TRIAGE_MODEL, case.reply)
        gemini_stub.reply(FALLBACK_MODEL, answer())
        llm = service(gemini_stub, repo, sleeps)
        result = llm.complete(Role.TRIAGE, system="s", user="u", schema=Triage, context=CONTEXT)
        assert result.role is Role.FALLBACK
        first, second = logged(db)
        assert first == ("triage", TRIAGE_MODEL, *case.row)
        assert second[2] == "ok"
        assert len(gemini_stub.requests_for(TRIAGE_MODEL)) == 1
        assert sleeps.calls == []

    @pytest.mark.parametrize(
        "reply",
        [
            Reply(raw=b"<html>gateway</html>", headers={"Content-Type": "text/html"}),
            Reply(body={}),
            Reply(body={"candidates": generation(text(VALID))["candidates"]}),
            Reply(body={**generation(text(VALID)), "usageMetadata": {"promptTokenCount": "1000"}}),
            Reply(body={**generation(text(VALID)), "usageMetadata": {"promptTokenCount": -1}}),
            Reply(body={**generation(text(VALID)), "usageMetadata": {"promptTokenCount": 1.5}}),
            Reply(body=generation(text(VALID), usage=(MAX_TOKEN_COUNT + 1, 1, 0))),
            # Each count fits, but reply plus thinking does not.
            Reply(body=generation(text(VALID), usage=(1, MAX_TOKEN_COUNT, 1))),
            Reply(body=generation({"text": {"nested": 1}})),
            Reply(
                body={
                    **generation(),
                    "candidates": [{"content": {"parts": [text(VALID)]}, "finishReason": ["STOP"]}],
                }
            ),
            Reply(body=[generation(text(VALID))]),
            Reply(raw=b"{not json"),
            Reply(raw=b"\xff\xfe\x00{"),
            Reply(raw=b'{"usageMetadata": {"promptTokenCount": ' + b"9" * 5000 + b"}}"),
            Reply(raw=b"[" * 100_000 + b"]" * 100_000),
        ],
        ids=[
            "html",
            "empty_json",
            "no_usage",
            "count_as_text",
            "negative_count",
            "fractional_count",
            "input_overflow",
            "output_sum_overflow",
            "text_not_a_string",
            "finish_not_a_string",
            "array_body",
            "garbage_json",
            "not_utf8",
            "huge_number",
            "deep_nesting",
        ],
    )
    def test_an_unreadable_success_is_classified_and_charged(
        self, gemini_stub: StubLLM, repo: Repository, db: Conn, sleeps: Sleeps, reply: Reply
    ) -> None:
        gemini_stub.reply(TRIAGE_MODEL, reply)
        gemini_stub.reply(FALLBACK_MODEL, answer())
        llm = service(gemini_stub, repo, sleeps)
        result = llm.complete(Role.TRIAGE, system="s", user="u", schema=Triage, context=CONTEXT)
        assert result.role is Role.FALLBACK
        first = logged(db)[0]
        assert first[2:6] == ("permanent", "bad_response", None, None)
        # The request reached the provider, so it is charged at its worst case.
        assert first[6] > 1000

    def test_a_reply_larger_than_the_cap_is_not_read_past_it(
        self,
        gemini_stub: StubLLM,
        repo: Repository,
        db: Conn,
        sleeps: Sleeps,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(gemini_adapter, "MAX_RESPONSE_BYTES", 64)
        gemini_stub.reply(TRIAGE_MODEL, answer())
        with pytest.raises(LLMUnavailableError, match="bad_response"):
            call(service(gemini_stub, repo, sleeps, fallback=False))
        assert [row[2:4] for row in logged(db)] == [("permanent", "bad_response")]


class TestRetries:
    def test_rate_limits_and_server_errors_are_retried_honouring_retry_after(
        self, gemini_stub: StubLLM, repo: Repository, db: Conn, sleeps: Sleeps
    ) -> None:
        limited = gemini_error(429, "RESOURCE_EXHAUSTED")
        gemini_stub.reply(
            TRIAGE_MODEL,
            Reply(status=429, body=limited.body, headers={"Retry-After": "7"}),
            gemini_error(503, "UNAVAILABLE"),
            answer(),
        )
        assert call(service(gemini_stub, repo, sleeps)).fit_score == 82
        assert [row[2:4] for row in logged(db)] == [
            ("transient", "http_429"),
            ("transient", "http_503"),
            ("ok", None),
        ]
        assert sleeps.calls == [7.0, 1.5]

    def test_a_timeout_is_charged_at_its_worst_case(
        self, gemini_stub: StubLLM, repo: Repository, db: Conn, sleeps: Sleeps
    ) -> None:
        gemini_stub.reply(TRIAGE_MODEL, Reply(body=generation(text(VALID)), delay_s=1.5), answer())
        assert call(service(gemini_stub, repo, sleeps, timeout_s=0.3)).fit_score == 82
        timed_out, succeeded = logged(db)
        sent = gemini_stub.requests[0].body["generationConfig"]
        bound = worst_case_input_tokens(
            "Rate the project.", "Project text", json.dumps(sent["responseJsonSchema"])
        )
        expected = cost_usd_micros(bound, sent["maxOutputTokens"], Decimal("1.50"), Decimal("7.50"))
        assert timed_out[2:] == ("transient", "timeout", None, None, expected)
        assert succeeded[2] == "ok"

    def test_a_reply_trickling_past_the_overall_deadline_times_out(
        self, gemini_stub: StubLLM
    ) -> None:
        # Every read is quick, so only the overall deadline can stop this reply.
        gemini_stub.reply(TRIAGE_MODEL, Reply(body=generation(text(VALID)), chunk_delay_s=0.01))
        ticks = iter(range(1000))

        def clock() -> float:
            # Half the timeout passes per look: the deadline is set, the first
            # chunk is in time, the second is at the deadline, the third is late.
            return 30.0 * next(ticks)

        adapter = GeminiAdapter(
            ModelConfig(provider="gemini", model=TRIAGE_MODEL, timeout_s=60),
            api_key="test-key",
            base_url=gemini_stub.base_url,
            monotonic=clock,
        )
        with pytest.raises(TransientLLMError) as caught:
            adapter.complete(system="s", user="u", json_schema=json_schema_for(Triage))
        assert (caught.value.code, caught.value.maybe_billed) == ("timeout", True)

    def test_a_connection_that_never_opened_is_not_charged(
        self, repo: Repository, db: Conn, sleeps: Sleeps
    ) -> None:
        adapter = GeminiAdapter(
            ModelConfig(provider="gemini", model=TRIAGE_MODEL),
            api_key="test-key",
            base_url="http://127.0.0.1:9",
        )
        llm = llm_service(
            {Role.TRIAGE: RoleModel(adapter, Decimal("1.50"), Decimal("7.50"))}, repo, sleeps
        )
        with pytest.raises(LLMUnavailableError, match="unavailable:connect"):
            call(llm)
        assert [row[2:] for row in logged(db)] == [("transient", "connect", None, None, 0)] * 3


@pytest.fixture
def google_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Variables the google-genai SDK would act on; this adapter must not."""
    monkeypatch.setenv("GOOGLE_GEMINI_BASE_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("GOOGLE_GENAI_USE_VERTEXAI", "true")
    monkeypatch.setenv("GEMINI_API_KEY", "environment-key")
    monkeypatch.setenv("GOOGLE_API_KEY", "environment-key")
    monkeypatch.setenv("SSL_CERT_FILE", "/nonexistent/ca.pem")
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")
    monkeypatch.delenv("NO_PROXY", raising=False)


class TestIsolation:
    @pytest.mark.usefixtures("google_environment")
    def test_endpoint_key_and_proxy_variables_in_the_environment_are_ignored(
        self, gemini_stub: StubLLM, repo: Repository, sleeps: Sleeps
    ) -> None:
        gemini_stub.reply(TRIAGE_MODEL, answer())
        assert call(service(gemini_stub, repo, sleeps)).fit_score == 82
        assert gemini_stub.requests[0].headers["x-goog-api-key"] == "test-key"

    @pytest.mark.parametrize("key", ["", "   ", "AIza\nX-Evil: 1", "AIza key"])
    def test_a_malformed_api_key_is_a_config_error_that_never_echoes_it(
        self, gemini_stub: StubLLM, key: str
    ) -> None:
        with pytest.raises(ConfigError, match=r"gemini_api_key.*malformed") as caught:
            GeminiAdapter(
                ModelConfig(provider="gemini", model=TRIAGE_MODEL),
                api_key=key,
                base_url=gemini_stub.base_url,
            )
        assert "X-Evil" not in str(caught.value)

    def test_the_adapter_needs_a_gemini_config(self) -> None:
        with pytest.raises(ValueError, match="gemini model config"):
            GeminiAdapter(ModelConfig(provider="openai", model="o"), api_key="k")

    def test_an_error_reply_is_classified_without_its_body_reaching_the_error(
        self, gemini_stub: StubLLM, repo: Repository, sleeps: Sleeps
    ) -> None:
        gemini_stub.reply(
            TRIAGE_MODEL,
            Reply(
                status=400,
                body={"error": {"code": 400, "status": "INVALID_ARGUMENT", "message": "s3cr3t"}},
            ),
        )
        with pytest.raises(LLMUnavailableError) as caught:
            call(service(gemini_stub, repo, sleeps, fallback=False))
        assert caught.value.code == "unavailable:http_400"
        assert "s3cr3t" not in repr(caught.value)
        assert (caught.value.__cause__, caught.value.__context__) == (None, None)
