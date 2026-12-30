"""Start the workflow that submits one approved draft or sends the missing cards.

The hourly run never submits a bid itself: each submit gets its own process with
its own job timeout, which the single bid guarantee depends on (spec section 5).
Dispatching the same draft twice is safe, since only one job can claim it. The owner's
computer can do neither task itself, so it only asks for them here.
"""

from __future__ import annotations

import re

from pydantic import SecretStr

from freelancer_agent.config import ConfigError
from freelancer_agent.llm.transport import checked_key
from freelancer_agent.single_request import checked_timeout, send_once

API_BASE_URL = "https://api.github.com"
TIMEOUT_S = 15.0
WORKFLOW = "mcp-dispatch.yml"
# Plain http is for local test servers only: the token travels in a header.
_BASE_URL = re.compile(r"https://[A-Za-z0-9.-]+|http://127\.0\.0\.1:[0-9]{1,5}")
DRAFT_ID_PATTERN = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_REPOSITORY = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")


class DispatchError(Exception):
    """A dispatch GitHub did not confirm, as a short code (``connect``, ``http_401``, ...)."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class WorkflowDispatcher:
    def __init__(
        self,
        repository: str,
        token: SecretStr,
        *,
        base_url: str = API_BASE_URL,
        timeout_s: float = TIMEOUT_S,
    ) -> None:
        if not _REPOSITORY.fullmatch(repository) or {".", ".."} & set(repository.split("/")):
            raise ConfigError("the repository must be given as owner/name")
        if not _BASE_URL.fullmatch(base_url):
            raise ConfigError("the GitHub API base URL must be scheme://host with no path")
        self._url = f"{base_url}/repos/{repository}/actions/workflows/{WORKFLOW}/dispatches"
        self._token = SecretStr(checked_key("github_token", token.get_secret_value()))
        self._timeout_s = checked_timeout(timeout_s)

    def submit(self, draft_id: str) -> None:
        """Ask for one submit run of ``draft_id``; ``DispatchError`` if not confirmed."""
        if not DRAFT_ID_PATTERN.fullmatch(draft_id):
            raise ValueError("a draft id is a lowercase UUID with dashes")
        self._start({"task": "submit", "draft_id": draft_id})

    def send_cards(self) -> None:
        """Ask for the cards that are missing; ``DispatchError`` if not confirmed."""
        self._start({"task": "send_cards"})

    def _start(self, inputs: dict[str, str]) -> None:
        code = send_once(
            "POST",
            self._url,
            timeout_s=self._timeout_s,
            headers={
                "Authorization": f"Bearer {self._token.get_secret_value()}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            json={"ref": "main", "inputs": inputs},
        )
        if code is not None:
            raise DispatchError(code)
