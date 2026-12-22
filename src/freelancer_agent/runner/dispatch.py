"""Start the submit workflow for one approved draft (spec 4.5 step 2).

The hourly run never submits a bid itself: each submit gets its own process with
its own job timeout, which the single bid guarantee depends on (spec section 5).
Dispatching the same draft twice is safe, since only one job can claim it.
"""

from __future__ import annotations

import re
import uuid

from pydantic import SecretStr

from freelancer_agent.config import ConfigError
from freelancer_agent.runner.single_request import send_once

API_BASE_URL = "https://api.github.com"
TIMEOUT_S = 15.0
WORKFLOW = "mcp-dispatch.yml"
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
        self._url = f"{base_url}/repos/{repository}/actions/workflows/{WORKFLOW}/dispatches"
        self._token = token
        self._timeout_s = timeout_s

    def submit(self, draft_id: str) -> None:
        """Ask for one submit run of ``draft_id``; ``DispatchError`` if not confirmed."""
        if str(uuid.UUID(draft_id)) != draft_id:
            raise ValueError("a draft id is a lowercase UUID with dashes")
        code = send_once(
            "POST",
            self._url,
            timeout_s=self._timeout_s,
            headers={
                "Authorization": f"Bearer {self._token.get_secret_value()}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            json={"ref": "main", "inputs": {"task": "submit", "draft_id": draft_id}},
        )
        if code is not None:
            raise DispatchError(code)
