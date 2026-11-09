"""Read side Freelancer API client (ADR 0004, spec section 6.1).

* Every request path must match a hard coded allowlist before anything is sent,
  so money moving endpoints (milestones, payments, withdrawals) are unreachable.
* This client only reads. Placing a bid or sending a message is a single attempt
  write path that belongs to the submit service (a later PR); it is not here.
* GET requests retry transient failures (connection errors, timeouts, 429, 5xx)
  with exponential backoff and jitter, honouring ``Retry-After``.
* The token goes only into the ``freelancer-oauth-v1`` header and never into
  errors, logs or ``repr``.
"""

from __future__ import annotations

import json
import random
import re
import time
from collections.abc import Callable, Mapping, Sequence
from decimal import Decimal
from typing import Final

import requests
from pydantic import BaseModel, SecretStr, ValidationError

from freelancer_agent.freelancer.schemas import BidPage, Project, ProjectPage, SelfUser

AUTH_HEADER: Final = "freelancer-oauth-v1"

# (method, path pattern) pairs relative to the API base URL. Nothing else is sent.
ALLOWED_ENDPOINTS: Final[tuple[tuple[str, re.Pattern[str]], ...]] = (
    ("GET", re.compile(r"^projects/0\.1/projects/active/$")),
    ("GET", re.compile(r"^projects/0\.1/projects/\d{1,12}/$")),
    ("GET", re.compile(r"^projects/0\.1/bids/$")),
    ("GET", re.compile(r"^users/0\.1/self/$")),
    ("GET", re.compile(r"^users/0\.1/users/\d{1,12}/$")),
)

_RETRYABLE_STATUS: Final = frozenset({429, 500, 502, 503, 504})
_MAX_RETRY_AFTER_S: Final = 60.0
_MAX_PAGE: Final = 100

ParamValue = str | int | bool
Params = Sequence[tuple[str, ParamValue]]


class ForbiddenEndpointError(Exception):
    """A request outside the allowlist was attempted; nothing was sent."""


class FreelancerApiError(Exception):
    """The API failed or answered with something this client cannot trust."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class FreelancerClient:
    def __init__(  # noqa: PLR0913 (all keyword configuration, injected for tests)
        self,
        base_url: str,
        token: SecretStr,
        *,
        timeout_s: float = 20.0,
        max_get_attempts: int = 3,
        backoff_base_s: float = 1.0,
        sleep: Callable[[float], None] = time.sleep,
        rng: random.Random | None = None,
        session: requests.Session | None = None,
    ) -> None:
        if not base_url.endswith("/"):
            raise ValueError("base_url must end with a slash")
        if max_get_attempts < 1:
            raise ValueError("max_get_attempts must be at least 1")
        self._base_url = base_url
        self._token = token
        self._timeout_s = timeout_s
        self._max_get_attempts = max_get_attempts
        self._backoff_base_s = backoff_base_s
        self._sleep = sleep
        self._rng = rng or random.Random()  # noqa: S311 (jitter, not security)
        self._session = session or requests.Session()

    def __repr__(self) -> str:
        return f"FreelancerClient(base_url={self._base_url!r})"

    # Typed reads -------------------------------------------------------------

    def get_self(self) -> SelfUser:
        result = self._get("users/0.1/self/", [("membership_details", "true")])
        return _parse(SelfUser, result)

    def search_active_projects(
        self, *, skill_ids: Sequence[int], limit: int = 50, offset: int = 0
    ) -> ProjectPage:
        if not 1 <= limit <= _MAX_PAGE or offset < 0:
            raise ValueError(f"limit must be 1 to {_MAX_PAGE} and offset non negative")
        params: list[tuple[str, ParamValue]] = [
            ("limit", limit),
            ("offset", offset),
            ("job_details", "true"),
            ("full_description", "true"),
        ]
        params += [("jobs[]", skill) for skill in skill_ids]
        return _parse(ProjectPage, self._get("projects/0.1/projects/active/", params))

    def get_project(self, project_id: int) -> Project:
        result = self._get(
            f"projects/0.1/projects/{_positive_id(project_id)}/",
            [("full_description", "true"), ("job_details", "true")],
        )
        return _parse(Project, result)

    def own_bids(self, bidder_id: int, *, project_ids: Sequence[int] = ()) -> BidPage:
        """The owner's own bids, optionally only on some projects (live duplicate check)."""
        params: list[tuple[str, ParamValue]] = [
            ("bidders[]", _positive_id(bidder_id)),
            ("limit", _MAX_PAGE),
        ]
        params += [("projects[]", _positive_id(p)) for p in project_ids]
        return _parse(BidPage, self._get("projects/0.1/bids/", params))

    # Transport ---------------------------------------------------------------

    def _get(self, path: str, params: Params) -> Mapping[str, object]:
        _require_allowed("GET", path)
        last_error: FreelancerApiError | None = None
        for attempt in range(1, self._max_get_attempts + 1):
            try:
                response = self._session.get(
                    self._base_url + path,
                    params=list(params),
                    headers={AUTH_HEADER: self._token.get_secret_value()},
                    timeout=self._timeout_s,
                    allow_redirects=False,
                )
            except (requests.ConnectionError, requests.Timeout) as exc:
                last_error = FreelancerApiError(f"GET {path} failed: {type(exc).__name__}")
                retry_after = None
            else:
                if response.status_code not in _RETRYABLE_STATUS:
                    return _result(path, response)
                last_error = FreelancerApiError(
                    f"GET {path} returned {response.status_code}", status=response.status_code
                )
                retry_after = _retry_after_s(response)
            if attempt < self._max_get_attempts:
                self._sleep(retry_after if retry_after is not None else self._backoff(attempt))
        assert last_error is not None  # noqa: S101 (the loop ran at least once)
        raise last_error

    def _backoff(self, attempt: int) -> float:
        base = self._backoff_base_s * 2 ** (attempt - 1)
        return base + self._rng.uniform(0, base / 2)


def _require_allowed(method: str, path: str) -> None:
    if not any(m == method and pattern.match(path) for m, pattern in ALLOWED_ENDPOINTS):
        raise ForbiddenEndpointError(f"{method} {path} is not on the endpoint allowlist")


def _positive_id(value: int) -> int:
    if type(value) is not int or value <= 0:
        raise ValueError("ids must be positive integers")
    return value


def _retry_after_s(response: requests.Response) -> float | None:
    header = response.headers.get("Retry-After")
    if header is None:
        return None
    try:
        return min(max(float(header), 0.0), _MAX_RETRY_AFTER_S)
    except ValueError:
        return None


def _result(path: str, response: requests.Response) -> Mapping[str, object]:
    if response.status_code != 200:
        raise FreelancerApiError(
            f"GET {path} returned {response.status_code}", status=response.status_code
        )
    try:
        body: object = json.loads(response.text, parse_float=Decimal)
    except ValueError as exc:
        raise FreelancerApiError(f"GET {path} returned a body that is not JSON") from exc
    if not isinstance(body, dict) or body.get("status") != "success":  # pyright: ignore[reportUnknownMemberType]
        raise FreelancerApiError(f"GET {path} returned an unsuccessful envelope")
    result = body.get("result")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
    if not isinstance(result, dict):
        raise FreelancerApiError(f"GET {path} returned no result object")
    return result  # pyright: ignore[reportUnknownVariableType]


def _parse[ModelT: BaseModel](model: type[ModelT], result: Mapping[str, object]) -> ModelT:
    try:
        return model.model_validate(result)
    except ValidationError as exc:
        raise FreelancerApiError(
            f"response did not match {model.__name__}: {exc.error_count()} errors"
        ) from exc
