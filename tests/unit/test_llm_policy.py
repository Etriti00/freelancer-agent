from __future__ import annotations

from decimal import Decimal

import pytest
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from freelancer_agent.config import ConfigError, LlmConfig, ModelConfig
from freelancer_agent.llm.policy import (
    BACKOFF_CAP_S,
    MAX_REPORTED_ERRORS,
    backoff_seconds,
    correction_message,
    cost_usd_micros,
    json_schema_for,
)
from freelancer_agent.llm.service import build_role_models
from freelancer_agent.llm.types import LlmCallRecord, LLMError, Role
from tests.fixtures.config_factory import make_config


class Inner(BaseModel):
    model_config = ConfigDict(extra="forbid")
    note: str


class Outer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    score: int = Field(ge=0, le=100)
    items: list[Inner]


class FakeSecrets:
    def __init__(self, **values: str) -> None:
        self._values = values

    def get(self, name: str) -> str | None:
        return self._values.get(name)


class TestJsonSchema:
    def test_every_object_is_closed(self) -> None:
        schema = json_schema_for(Outer)
        assert schema["additionalProperties"] is False
        assert schema["$defs"]["Inner"]["additionalProperties"] is False


class TestCorrection:
    def test_names_fields_and_error_types_but_never_the_rejected_values(self) -> None:
        with pytest.raises(ValidationError) as caught:
            Outer.model_validate_json('{"score": 999, "items": [{"note": 7}]}')
        message = correction_message("Original request", caught.value)
        assert message.startswith("Original request\n\nYour previous reply did not match")
        assert "- score: less_than_equal" in message
        assert "- items.0.note: string_type" in message
        assert "999" not in message
        assert "7" not in message.split("schema:")[1]

    def test_reports_a_bounded_number_of_errors(self) -> None:
        many = "[" + ",".join('{"note": 1}' for _ in range(50)) + "]"
        with pytest.raises(ValidationError) as caught:
            Outer.model_validate_json(f'{{"score": 1, "items": {many}}}')
        assert correction_message("u", caught.value).count("\n- ") == MAX_REPORTED_ERRORS


class TestCost:
    def test_is_exact_when_whole(self) -> None:
        assert cost_usd_micros(1000, 200, Decimal("0.10"), Decimal("0.50")) == 200

    def test_rounds_up_so_the_cap_is_never_undercounted(self) -> None:
        assert cost_usd_micros(1, 0, Decimal("0.10"), Decimal("0.50")) == 1
        assert cost_usd_micros(0, 0, Decimal("0.10"), Decimal("0.50")) == 0

    def test_refuses_negative_counts(self) -> None:
        with pytest.raises(ValueError, match="negative"):
            cost_usd_micros(-1, 0, Decimal(1), Decimal(1))


class TestBackoff:
    @pytest.mark.parametrize(
        ("attempt", "low", "high"), [(1, 0.5, 1.0), (2, 1.0, 2.0), (3, 2.0, 4.0)]
    )
    def test_grows_exponentially_between_half_and_all_of_the_delay(
        self, attempt: int, low: float, high: float
    ) -> None:
        assert backoff_seconds(attempt, 0.0) == low
        assert low <= backoff_seconds(attempt, 0.999) < high

    def test_is_capped(self) -> None:
        assert backoff_seconds(30, 0.999) < BACKOFF_CAP_S

    @pytest.mark.parametrize(("attempt", "jitter"), [(0, 0.5), (1, 1.0), (1, -0.1)])
    def test_refuses_impossible_inputs(self, attempt: int, jitter: float) -> None:
        with pytest.raises(ValueError, match=r"attempt|jitter"):
            backoff_seconds(attempt, jitter)


class TestCodesOnly:
    def test_errors_and_records_carry_codes_not_text(self) -> None:
        with pytest.raises(ValueError, match="short code"):
            LLMError("the model said: client secret")
        with pytest.raises(ValueError, match="short code"):
            LlmCallRecord(
                "t",
                None,
                None,
                Role.TRIAGE,
                "anthropic",
                "m",
                "v1",
                1,
                1,
                1,
                1,
                "ok",
                "Failing row contains (secret)",
            )


class TestModelConfig:
    def test_anthropic_models_refuse_temperature(self) -> None:
        with pytest.raises(ValidationError, match="use effort"):
            ModelConfig(provider="anthropic", model="m", temperature=0.2)

    def test_prices_come_in_pairs(self) -> None:
        with pytest.raises(ValidationError, match="neither"):
            ModelConfig(provider="anthropic", model="m", input_usd_per_mtok=Decimal(1))


def llm_config(**roles: dict[str, object]) -> LlmConfig:
    return make_config(llm=roles).llm


PRICED = {"input_usd_per_mtok": 1, "output_usd_per_mtok": 2}


class TestBuildRoleModels:
    def test_builds_only_the_requested_roles(self) -> None:
        llm = llm_config(triage={"provider": "anthropic", "model": "claude-haiku-5-5", **PRICED})
        # The critic is gemini (not available yet); it is not requested, so not needed.
        built = build_role_models(
            llm, [Role.TRIAGE, Role.FALLBACK], secrets=[FakeSecrets(anthropic_api_key="k")]
        )
        assert list(built) == [Role.TRIAGE]
        assert built[Role.TRIAGE].adapter.model == "claude-haiku-5-5"

    def test_a_role_needs_prices(self) -> None:
        with pytest.raises(ConfigError, match="needs prices"):
            build_role_models(
                llm_config(), [Role.TRIAGE], secrets=[FakeSecrets(anthropic_api_key="k")]
            )

    def test_other_providers_are_not_available_yet(self) -> None:
        llm = llm_config(critic={"provider": "gemini", "model": "g", **PRICED})
        with pytest.raises(ConfigError, match="not available yet"):
            build_role_models(llm, [Role.CRITIC], secrets=[FakeSecrets(anthropic_api_key="k")])

    def test_the_api_key_is_required(self) -> None:
        llm = llm_config(triage={"provider": "anthropic", "model": "m", **PRICED})
        with pytest.raises(ConfigError, match="anthropic_api_key"):
            build_role_models(llm, [Role.TRIAGE], secrets=[FakeSecrets()])
