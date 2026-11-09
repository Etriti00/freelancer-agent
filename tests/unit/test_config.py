from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import pytest

from freelancer_agent.config import (
    ConfigError,
    SecretName,
    load_config,
    parse_config,
    require_secret,
)

REPO_CONFIG = Path(__file__).resolve().parents[2] / "config" / "config.yaml"


def _model(provider: str = "anthropic") -> dict[str, Any]:
    return {"provider": provider, "model": "m", "temperature": 0.0, "timeout_s": 30}


VALID: dict[str, Any] = {
    "timezone": "Europe/Belgrade",
    "active_hours": [{"start": "07:00", "end": "23:00"}],
    "discovery": {"skill_ids": [13]},
    "fit": {"triage_threshold": 55, "final_threshold": 70},
    "caps": {},
    "pricing": {"min_hourly_rate_usd": 25, "min_fixed_price_usd": 30},
    "llm": {
        "triage": _model(),
        "analyst": _model(),
        "generator": _model(),
        "critic": _model("gemini"),
    },
}


def _with(path: tuple[str, ...], value: object) -> dict[str, Any]:
    raw = copy.deepcopy(VALID)
    node = raw
    for key in path[:-1]:
        node = node[key]
    node[path[-1]] = value
    return raw


class FakeSource:
    def __init__(self, values: dict[str, str]) -> None:
        self.values = values

    def get(self, name: SecretName) -> str | None:
        return self.values.get(name)


def test_shipped_config_is_valid() -> None:
    config = load_config(REPO_CONFIG)
    assert config.api_base_url == "https://www.freelancer.com/api/"
    assert len(config.discovery.skill_ids) == 20
    assert config.caps.max_drafts_per_day <= 6, "never plan more drafts than the free bid limit"


def test_minimal_config_gets_bid_conserving_defaults() -> None:
    config = parse_config(VALID)
    assert config.caps.max_drafts_per_run == 2
    assert config.caps.max_drafts_per_day == 4
    assert config.caps.bids_kept_in_reserve == 1
    assert config.pricing.owner_below_floor == "refuse"


def test_sandbox_environment_switches_base_url() -> None:
    config = parse_config(_with(("environment",), "sandbox"))
    assert config.api_base_url == "https://www.freelancer-sandbox.com/api/"


@pytest.mark.parametrize(
    ("path", "value", "message"),
    [
        (("unexpected",), 1, "Extra inputs are not permitted"),
        (("timezone",), "Mars/Base", "unknown timezone"),
        (("active_hours",), [{"start": "23:00", "end": "07:00"}], "start must be before end"),
        (("active_hours",), [], "at least 1"),
        (("discovery", "skill_ids"), [], "at least 1"),
        (("fit", "final_threshold"), 40, "final_threshold must be at least"),
        (("fit", "triage_threshold"), 101, "less than or equal to 100"),
        (("caps", "max_drafts_per_run"), 9, "must not exceed max_drafts_per_day"),
        (("pricing", "min_fixed_price_usd"), 0, "greater than 0"),
        (("pricing", "owner_below_floor"), "allow", "'refuse' or 'confirm'"),
        (("llm", "critic"), _model("mistral"), "anthropic"),
    ],
)
def test_invalid_config_is_rejected(path: tuple[str, ...], value: object, message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        parse_config(_with(path, value))


def test_discovery_budget_range_must_be_ordered() -> None:
    raw = _with(("discovery",), {"skill_ids": [13], "min_budget_usd": 500, "max_budget_usd": 100})
    with pytest.raises(ConfigError, match="must not exceed max_budget_usd"):
        parse_config(raw)


def test_top_level_must_be_a_mapping() -> None:
    with pytest.raises(ConfigError, match="must be a mapping"):
        parse_config(["not", "a", "mapping"])


def test_missing_config_file_fails_loudly(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="cannot read config file"):
        load_config(tmp_path / "absent.yaml")


def test_malformed_yaml_fails_loudly(tmp_path: Path) -> None:
    bad = tmp_path / "bad.yaml"
    bad.write_text("timezone: [unclosed", encoding="utf-8")
    with pytest.raises(ConfigError, match="not valid YAML"):
        load_config(bad)


def test_secret_comes_from_first_source_that_has_it() -> None:
    env = FakeSource({})
    store = FakeSource({"freelancer_token": "from-store"})
    assert require_secret("freelancer_token", [env, store]).get_secret_value() == "from-store"


def test_environment_wins_over_credential_store() -> None:
    env = FakeSource({"freelancer_token": "from-env"})
    store = FakeSource({"freelancer_token": "from-store"})
    assert require_secret("freelancer_token", [env, store]).get_secret_value() == "from-env"


def test_missing_secret_names_the_fix() -> None:
    with pytest.raises(ConfigError, match="FA_TELEGRAM_BOT_TOKEN"):
        require_secret("telegram_bot_token", [FakeSource({})])


def test_secret_value_is_not_exposed_in_repr() -> None:
    secret = require_secret("freelancer_token", [FakeSource({"freelancer_token": "abc123"})])
    assert "abc123" not in repr(secret)
