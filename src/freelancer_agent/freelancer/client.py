"""Read side Freelancer API client (ADR 0004, spec section 6.1).

* Every request path must fully match a hard coded allowlist before anything is
  sent, so money moving endpoints (milestones, payments, withdrawals) are
  unreachable.
* This client only reads. Placing a bid or sending a message is a single attempt
  write path that belongs to the submit service (a later PR); it is not here.
* Each call has a wall clock deadline covering connects, reads, retries and
  sleeps: every attempt runs in a worker thread the caller waits on for at most
  the time left, so no network or decoder behaviour can extend it. Bodies are
  read undecoded under a size cap and gunzipped with an output cap.
* GET requests retry transient failures (connection errors, timeouts, broken
  chunked bodies, 429, 5xx) with exponential backoff and jitter, honouring a
  finite ``Retry-After``; nothing waits past the deadline.
* The session ignores the environment (proxies, CA bundles, .netrc), so the token
  goes only to the configured HTTPS host, only in the ``freelancer-oauth-v1``
  header, and never into errors, logs or ``repr``.
"""

from __future__ import annotations

import json
import math
import random
import re
import threading
import time
import zlib
from collections.abc import Callable, Mapping, Sequence
from decimal import Decimal
from typing import Final, Self
from urllib.parse import urlsplit

import requests
import urllib3.exceptions
from pydantic import BaseModel, SecretStr, ValidationError

from freelancer_agent.freelancer.schemas import (
    Bid,
    BidPage,
    ClientProfile,
    Project,
    ProjectPage,
    RawProjectPage,
    SelfUser,
)

AUTH_HEADER: Final = "freelancer-oauth-v1"

# (method, path pattern) pairs relative to the API base URL. Nothing else is sent.
# ASCII digits only and full matches only: no trailing newline, no other scripts.
ALLOWED_ENDPOINTS: Final[tuple[tuple[str, re.Pattern[str]], ...]] = (
    ("GET", re.compile(r"projects/0\.1/projects/active/", re.ASCII)),
    ("GET", re.compile(r"projects/0\.1/projects/[0-9]{1,12}/", re.ASCII)),
    ("GET", re.compile(r"projects/0\.1/bids/", re.ASCII)),
    ("GET", re.compile(r"users/0\.1/self/", re.ASCII)),
    ("GET", re.compile(r"users/0\.1/users/[0-9]{1,12}/", re.ASCII)),
)
_UNSAFE_PATH_CHARS: Final = ("%", "?", "#", "\\", "//", "\n", "\r")

_RETRYABLE_STATUS: Final = frozenset({429, 500, 502, 503, 504})
# Raw body reads bypass requests' error translation, so urllib3's own read
# timeouts and broken or truncated bodies are listed too.
_TRANSIENT_ERRORS: Final = (
    requests.ConnectionError,
    requests.Timeout,
    requests.exceptions.ChunkedEncodingError,
    urllib3.exceptions.ReadTimeoutError,
    urllib3.exceptions.ProtocolError,
)
_GZIP_ENCODINGS: Final = frozenset({"gzip", "x-gzip"})
_GZIP_WBITS: Final = 31  # zlib: expect a gzip header and trailer
_MAX_RETRY_AFTER_S: Final = 60.0
_MAX_PAGE: Final = 100
_MAX_BID_PAGES: Final = 20
_READ_CHUNK: Final = 64 * 1024
_LOOPBACK_HOSTS: Final = frozenset({"127.0.0.1", "localhost", "::1"})

ParamValue = str | int | bool
Params = Sequence[tuple[str, ParamValue]]


class ForbiddenEndpointError(Exception):
    """A request outside the allowlist was attempted; nothing was sent."""


class FreelancerApiError(Exception):
    """The API failed or answered with something this client cannot trust.

    ``code`` is what may be stored and shown: the HTTP status, ``unavailable`` when
    no complete answer arrived, or what was wrong with the answer.
    """

    def __init__(
        self, message: str, *, status: int | None = None, code: str = "bad_answer"
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code if status is None else str(status)


class FreelancerClient:
    def __init__(  # noqa: PLR0913 (all keyword configuration, injected for tests)
        self,
        base_url: str,
        token: SecretStr,
        *,
        timeout_s: float = 20.0,
        deadline_s: float = 60.0,
        max_body_bytes: int = 5_000_000,
        max_get_attempts: int = 3,
        backoff_base_s: float = 1.0,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        rng: random.Random | None = None,
        session: requests.Session | None = None,
    ) -> None:
        _require_https(base_url)
        if max_get_attempts < 1 or deadline_s <= 0 or timeout_s <= 0 or max_body_bytes < 1:
            raise ValueError("attempts, deadline, timeout and body cap must be positive")
        self._base_url = base_url
        self._token = token
        self._timeout_s = timeout_s
        self._deadline_s = deadline_s
        self._max_body_bytes = max_body_bytes
        self._max_get_attempts = max_get_attempts
        self._backoff_base_s = backoff_base_s
        self._sleep = sleep
        self._clock = clock
        self._rng = rng or random.Random()  # noqa: S311 (jitter, not security)
        self._session = session or requests.Session()
        # Never take proxies, CA bundles or .netrc credentials from the environment.
        self._session.trust_env = False

    def __repr__(self) -> str:
        return f"FreelancerClient(base_url={self._base_url!r})"

    def close(self) -> None:
        self._session.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    # Typed reads -------------------------------------------------------------

    def get_self(self) -> SelfUser:
        result = self._get("users/0.1/self/", [("membership_details", "true")])
        return _parse(SelfUser, result)

    def search_active_projects(
        self, *, skill_ids: Sequence[int], limit: int = 50, offset: int = 0
    ) -> ProjectPage:
        """One page of active projects; entries that do not validate are only counted,
        so one odd project cannot make its whole page unreadable."""
        if not 1 <= limit <= _MAX_PAGE or type(offset) is not int or offset < 0:
            raise ValueError(f"limit must be 1 to {_MAX_PAGE} and offset non negative")
        params: list[tuple[str, ParamValue]] = [
            ("limit", limit),
            ("offset", offset),
            ("job_details", "true"),
            ("full_description", "true"),
        ]
        params += [("jobs[]", _positive_id(skill)) for skill in skill_ids]
        raw = _parse(RawProjectPage, self._get("projects/0.1/projects/active/", params))
        parsed = [_valid_or_none(Project, entry) for entry in raw.projects]
        projects = tuple(project for project in parsed if project is not None)
        return ProjectPage(
            projects=projects,
            total_count=raw.total_count,
            rejected=len(parsed) - len(projects),
        )

    def get_project(self, project_id: int) -> Project:
        result = self._get(
            f"projects/0.1/projects/{_positive_id(project_id)}/",
            [("full_description", "true"), ("job_details", "true")],
        )
        project = _parse(Project, result)
        if project.id != project_id:
            raise FreelancerApiError(f"asked for project {project_id}, got {project.id}")
        return project

    def get_client(self, client_id: int) -> ClientProfile:
        """A client's public profile, with country, reputation and payment status."""
        result = self._get(
            f"users/0.1/users/{_positive_id(client_id)}/",
            [("employer_reputation", "true"), ("status", "true"), ("location_details", "true")],
        )
        profile = _parse(ClientProfile, result)
        if profile.id != client_id:
            raise FreelancerApiError(f"asked for user {client_id}, got user {profile.id}")
        return profile

    def get_client(self, client_id: int) -> ClientProfile:
        """A client's public profile, with country, reputation and payment status."""
        result = self._get(
            f"users/0.1/users/{_positive_id(client_id)}/",
            [("employer_reputation", "true"), ("status", "true"), ("location_details", "true")],
        )
        profile = _parse(ClientProfile, result)
        if profile.id != client_id:
            raise FreelancerApiError(f"asked for user {client_id}, got user {profile.id}")
        return profile

    def own_bids(self, bidder_id: int, *, project_ids: Sequence[int] = ()) -> BidPage:
        """Every bid the owner has placed, optionally only on some projects.

        Pages through the results (the endpoint returns no total), so the already
        bid set is complete. More than ``_MAX_BID_PAGES`` full pages is an error
        rather than a silently truncated list.
        """
        if len(project_ids) > _MAX_PAGE:
            raise ValueError(f"at most {_MAX_PAGE} project ids per call")
        base: list[tuple[str, ParamValue]] = [("bidders[]", _positive_id(bidder_id))]
        base += [("projects[]", _positive_id(p)) for p in project_ids]
        bids: list[Bid] = []
        for page in range(_MAX_BID_PAGES):
            params = [*base, ("limit", _MAX_PAGE), ("offset", page * _MAX_PAGE)]
            batch = _parse(BidPage, self._get("projects/0.1/bids/", params)).bids
            if any(bid.bidder_id != bidder_id for bid in batch):
                # The filter was not applied, so this list proves nothing about ours.
                raise FreelancerApiError("own bids include other bidders", code="foreign_bids")
            bids.extend(batch)
            if len(batch) < _MAX_PAGE:
                return BidPage(bids=tuple(bids))
        raise FreelancerApiError(
            f"more than {_MAX_BID_PAGES * _MAX_PAGE} own bids; refusing a partial list",
            code="too_many_bids",
        )

    # Transport ---------------------------------------------------------------

    def _get(self, path: str, params: Params) -> Mapping[str, object]:
        _require_allowed("GET", path)
        deadline = self._clock() + self._deadline_s
        last_error: FreelancerApiError | None = None
        for attempt in range(1, self._max_get_attempts + 1):
            remaining = deadline - self._clock()
            if remaining <= 0:
                break
            outcome = self._attempt_within(path, params, deadline, remaining)
            if not isinstance(outcome, _Retry):
                return outcome
            last_error = outcome.error
            if attempt == self._max_get_attempts:
                break
            wait = outcome.retry_after_s
            if wait is None:
                wait = self._backoff(attempt)
            if self._clock() + wait >= deadline:
                break  # waiting would cross the deadline: give up now
            self._sleep(wait)
        raise last_error or FreelancerApiError(
            f"GET {path} exceeded its deadline", code="unavailable"
        )

    def _attempt_within(
        self, path: str, params: Params, deadline: float, remaining: float
    ) -> Mapping[str, object] | _Retry:
        """Run one attempt in a worker thread and wait at most ``remaining`` seconds.

        Socket timeouts bound each read, not the whole response, and urllib3 can
        loop internally (for example inside a gzip header), so the only reliable
        wall clock bound is not to wait longer. An attempt still running at the
        deadline is abandoned: its daemon thread ends at its own socket timeout and
        its result is discarded.
        """
        box: list[Mapping[str, object] | _Retry | BaseException] = []

        def work() -> None:
            try:
                box.append(self._attempt(path, params, deadline, remaining))
            except BaseException as exc:
                box.append(exc)

        worker = threading.Thread(target=work, name=f"freelancer-get {path}", daemon=True)
        worker.start()
        worker.join(remaining)
        if worker.is_alive() or not box:
            raise FreelancerApiError(f"GET {path} exceeded its deadline", code="unavailable")
        outcome = box[0]
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    def _attempt(
        self, path: str, params: Params, deadline: float, remaining: float
    ) -> Mapping[str, object] | _Retry:
        per_op = min(self._timeout_s, remaining)
        try:
            with self._session.get(
                self._base_url + path,
                params=list(params),
                headers={
                    AUTH_HEADER: self._token.get_secret_value(),
                    "Accept-Encoding": "gzip, identity",
                },
                timeout=(per_op, per_op),
                allow_redirects=False,
                stream=True,
            ) as response:
                if response.status_code in _RETRYABLE_STATUS:
                    return _Retry(
                        FreelancerApiError(
                            f"GET {path} returned {response.status_code}",
                            status=response.status_code,
                        ),
                        _retry_after_s(response),
                    )
                if response.status_code != 200:
                    raise FreelancerApiError(
                        f"GET {path} returned {response.status_code}",
                        status=response.status_code,
                    )
                raw = self._read_raw(path, response, deadline)
                encoding = response.headers.get("Content-Encoding")
        except _TRANSIENT_ERRORS as exc:
            return _Retry(
                FreelancerApiError(f"GET {path} failed: {type(exc).__name__}", code="unavailable"),
                None,
            )
        except (requests.RequestException, urllib3.exceptions.HTTPError) as exc:
            raise FreelancerApiError(
                f"GET {path} failed: {type(exc).__name__}", code="unavailable"
            ) from exc
        return _result(path, _decode(path, raw, encoding, self._max_body_bytes))

    def _read_raw(self, path: str, response: requests.Response, deadline: float) -> bytes:
        """Read the undecoded body in chunks under the size cap.

        ``decode_content=False`` makes each call one socket read, so neither a
        decoder nor urllib3 can loop on the wire; decoding happens afterwards.
        """
        chunks: list[bytes] = []
        size = 0
        while True:
            if self._clock() >= deadline:
                raise FreelancerApiError(
                    f"GET {path} exceeded its deadline while reading", code="unavailable"
                )
            chunk = response.raw.read1(_READ_CHUNK, decode_content=False)
            if not chunk:
                return b"".join(chunks)
            size += len(chunk)
            if size > self._max_body_bytes:
                raise FreelancerApiError(f"GET {path} body exceeds {self._max_body_bytes} bytes")
            chunks.append(chunk)

    def _backoff(self, attempt: int) -> float:
        base = self._backoff_base_s * 2 ** (attempt - 1)
        return base + self._rng.uniform(0, base / 2)


class _Retry:
    __slots__ = ("error", "retry_after_s")

    def __init__(self, error: FreelancerApiError, retry_after_s: float | None) -> None:
        self.error = error
        self.retry_after_s = retry_after_s


def _require_https(base_url: str) -> None:
    parts = urlsplit(base_url)
    if not base_url.endswith("/") or parts.username or parts.password:
        raise ValueError("base_url must end with a slash and carry no credentials")
    if parts.scheme == "https" or (parts.scheme == "http" and parts.hostname in _LOOPBACK_HOSTS):
        return
    raise ValueError("base_url must use https (plain http is allowed only for loopback tests)")


def _require_allowed(method: str, path: str) -> None:
    unsafe = any(token in path for token in _UNSAFE_PATH_CHARS)
    allowed = any(m == method and pattern.fullmatch(path) for m, pattern in ALLOWED_ENDPOINTS)
    if unsafe or not allowed:
        raise ForbiddenEndpointError(f"{method} {path!r} is not on the endpoint allowlist")


def _positive_id(value: int) -> int:
    if type(value) is not int or value <= 0:
        raise ValueError("ids must be positive integers")
    return value


def _retry_after_s(response: requests.Response) -> float | None:
    header = response.headers.get("Retry-After")
    if header is None:
        return None
    try:
        seconds = float(header)
    except ValueError:
        return None
    if not math.isfinite(seconds):
        return None
    return min(max(seconds, 0.0), _MAX_RETRY_AFTER_S)


def _decode(path: str, raw: bytes, encoding: str | None, cap: int) -> bytes:
    """Undo the content encoding with an output cap (a small gzip can expand hugely)."""
    name = (encoding or "identity").strip().lower()
    if name == "identity":
        return raw
    if name not in _GZIP_ENCODINGS:
        raise FreelancerApiError(f"GET {path} used an unsupported content encoding")
    decoder = zlib.decompressobj(wbits=_GZIP_WBITS)
    try:
        body = decoder.decompress(raw, cap + 1)
    except zlib.error as exc:
        raise FreelancerApiError(f"GET {path} returned a corrupt gzip body") from exc
    if len(body) > cap or decoder.unconsumed_tail:
        raise FreelancerApiError(f"GET {path} body exceeds {cap} bytes once decompressed")
    if not decoder.eof:
        raise FreelancerApiError(f"GET {path} returned a truncated gzip body")
    if decoder.unused_data:
        raise FreelancerApiError(f"GET {path} returned a corrupt gzip body (trailing data)")
    return body


def _result(path: str, raw: bytes) -> Mapping[str, object]:
    try:
        body: object = json.loads(raw, parse_float=Decimal)
    except (ValueError, RecursionError) as exc:
        raise FreelancerApiError(f"GET {path} returned a body that is not usable JSON") from exc
    if not isinstance(body, dict) or body.get("status") != "success":  # pyright: ignore[reportUnknownMemberType]
        raise FreelancerApiError(f"GET {path} returned an unsuccessful envelope")
    result = body.get("result")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
    if not isinstance(result, dict):
        raise FreelancerApiError(f"GET {path} returned no result object")
    return result  # pyright: ignore[reportUnknownVariableType]


def _parse[ModelT: BaseModel](model: type[ModelT], result: Mapping[str, object]) -> ModelT:
    parsed = _valid_or_none(model, result)
    if parsed is None:
        # Raised with no exception being handled, so nothing is chained: pydantic
        # quotes the input, which is client text that must not reach logs.
        raise FreelancerApiError(f"response did not match {model.__name__}")
    return parsed


def _valid_or_none[ModelT: BaseModel](model: type[ModelT], value: object) -> ModelT | None:
    try:
        return model.model_validate(value)
    except (ValidationError, RecursionError):
        return None
