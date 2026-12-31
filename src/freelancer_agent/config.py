"""Configuration loading.

Behaviour comes from a validated YAML file (extra keys rejected, values frozen).
Secrets never live in that file: they come from environment variables, with the
OS credential store (Windows Credential Manager via ``keyring``) as a local fallback.
"""

from __future__ import annotations

import os
import re
from collections.abc import Sequence
from datetime import time
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Literal, Protocol, Self
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import keyring
import keyring.errors
import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    Strict,
    ValidationError,
    field_validator,
    model_validator,
)

KEYRING_SERVICE = "freelancer-agent"
ENV_PREFIX = "FA_"

API_BASE_URLS: dict[str, str] = {
    "production": "https://www.freelancer.com/api/",
    "sandbox": "https://www.freelancer-sandbox.com/api/",
}

_HH_MM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")

# Money in USD: finite, non negative, cent precision.
UsdAmount = Annotated[Decimal, Field(ge=0, max_digits=10, decimal_places=2, allow_inf_nan=False)]
PositiveUsd = Annotated[Decimal, Field(gt=0, max_digits=10, decimal_places=2, allow_inf_nan=False)]
SkillId = Annotated[int, Strict(), Field(gt=0)]
# Strict numbers: YAML `true` must not become 1 and "1.2" must not become 1.2.
StrictCount = Annotated[int, Strict()]
StrictNumber = Annotated[float, Strict()]
LanguageCode = Annotated[str, Field(pattern=r"^[a-z]{2}$")]
CountryCode = Annotated[str, Field(pattern=r"^[A-Z]{2}$")]
CurrencyCode = Annotated[str, Field(pattern=r"^[A-Z]{3}$")]
# Seen on live projects on 2026-11-09; all use two minor digits, which the price
# policy assumes. Add a currency only if it also has two minor digits.
DEFAULT_CURRENCIES = ("USD", "EUR", "GBP", "AUD", "CAD", "NZD", "INR")


class ConfigError(Exception):
    """Raised when configuration or a required secret is missing or invalid."""


class _Strict(BaseModel):
    # hide_input_in_errors: a secret pasted into the YAML by mistake must not be
    # echoed back in error messages that end up in CI or MCP logs.
    model_config = ConfigDict(
        extra="forbid", frozen=True, hide_input_in_errors=True, str_strip_whitespace=True
    )


class ActiveWindow(_Strict):
    start: time
    end: time

    @field_validator("start", "end", mode="before")
    @classmethod
    def _quoted_hh_mm(cls, value: object) -> time:
        # Unquoted YAML times such as 10:00 load as base 60 integers (600), which
        # pydantic would silently read as seconds. Only quoted "HH:MM" is accepted.
        if not isinstance(value, str) or not _HH_MM.fullmatch(value):
            raise ValueError('use a quoted "HH:MM" string, for example "07:00"')
        return time.fromisoformat(value)

    @model_validator(mode="after")
    def _start_before_end(self) -> Self:
        if self.start >= self.end:
            raise ValueError("active window start must be before end")
        return self


class DiscoveryConfig(_Strict):
    skill_ids: tuple[SkillId, ...] = Field(min_length=1)
    languages: tuple[LanguageCode, ...] = ("en",)
    max_projects_fetched: StrictCount = Field(default=200, ge=1, le=1000)
    max_competing_bids: StrictCount = Field(default=40, ge=1)
    min_budget_usd: UsdAmount = Decimal(20)
    max_budget_usd: PositiveUsd = Decimal(600)
    excluded_countries: tuple[CountryCode, ...] = ()
    supported_currencies: tuple[CurrencyCode, ...] = Field(default=DEFAULT_CURRENCIES, min_length=1)

    @field_validator("skill_ids")
    @classmethod
    def _unique_skills(cls, value: tuple[int, ...]) -> tuple[int, ...]:
        if len(set(value)) != len(value):
            raise ValueError("skill_ids must not contain duplicates")
        return value

    @model_validator(mode="after")
    def _budget_range(self) -> Self:
        if self.min_budget_usd > self.max_budget_usd:
            raise ValueError("min_budget_usd must not exceed max_budget_usd")
        return self


class FitConfig(_Strict):
    final_threshold: StrictCount = Field(ge=0, le=100)
    # How many projects one run may send to the triage model.
    max_triage_per_run: StrictCount = Field(default=40, ge=1, le=200)


class CapsConfig(_Strict):
    """Bids are the scarce resource on a free plan, so drafting is capped tightly."""

    bid_allowance: StrictCount = Field(default=6, ge=1)
    max_drafts_per_run: StrictCount = Field(default=2, ge=1, le=10)
    max_drafts_per_day: StrictCount = Field(default=4, ge=1, le=50)
    bids_kept_in_reserve: StrictCount = Field(default=1, ge=0)
    draft_ttl_hours: StrictCount = Field(default=12, ge=1, le=168)
    daily_llm_budget_usd: PositiveUsd = Decimal(2)
    # So that one bad run leaves money for the others of the day.
    run_llm_budget_usd: PositiveUsd = Decimal("0.5")

    @model_validator(mode="after")
    def _caps_fit_the_plan(self) -> Self:
        if self.run_llm_budget_usd > self.daily_llm_budget_usd:
            raise ValueError("run_llm_budget_usd must not exceed daily_llm_budget_usd")
        if self.max_drafts_per_run > self.max_drafts_per_day:
            raise ValueError("max_drafts_per_run must not exceed max_drafts_per_day")
        if self.max_drafts_per_day + self.bids_kept_in_reserve > self.bid_allowance:
            raise ValueError(
                "max_drafts_per_day plus bids_kept_in_reserve must not exceed bid_allowance"
            )
        return self


class PricingConfig(_Strict):
    """Floors are in USD; projects in other currencies are converted with the API rate."""

    min_hourly_rate_usd: PositiveUsd
    min_fixed_price_usd: PositiveUsd
    max_over_budget_ratio: StrictNumber = Field(default=1.5, ge=1, le=10, allow_inf_nan=False)


# One printable line, no markup characters a model or a card could misread.
Fact = Annotated[
    str,
    Field(
        min_length=3,
        max_length=300,
        # C0 and C1 controls, DEL and the Unicode line and paragraph separators
        # all break a line; markup brackets could pose as prompt structure.
        pattern=r"^[^\x00-\x1f\x7f-\x9f\x{2028}\x{2029}<>{}\[\]]+$",
    ),
]
# An allowed portfolio link: an ASCII host and an optional path prefix, no scheme.
LinkSpec = Annotated[
    str, Field(pattern=r"^(?:[a-z0-9-]{1,63}\.)+[a-z]{2,24}(?:/[A-Za-z0-9._~-]{1,100}){0,5}$")
]


class ProfileConfig(_Strict):
    """What proposals may say about the developer (ADR 0005: claims outside these
    facts are flagged by the critic) and how they are signed."""

    signature: str = Field(pattern=r"^[A-Z][A-Za-z .'-]{0,39}$")
    allowed_facts: tuple[Fact, ...] = Field(min_length=1, max_length=20)
    # Links proposals may contain; none by default, so any link blocks a draft.
    allowed_links: tuple[LinkSpec, ...] = Field(default=(), max_length=5)

    @field_validator("allowed_links")
    @classmethod
    def _no_dot_segments(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        # A "." or ".." segment would let a prefix stand for another path.
        for spec in value:
            if any(segment in (".", "..") for segment in spec.split("/")[1:]):
                raise ValueError("an allowed link path may not contain . or .. segments")
        return value


Provider = Literal["anthropic", "openai", "gemini"]
# Conservative assumptions that keep max_tokens and timeout_s consistent: a
# reply starts within FIRST_TOKEN_ALLOWANCE_S and then streams at least
# MIN_OUTPUT_TOKENS_PER_S, so max_tokens <= (timeout_s - allowance) * rate.
MIN_OUTPUT_TOKENS_PER_S = 40
FIRST_TOKEN_ALLOWANCE_S = 10
Effort = Literal["low", "medium", "high", "xhigh", "max"]
# The effort levels each provider's current models document: Anthropic effort,
# OpenAI reasoning.effort (GPT-6.1 Sol), Gemini thinkingLevel (Gemini 3.8 Flash).
EFFORTS: dict[str, frozenset[str]] = {
    "anthropic": frozenset({"low", "medium", "high", "xhigh", "max"}),
    "openai": frozenset({"low", "medium", "high", "xhigh", "max"}),
    "gemini": frozenset({"low", "medium", "high"}),
}
# Provider list prices in USD per million tokens; they drive llm_calls costs and
# the daily spend cap, so they are copied from the provider's pricing page.
UsdPerMillionTokens = Annotated[
    Decimal, Field(gt=0, max_digits=8, decimal_places=4, allow_inf_nan=False)
]


class ModelConfig(_Strict):
    provider: Provider
    # A provider model id; Gemini puts it in the URL path, so it is kept to
    # characters that need no escaping there.
    model: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
    # Every provider's current models are tuned by effort, not sampling: Anthropic
    # rejects temperature (API version 2026-10-21), the GPT-6 models are reasoning
    # models, and Gemini 3.6 and newer ignore it. None uses the model's default.
    effort: Effort | None = None
    # Thinking counts against max_tokens, so it leaves room for both. A reply that
    # outruns the timeout is lost yet billed, so max_tokens must be producible
    # within timeout_s at MIN_OUTPUT_TOKENS_PER_S.
    max_tokens: StrictCount = Field(default=2000, ge=1024, le=64000)
    timeout_s: StrictNumber = Field(default=60, gt=0, le=300)
    input_usd_per_mtok: UsdPerMillionTokens | None = None
    output_usd_per_mtok: UsdPerMillionTokens | None = None

    @model_validator(mode="after")
    def _provider_rules(self) -> Self:
        if (self.input_usd_per_mtok is None) != (self.output_usd_per_mtok is None):
            raise ValueError("set both input_usd_per_mtok and output_usd_per_mtok, or neither")
        if self.effort is not None and self.effort not in EFFORTS[self.provider]:
            raise ValueError(
                f"{self.provider} models take effort "
                f"{', '.join(sorted(EFFORTS[self.provider]))}, not {self.effort}"
            )
        producible = (self.timeout_s - FIRST_TOKEN_ALLOWANCE_S) * MIN_OUTPUT_TOKENS_PER_S
        if self.max_tokens > producible:
            raise ValueError(
                f"max_tokens {self.max_tokens} cannot be produced within timeout_s "
                f"{self.timeout_s} (assumes {FIRST_TOKEN_ALLOWANCE_S} s to the first token, "
                f"then {MIN_OUTPUT_TOKENS_PER_S} output tokens per second)"
            )
        return self


class LlmConfig(_Strict):
    triage: ModelConfig
    analyst: ModelConfig
    generator: ModelConfig
    critic: ModelConfig
    fallback: ModelConfig | None = None


class AppConfig(_Strict):
    environment: Literal["production", "sandbox"] = "production"
    timezone: str
    active_hours: tuple[ActiveWindow, ...] = Field(min_length=1)
    discovery: DiscoveryConfig
    fit: FitConfig
    caps: CapsConfig
    pricing: PricingConfig
    profile: ProfileConfig
    llm: LlmConfig

    @model_validator(mode="after")
    def _known_timezone(self) -> Self:
        try:
            ZoneInfo(self.timezone)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"unknown timezone {self.timezone!r}") from exc
        return self

    @property
    def api_base_url(self) -> str:
        return API_BASE_URLS[self.environment]


def parse_config(raw: object, *, source: str = "<memory>") -> AppConfig:
    """Validate an already parsed mapping. Pure, so it is unit tested directly."""
    if not isinstance(raw, dict):
        raise ConfigError(f"config {source} must be a mapping at the top level")
    try:
        return AppConfig.model_validate(raw)
    except ValidationError as exc:
        raise ConfigError(f"invalid config {source}:\n{exc}") from exc


def load_config(path: Path) -> AppConfig:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"cannot read config file {path}") from exc
    try:
        raw: object = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ConfigError(f"config file {path} is not valid YAML") from exc
    return parse_config(raw, source=str(path))


SecretName = Literal[
    "freelancer_token",
    "telegram_bot_token",
    "anthropic_api_key",
    "openai_api_key",
    "gemini_api_key",
    "database_url",
    # Starts submit runs (Actions: the job's own GITHUB_TOKEN).
    "github_token",
    # The dead man switch: whoever knows it can fake a healthy agent.
    "heartbeat_url",
    # Migrations only; the running application never reads it.
    "database_owner_url",
]


def secret_env_var(name: SecretName) -> str:
    return ENV_PREFIX + name.upper()


class SecretSource(Protocol):
    def get(self, name: SecretName) -> str | None: ...


class EnvSecretSource:
    def get(self, name: SecretName) -> str | None:
        # GitHub Actions passes an unset secret as an empty string: treat it as missing.
        return os.environ.get(secret_env_var(name)) or None


class KeyringSecretSource:
    def get(self, name: SecretName) -> str | None:
        try:
            return keyring.get_password(KEYRING_SERVICE, name) or None
        except keyring.errors.NoKeyringError:
            # No credential store on this host (for example a CI runner): the
            # secret is simply not available from this source.
            return None
        except keyring.errors.KeyringError as exc:
            raise ConfigError(
                f"credential store failed while reading secret {name!r}; unlock it or set "
                f"{secret_env_var(name)} instead"
            ) from exc


DEFAULT_SECRET_SOURCES: tuple[SecretSource, ...] = (EnvSecretSource(), KeyringSecretSource())


def require_secret(
    name: SecretName, sources: Sequence[SecretSource] = DEFAULT_SECRET_SOURCES
) -> SecretStr:
    """Return the first value found across ``sources`` or fail with a fix it message."""
    for source in sources:
        value = source.get(name)
        if value is not None:
            return SecretStr(value)
    missing = f"missing secret {name!r}: set {secret_env_var(name)}"
    if name == "database_owner_url":  # It can approve bids, so no computer keeps it.
        raise ConfigError(f"{missing} for this one command, and store it nowhere")
    raise ConfigError(f"{missing} or store it with keyring under service {KEYRING_SERVICE!r}")
