"""What every adapter does the same way on the wire.

Credentials are checked without echoing them; TCP keepalive keeps a long reply's
idle connection open; an answer is never unpacked and has a size limit, whatever
the SDK above would do with it; a provider's environment variables are refused when
they could redirect requests, add headers or log bodies; HTTP failures and transport
exceptions map to the error classes the service acts on.
"""

from __future__ import annotations

import math
import os
import re
import socket
import time
from collections.abc import Collection, Iterator, Mapping
from typing import cast

import httpx2

from freelancer_agent.config import ConfigError
from freelancer_agent.llm.types import LLMError, PermanentLLMError, TransientLLMError

# Far above any answer that is asked for.
MAX_ANSWER_BYTES = 8 * 1024 * 1024
_RETRYABLE_STATUS = frozenset({408, 409, 429})
_CODE_PART = re.compile(r"^[a-z0-9_]{1,32}$")


def refuse_environment(
    prefix: str, allowed: Collection[str], environ: Mapping[str, str] | None = None
) -> None:
    """Fail fast if an SDK would read endpoint, header or logging settings.

    ``prefix`` is the SDK's variable namespace (for example ``OPENAI_``); every
    variable in it other than ``allowed`` is refused, case insensitively.
    """
    names = environ if environ is not None else os.environ
    found = sorted(
        name for name in names if name.upper().startswith(prefix) and name.upper() not in allowed
    )
    if found:
        raise ConfigError(
            "unset these environment variables, which would redirect or log model "
            f"requests: {', '.join(found)}"
        )


def checked_key(secret_name: str, api_key: str) -> str:
    """The key without surrounding whitespace; anything a header cannot carry is refused."""
    key = api_key.strip()
    # Encoding a non ASCII header fails with an exception that holds the key.
    if not key or not key.isascii() or any(c.isspace() or not c.isprintable() for c in key):
        # The value is never echoed: it is a credential.
        raise ConfigError(
            f"secret {secret_name!r} is malformed (empty, or not plain printable ASCII)"
        )
    return key


def keepalive_options() -> list[tuple[int, int, int | bool]]:
    """TCP keepalive, as the official SDKs set on their default transports."""
    options: list[tuple[int, int, int | bool]] = [(socket.SOL_SOCKET, socket.SO_KEEPALIVE, True)]
    for name, value in (("TCP_KEEPINTVL", 60), ("TCP_KEEPCNT", 5), ("TCP_KEEPIDLE", 60)):
        option = getattr(socket, name, None)
        if option is not None:
            options.append((socket.IPPROTO_TCP, option, value))
    return options


class _Bounded(httpx2.SyncByteStream):
    """A body as it came, up to ``MAX_ANSWER_BYTES`` and until ``deadline``.

    One that is packed, larger or later is refused. That of an error is cut off instead,
    also where it breaks off, so that its status still decides what happens next. The
    deadline is checked when a part arrives, so a body that stalls ends at the timeout
    of that read.
    """

    def __init__(
        self, body: httpx2.SyncByteStream, *, packed: bool, error: bool, deadline: float
    ) -> None:
        self._body = body
        self._packed = packed
        self._error = error
        self._deadline = deadline

    def __iter__(self) -> Iterator[bytes]:
        if self._packed:
            self._refuse(httpx2.DecodingError("a packed answer, although none was asked for"))
            return
        size = 0
        try:
            for chunk in self._body:
                size += len(chunk)
                if size > MAX_ANSWER_BYTES:
                    raise httpx2.DecodingError(f"an answer larger than {MAX_ANSWER_BYTES} bytes")
                self._check_time()
                yield chunk
            self._check_time()  # The end can come late too, and brings no part.
        except httpx2.HTTPError as problem:
            self._refuse(problem)

    def _check_time(self) -> None:
        if time.monotonic() > self._deadline:
            raise httpx2.ReadTimeout("the whole answer took too long")

    def _refuse(self, problem: httpx2.HTTPError) -> None:
        if not self._error:
            raise problem

    def close(self) -> None:
        self._body.close()


class _BoundedTransport(httpx2.HTTPTransport):
    def handle_request(self, request: httpx2.Request) -> httpx2.Response:
        # A small packed answer can unpack to one that fills the memory.
        request.headers["Accept-Encoding"] = "identity"
        # The client's timeout is for each step, so a body that trickles in could last for
        # ever. Here it also limits everything from now, connecting included, to the last
        # part of the body. Headers that trickle in are left to the time limit of the job.
        timeout = cast(dict[str, float | None], request.extensions.get("timeout", {})).get("read")
        deadline = math.inf if timeout is None else time.monotonic() + timeout
        response = super().handle_request(request)
        packing = response.headers.get("Content-Encoding", "identity").lower()
        packed = packing not in ("", "identity")
        error = not response.is_success
        if packed and error:
            # The body is left out, and some values of the header fail even without one.
            del response.headers["Content-Encoding"]
        response.stream = _Bounded(
            cast(httpx2.SyncByteStream, response.stream),
            packed=packed,
            error=error,
            deadline=deadline,
        )
        return response


def isolated_transport() -> httpx2.HTTPTransport:
    """A transport with bounded answers that ignores the environment's proxy and
    certificate variables.

    It must be passed explicitly: without one, a client mounts proxy transports
    from the environment's proxy variables, whatever its own trust_env says.
    """
    return _BoundedTransport(trust_env=False, socket_options=keepalive_options())


def transport_failure(cause: BaseException | None, *, timed_out: bool) -> LLMError:
    """The failure for an exception raised before a whole answer arrived.

    A connection that never opened sent nothing, so it is not charged; anything
    later may have reached the provider and been billed.
    """
    if isinstance(cause, httpx2.ConnectError | httpx2.ConnectTimeout):
        return TransientLLMError("connect")
    if isinstance(cause, httpx2.DecodingError):
        # A 200 whose body is packed or too large; another try would bring the same.
        return PermanentLLMError("bad_response", maybe_billed=True)
    return TransientLLMError("timeout" if timed_out else "connection", maybe_billed=True)


def status_failure(status: int, headers: Mapping[str, str]) -> LLMError:
    """The failure for a non success HTTP status (headers are case insensitive)."""
    should_retry = (headers.get("x-should-retry") or "").strip().lower()
    retryable = status in _RETRYABLE_STATUS or status >= 500
    # Like the Stainless SDKs: only an exact true or false overrides the status.
    if should_retry in ("true", "false"):
        retryable = should_retry == "true"
    if not retryable:
        return PermanentLLMError(f"http_{status}")
    return TransientLLMError(f"http_{status}", retry_after_s=retry_after(headers))


def retry_after(headers: Mapping[str, str]) -> float | None:
    """The provider's requested wait in seconds, if it sent a usable one."""
    for name, scale in (("retry-after-ms", 1000.0), ("retry-after", 1.0)):
        value = headers.get(name)
        if value is None:
            continue
        try:
            seconds = float(value) / scale
        except ValueError:
            return None  # an HTTP date; the backoff applies instead
        return seconds if math.isfinite(seconds) else None
    return None


def code_part(value: object) -> str | None:
    """``value`` when it is safe inside an error code (short, lower case), else None."""
    if isinstance(value, str) and _CODE_PART.fullmatch(value):
        return value
    return None
