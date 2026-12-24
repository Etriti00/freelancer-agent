"""``python -m freelancer_agent.mcp_server``: talks to Claude Code over stdin and stdout."""

from __future__ import annotations

import os
import sys
from pathlib import Path

from freelancer_agent.config import ConfigError, load_config, require_secret
from freelancer_agent.mcp_server.tools import build_server
from freelancer_agent.store.connection import connection_string
from freelancer_agent.store.proposing import laptop_writer
from freelancer_agent.store.reading import laptop_reader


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
    ).run("stdio")
    return 0


if __name__ == "__main__":
    sys.exit(main())
