"""``python -m freelancer_agent.mcp_server``: talks to Claude Code over stdin and stdout."""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path
from typing import Final

from freelancer_agent.config import ConfigError, load_config, require_secret
from freelancer_agent.dispatch import API_BASE_URL, WorkflowDispatcher
from freelancer_agent.mcp_server.tools import build_server
from freelancer_agent.store.connection import connection_string
from freelancer_agent.store.proposing import laptop_writer
from freelancer_agent.store.reading import laptop_reader

_LOCAL_URL: Final = re.compile(r"http://127\.0\.0\.1:[0-9]{1,5}")


def github() -> WorkflowDispatcher:
    """Looked up at each call: without it the server still reads and stores drafts."""
    repository = os.environ.get("FA_GITHUB_REPOSITORY")
    if not repository:
        raise ConfigError("FA_GITHUB_REPOSITORY must name the repository as owner/name")
    # For tests. Only this very machine, so the setting cannot send the token anywhere.
    url = os.environ.get("FA_LOCAL_GITHUB") or None
    if url is not None and not _LOCAL_URL.fullmatch(url):
        raise ConfigError("FA_LOCAL_GITHUB must be http://127.0.0.1:<port>")
    token = require_secret("github_token")
    return WorkflowDispatcher(repository, token, base_url=url or API_BASE_URL)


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
    ).run("stdio")
    return 0


if __name__ == "__main__":
    sys.exit(main())
