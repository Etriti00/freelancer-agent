"""Configuration loading.

Behaviour comes from a validated YAML file (extra keys rejected, values frozen).
Secrets never live in that file: they come from environment variables, with the
OS credential store (Windows Credential Manager via ``keyring``) as a local fallback.
"""

from __future__ import annotations

import os
from collections.abc import Sequence
from datetime import time
from pathlib import Path
from typing import Literal, Protocol, Self
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import keyring
import keyring.errors
import yaml
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError, model_validator

KEYRING_SERVICE = "freelancer-agent"
ENV_PREFIX = "FA_"

API_BASE_URLS: dict[str, str] = {
    "production": "https://www.freelancer.com/api/",
    "sandbox": "https://www.freelancer-sandbox.com/api/",
}


class ConfigError(Exception):
    """Raised when configuration or a required secret is missing or invalid."""


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ActiveWindow(_Strict):
    start: time
    end: time

    @model_validator(mode="after")
    def _start_before_end(self) -> Self:
        if self.start >= self.end:
            raise ValueError("active window start must be before end")
        return self


class DiscoveryConfig(_Strict):
    skill_ids: tuple[int, ...] = Field(min_length=1)
    languages: tuple[str, ...] = ("en",)
    max_projects_fetched: int = Field(default=200, ge=1, le=1000)
    max_competing_bids: int = Field(default=40, ge=1)
    min_budget_usd: float = Field(default=20, ge=0)
    max_budget_usd: float = Field(default=600, gt=0)
    excluded_countries: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _budget_range(self) -> Self:
        if self.min_budget_usd > self.max_budget_usd:
            raise ValueError("min_budget_usd must not exceed max_budget_usd")
        return self


class FitConfig(_Strict):
    triage_threshold: int = Field(ge=0, le=100)
    final_threshold: int = Field(ge=0, le=100)

    @model_validator(mode="after")
    def _final_not_below_triage(self) -> Self:
        if self.final_threshold < self.triage_threshold:
            raise ValueError("final_threshold must be at least triage_threshold")
        return self


class CapsConfig(_Strict):
    """Bids are the scarce resource on a free plan, so drafting is capped tightly."""

    max_drafts_per_run: int = Field(default=2, ge=1, le=10)
    max_drafts_per_day: int = Field(default=4, ge=1, le=50)
    bids_kept_in_reserve: int = Field(default=1, ge=0)
    draft_ttl_hours: int = Field(default=12, ge=1, le=168)
    daily_llm_budget_usd: float = Field(default=2.0, gt=0)

    @model_validator(mode="after")
    def _run_cap_within_day_cap(self) -> Self:
        if self.max_drafts_per_run > self.max_drafts_per_day:
            raise ValueError("max_drafts_per_run must not exceed max_drafts_per_day")
        return self


class PricingConfig(_Strict):
    """Floors are in USD; projects in other currencies are converted with the API rate."""

    min_hourly_rate_usd: float = Field(gt=0)
    min_fixed_price_usd: float = Field(gt=0)
    max_over_budget_ratio: float = Field(default=1.5, ge=1)
    owner_below_floor: Literal["refuse", "confirm"] = "refuse"


Provider = Literal["anthropic", "openai", "gemini"]


class ModelConfig(_Strict):
    provider: Provider
    model: str = Field(min_length=1)
    temperature: float = Field(default=0.0, ge=0, le=2)
    timeout_s: float = Field(default=60, gt=0, le=300)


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
]


class SecretSource(Protocol):
    def get(self, name: SecretName) -> str | None: ...


class EnvSecretSource:
    def get(self, name: SecretName) -> str | None:
        return os.environ.get(ENV_PREFIX + name.upper()) or None


class KeyringSecretSource:
    def get(self, name: SecretName) -> str | None:
        try:
            return keyring.get_password(KEYRING_SERVICE, name) or None
        except keyring.errors.NoKeyringError:
            # No credential store on this host (for example a CI runner): the
            # secret is simply not available from this source.
            return None


DEFAULT_SECRET_SOURCES: tuple[SecretSource, ...] = (EnvSecretSource(), KeyringSecretSource())


def require_secret(
    name: SecretName, sources: Sequence[SecretSource] = DEFAULT_SECRET_SOURCES
) -> SecretStr:
    """Return the first value found across ``sources`` or fail with a fix it message."""
    for source in sources:
        value = source.get(name)
        if value is not None:
            return SecretStr(value)
    raise ConfigError(
        f"missing secret {name!r}: set {ENV_PREFIX}{name.upper()} or store it with "
        f"keyring under service {KEYRING_SERVICE!r}"
    )
