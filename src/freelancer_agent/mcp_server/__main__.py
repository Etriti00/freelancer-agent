"""``python -m freelancer_agent.mcp_server``: talks to Claude Code over stdin and stdout."""

from __future__ import annotations

import os
import sys
from collections.abc import Collection
from pathlib import Path

from freelancer_agent.config import AppConfig, ConfigError, load_config, require_secret
from freelancer_agent.dispatch import WorkflowDispatcher
from freelancer_agent.endpoints import Endpoints
from freelancer_agent.llm.service import LLMService, build_role_models
from freelancer_agent.llm.types import CallRecorder, Role
from freelancer_agent.mcp_server.analysing import MICROS
from freelancer_agent.mcp_server.tools import build_server
from freelancer_agent.store.connection import connection_string
from freelancer_agent.store.proposing import laptop_writer
from freelancer_agent.store.reading import laptop_reader


def endpoints() -> Endpoints:
    return Endpoints.read(os.environ.get("FA_LOCAL_ENDPOINTS"))


def github() -> WorkflowDispatcher:
    """Looked up at each call: without it the server still reads and stores drafts."""
    repository = os.environ.get("FA_GITHUB_REPOSITORY")
    if not repository:
        raise ConfigError("FA_GITHUB_REPOSITORY must name the repository as owner/name")
    url = endpoints().github
    return WorkflowDispatcher(repository, require_secret("github_token"), base_url=url)


def models(config: AppConfig, recorder: CallRecorder, roles: Collection[Role]) -> LLMService:
    """The models of the hourly run, within the budget of the day that both share."""
    used = [role for role in roles if getattr(config.llm, role.value) is not None]
    return LLMService(
        build_role_models(config.llm, used, base_urls=endpoints().models),
        recorder,
        daily_budget_usd_micros=int(config.caps.daily_llm_budget_usd * MICROS),
    )


def main() -> int:
    try:
        url = require_secret("database_url")
        connection_string(url.get_secret_value())  # A wrong one is told now, not at a call.
    except ConfigError as error:
        print(f"configuration: {error}", file=sys.stderr)
        return 2
    path = Path(os.environ.get("FA_CONFIG") or "config/config.yaml")
    build_server(
        lambda: laptop_reader(url),
        lambda: laptop_writer(url),
        # Read at each call, so a changed limit counts without a restart.
        lambda: load_config(path),
        github,
        models,
    ).run("stdio")
    return 0


if __name__ == "__main__":
    sys.exit(main())
