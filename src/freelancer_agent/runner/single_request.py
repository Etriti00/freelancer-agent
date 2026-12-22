"""One HTTP request whose URL or headers are secret, reported as a short code.

The dead man ping has its secret in the URL and the workflow dispatch in a
header. Both are sent once: a lost ping or dispatch is made good by the next
run. The caller gets a status or a code and never an exception or a body, since
an exception from the HTTP library carries the whole request.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Mapping

import httpx2

from freelancer_agent.config import ConfigError
from freelancer_agent.llm.transport import isolated_transport

_QUIET_LOGGERS = ("httpx2", "httpcore2")


def checked_timeout(timeout_s: float) -> float:
    """``timeout_s`` if a request can use it; checked when a sender is built."""
    if not math.isfinite(timeout_s) or timeout_s <= 0:
        raise ConfigError("a timeout must be a finite number of seconds above zero")
    return timeout_s


def send_once(
    method: str,
    url: str,
    *,
    timeout_s: float,
    headers: Mapping[str, str] | None = None,
    json: object = None,
) -> str | None:
    """Send one request; None on a 2xx, else ``connect``, ``timeout``, ``connection``
    or ``http_<status>``. Redirects are not followed and the body is not read."""
    for name in _QUIET_LOGGERS:
        # Request logs include the URL.
        logging.getLogger(name).setLevel(logging.WARNING)
    try:
        with (
            httpx2.Client(
                timeout=timeout_s,
                follow_redirects=False,
                transport=isolated_transport(),
                trust_env=False,
            ) as client,
            client.stream(method, url, headers=headers, json=json) as response,
        ):
            status = response.status_code
    except (httpx2.ConnectError, httpx2.ConnectTimeout):
        return "connect"
    except httpx2.TimeoutException:
        return "timeout"
    except httpx2.HTTPError:
        return "connection"
    return None if 200 <= status < 300 else f"http_{status}"
