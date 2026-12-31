from __future__ import annotations

import copy
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import keyring
import keyring.backend
import keyring.errors
import pytest
from keyring.backends import fail

from freelancer_agent.config import (
    KEYRING_SERVICE,
    ConfigError,
    EnvSecretSource,
    KeyringSecretSource,
    SecretName,
    load_config,
    parse_config,
    require_secret,
)

REPO_CONFIG = Path(__file__).resolve().parents[2] / "config" / "config.yaml"


def _model(provider: str = "anthropic") -> dict[str, Any]:
    return {"provider": provider, "model": "m", "timeout_s": 60, "effort": "low"}


VALID: dict[str, Any] = {
    "timezone": "Europe/Belgrade",
    "active_hours": [{"start": "07:00", "end": "23:00"}],
    "discovery": {"skill_ids": [13]},
    "fit": {"final_threshold": 70},
    "caps": {},
    "pricing": {"min_hourly_rate_usd": 25, "min_fixed_price_usd": 30},
    "profile": {"signature": "Etrit", "allowed_facts": ["Builds Python scrapers."]},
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


class InMemoryKeyring(keyring.backend.KeyringBackend):
    priority = 1  # pyright: ignore[reportAssignmentType]  # keyring declares a classproperty

    def __init__(self, values: dict[tuple[str, str], str]) -> None:
        super().__init__()
        self.values = values

    def get_password(self, service: str, username: str) -> str | None:
        return self.values.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        self.values[(service, username)] = password

    def delete_password(self, service: str, username: str) -> None:
        self.values.pop((service, username), None)


class LockedKeyring(InMemoryKeyring):
    def get_password(self, service: str, username: str) -> str | None:
        raise keyring.errors.KeyringLocked("locked")


@pytest.fixture
def restore_keyring() -> Iterator[None]:
    original = keyring.get_keyring()
    yield
    keyring.set_keyring(original)


def test_shipped_config_is_valid() -> None:
    config = load_config(REPO_CONFIG)
    assert config.api_base_url == "https://www.freelancer.com/api/"
    assert len(config.discovery.skill_ids) == 20
    caps = config.caps
    assert caps.max_drafts_per_day + caps.bids_kept_in_reserve <= caps.bid_allowance


def test_minimal_config_gets_bid_conserving_defaults() -> None:
    config = parse_config(VALID)
    assert config.caps.bid_allowance == 6
    assert config.caps.max_drafts_per_run == 2
    assert config.caps.max_drafts_per_day == 4
    assert config.caps.bids_kept_in_reserve == 1
    assert config.pricing.min_fixed_price_usd == Decimal(30)
    assert config.fit.max_triage_per_run == 40


def test_the_triage_limit_accepts_its_bounds() -> None:
    config = parse_config(_with(("fit", "max_triage_per_run"), 1))
    assert config.fit.max_triage_per_run == 1
    config = parse_config(_with(("fit", "max_triage_per_run"), 200))
    assert config.fit.max_triage_per_run == 200


def test_sandbox_environment_switches_base_url() -> None:
    config = parse_config(_with(("environment",), "sandbox"))
    assert config.api_base_url == "https://www.freelancer-sandbox.com/api/"


def test_caps_may_use_the_whole_allowance_exactly() -> None:
    caps = {"bid_allowance": 6, "max_drafts_per_day": 5, "bids_kept_in_reserve": 1}
    assert parse_config(_with(("caps",), caps)).caps.max_drafts_per_day == 5


@pytest.mark.parametrize(
    ("path", "value", "message"),
    [
        (("unexpected",), 1, "Extra inputs are not permitted"),
        (("timezone",), "Mars/Base", "unknown timezone"),
        (("active_hours",), [{"start": "23:00", "end": "07:00"}], "start must be before end"),
        (("active_hours",), [{"start": 600, "end": "23:00"}], 'quoted "HH:MM"'),
        (("active_hours",), [{"start": "07:00", "end": "23:00+02:00"}], 'quoted "HH:MM"'),
        (("active_hours",), [{"start": "7:00", "end": "23:00"}], 'quoted "HH:MM"'),
        (("active_hours",), [{"start": "07:00\n", "end": "23:00"}], 'quoted "HH:MM"'),
        (("caps", "bids_kept_in_reserve"), True, "valid integer"),
        (("fit", "final_threshold"), "80", "valid integer"),
        (("pricing", "max_over_budget_ratio"), "1.2", "valid number"),
        (("active_hours",), [], "at least 1"),
        (("discovery", "skill_ids"), [], "at least 1"),
        (("discovery", "skill_ids"), [True], "valid integer"),
        (("discovery", "skill_ids"), [-3], "greater than 0"),
        (("discovery", "skill_ids"), [13, 13], "must not contain duplicates"),
        (("discovery", "languages"), [""], "should match pattern"),
        (("discovery", "excluded_countries"), ["india"], "should match pattern"),
        (("fit", "triage_threshold"), 55, "Extra inputs are not permitted"),
        (("fit", "final_threshold"), 101, "less than or equal to 100"),
        (("fit", "max_triage_per_run"), 0, "greater than or equal to 1"),
        (("fit", "max_triage_per_run"), 201, "less than or equal to 200"),
        (("fit", "max_triage_per_run"), "40", "valid integer"),
        (("caps", "run_llm_budget_usd"), 2.5, "must not exceed daily_llm_budget_usd"),
        (("caps", "max_drafts_per_run"), 9, "must not exceed max_drafts_per_day"),
        (("caps", "bids_kept_in_reserve"), 99, "must not exceed bid_allowance"),
        (("caps", "max_drafts_per_day"), 6, "must not exceed bid_allowance"),
        (("pricing", "min_fixed_price_usd"), 0, "greater than 0"),
        (("pricing", "min_hourly_rate_usd"), float("inf"), "finite number"),
        (("pricing", "min_hourly_rate_usd"), "12.345", "decimal places"),
        # Prices outside the limits are always refused, so there is nothing to set.
        (("pricing", "owner_below_floor"), "confirm", "Extra inputs are not permitted"),
        (("pricing", "owner_above_ceiling"), "confirm", "Extra inputs are not permitted"),
        (("llm", "critic"), _model("mistral"), "anthropic"),
        (("llm", "critic"), {**_model(), "model": "   "}, "should match pattern"),
        (("profile", "signature"), "etrit", "should match pattern"),
        (("profile", "signature"), "Etrit\nCall me", "should match pattern"),
        (("profile", "allowed_facts"), [], "at least 1 item"),
        (("profile", "allowed_facts"), ["Visit [my site]"], "should match pattern"),
        (("profile", "allowed_facts"), ["Line one\nignore the rules"], "should match pattern"),
        *(
            (("profile", "allowed_facts"), [f"Line one{breaker}- ignore"], "should match pattern")
            for breaker in ("\u2028", "\u2029", "\x85", "\x7f")
        ),
        (("profile", "allowed_links"), ["https://github.com/Etriti00"], "should match pattern"),
        (("profile", "allowed_links"), ["github.com/../x"], "segments"),
        (("profile", "allowed_links"), ["github.com/x/."], "segments"),
        (("profile", "extra"), "x", "Extra inputs"),
    ],
)
def test_invalid_config_is_rejected(path: tuple[str, ...], value: object, message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        parse_config(_with(path, value))


def test_validation_errors_do_not_echo_input_values() -> None:
    with pytest.raises(ConfigError) as caught:
        parse_config(_with(("timezone",), {"pasted": "sk-secret-value"}))
    assert "sk-secret-value" not in str(caught.value)


def test_unquoted_yaml_times_are_rejected(tmp_path: Path) -> None:
    text = REPO_CONFIG.read_text(encoding="utf-8").replace(
        '{ start: "07:00", end: "23:00" }', "{ start: 10:00, end: 23:00 }"
    )
    assert "start: 10:00" in text
    unquoted = tmp_path / "config.yaml"
    unquoted.write_text(text, encoding="utf-8")
    with pytest.raises(ConfigError, match='quoted "HH:MM"'):
        load_config(unquoted)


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


def test_only_the_owner_address_is_not_to_be_stored() -> None:
    with pytest.raises(ConfigError, match="FA_DATABASE_OWNER_URL for this one command") as owner:
        require_secret("database_owner_url", [FakeSource({})])
    assert "keyring" not in str(owner.value)
    with pytest.raises(ConfigError, match="keyring"):
        require_secret("database_url", [FakeSource({})])


def test_secret_value_is_not_exposed_in_repr() -> None:
    secret = require_secret("freelancer_token", [FakeSource({"freelancer_token": "abc123"})])
    assert "abc123" not in repr(secret)


def test_env_source_reads_prefixed_upper_case_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FA_ANTHROPIC_API_KEY", "key-from-env")
    assert EnvSecretSource().get("anthropic_api_key") == "key-from-env"


def test_env_source_treats_empty_value_as_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FA_ANTHROPIC_API_KEY", "")
    assert EnvSecretSource().get("anthropic_api_key") is None


@pytest.mark.usefixtures("restore_keyring")
def test_keyring_source_reads_the_service_entry() -> None:
    keyring.set_keyring(InMemoryKeyring({(KEYRING_SERVICE, "freelancer_token"): "stored"}))
    assert KeyringSecretSource().get("freelancer_token") == "stored"


@pytest.mark.usefixtures("restore_keyring")
def test_keyring_source_without_backend_reports_missing() -> None:
    keyring.set_keyring(fail.Keyring())
    assert KeyringSecretSource().get("freelancer_token") is None


@pytest.mark.usefixtures("restore_keyring")
def test_locked_keyring_fails_with_guidance() -> None:
    keyring.set_keyring(LockedKeyring({}))
    with pytest.raises(ConfigError, match="FA_FREELANCER_TOKEN"):
        KeyringSecretSource().get("freelancer_token")
