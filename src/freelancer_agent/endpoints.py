"""Where the services are, for the jobs and for the tools on the owner's computer."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, fields
from typing import Final, cast

from freelancer_agent.config import ConfigError, Provider
from freelancer_agent.dispatch import API_BASE_URL as GITHUB_URL
from freelancer_agent.llm.service import BASE_URLS

_LOCAL_URL: Final = re.compile(r"http://127\.0\.0\.1:[0-9]{1,5}(/[a-z0-9/._-]*)?")


@dataclass(frozen=True, slots=True)
class Endpoints:
    """Where the services are. ``FA_LOCAL_ENDPOINTS`` replaces them in tests."""

    freelancer: str | None = None  # The one of the configured environment.
    telegram: str | None = None  # The one of the client.
    github: str = GITHUB_URL
    anthropic: str = BASE_URLS["anthropic"]
    openai: str = BASE_URLS["openai"]
    gemini: str = BASE_URLS["gemini"]

    @classmethod
    def read(cls, value: str | None) -> Endpoints:
        """``value`` is a JSON object; only this very machine may be named, so the
        setting can never send a credential anywhere."""
        if not value:
            return cls()
        problem = "FA_LOCAL_ENDPOINTS must map known services to http://127.0.0.1:<port>"
        try:
            given = json.loads(value)
        except ValueError:
            given = None
        if not isinstance(given, dict):
            raise ConfigError(problem)
        known = {one.name for one in fields(cls)}
        urls: dict[str, str] = {}
        for name, url in cast("dict[str, object]", given).items():
            if name not in known or not isinstance(url, str) or not _LOCAL_URL.fullmatch(url):
                raise ConfigError(problem)
            urls[name] = url
        return cls(**urls)

    @property
    def models(self) -> Mapping[Provider, str]:
        return {"anthropic": self.anthropic, "openai": self.openai, "gemini": self.gemini}
