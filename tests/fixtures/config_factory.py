"""Builds valid configs for tests, with targeted overrides."""

from __future__ import annotations

import copy
from typing import Any

from freelancer_agent.config import AppConfig, parse_config

OWN_SKILLS = (13, 9, 500)


def _model(provider: str = "anthropic") -> dict[str, Any]:
    # Anthropic models take effort; the other providers take temperature.
    tuning = {"effort": "low"} if provider == "anthropic" else {"temperature": 0.0}
    return {"provider": provider, "model": "m", "timeout_s": 30, **tuning}


BASE: dict[str, Any] = {
    "timezone": "Europe/Belgrade",
    "active_hours": [{"start": "07:00", "end": "23:00"}],
    "discovery": {
        "skill_ids": list(OWN_SKILLS),
        "languages": ["en"],
        "max_competing_bids": 40,
        "min_budget_usd": 20,
        "max_budget_usd": 600,
        "excluded_countries": ["XX"],
    },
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


def make_config(**sections: dict[str, Any]) -> AppConfig:
    """``make_config(pricing={"owner_below_floor": "confirm"})`` merges into BASE."""
    raw = copy.deepcopy(BASE)
    for name, values in sections.items():
        raw[name] = {**raw[name], **values}
    return parse_config(raw)
