"""The dead man switch: tell the monitor that a run succeeded (spec section 9).

The monitor alerts the owner when pings stop, which also covers the failures
that cannot report themselves (a disabled schedule, exhausted minutes). Anyone
who knows the URL can fake a healthy agent, so it is handled as a secret.
"""

from __future__ import annotations

import httpx2
from pydantic import SecretStr

from freelancer_agent.config import ConfigError
from freelancer_agent.runner.single_request import checked_timeout, send_once

TIMEOUT_S = 10.0
_LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


class Heartbeat:
    """Checks the URL when built, so a bad one fails the run at its start."""

    def __init__(self, url: SecretStr, *, timeout_s: float = TIMEOUT_S) -> None:
        if not _is_acceptable(url.get_secret_value()):
            # The value is never echoed: it is a credential.
            raise ConfigError("the heartbeat URL must be https, with a host and no credentials")
        self._url = url
        self._timeout_s = checked_timeout(timeout_s)

    def ping(self) -> str | None:
        """Report success; None when it arrived, else a short code.

        Never raises for a network failure: the run it reports on has succeeded.
        """
        return send_once("GET", self._url.get_secret_value(), timeout_s=self._timeout_s)


def _is_acceptable(value: str) -> bool:
    try:
        url = httpx2.URL(value)
    except (httpx2.InvalidURL, ValueError):
        return False
    if not url.host or url.userinfo:
        return False
    return url.scheme == "https" or (url.scheme == "http" and url.host in _LOCAL_HOSTS)
