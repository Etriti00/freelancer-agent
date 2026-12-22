"""Typed views of Freelancer API responses (shapes verified live on 2026-11-09).

Only fields this project uses are validated; the API sends many more and they are
ignored. Money arrives as JSON numbers and is parsed straight to ``Decimal`` (the
client loads JSON with ``parse_float=Decimal``) so exchange rates stay exact.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, Strict

# Ids and counts must arrive as JSON integers: "123" or true are rejected.
Id = Annotated[int, Strict(), Field(gt=0)]
Count = Annotated[int, Strict(), Field(ge=0)]


class _Response(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)


class Country(_Response):
    code: str | None = None


class Location(_Response):
    country: Country | None = None


class ReputationHistory(_Response):
    overall: Decimal | None = Field(default=None, ge=0, le=5, allow_inf_nan=False)
    reviews: Count | None = None


class Reputation(_Response):
    entire_history: ReputationHistory | None = None


class UserStatus(_Response):
    payment_verified: bool | None = None


class ClientProfile(_Response):
    """Everything but the id is optional: the shape of this answer is not verified yet,
    and a client who hides a detail must not stop a draft."""

    id: Id
    username: str | None = None
    location: Location | None = None
    employer_reputation: Reputation | None = None
    status: UserStatus | None = None


class Currency(_Response):
    code: str = Field(pattern=r"^[A-Z]{3}$")
    exchange_rate: Decimal = Field(gt=0, allow_inf_nan=False)


class Budget(_Response):
    minimum: Decimal = Field(ge=0, allow_inf_nan=False)
    maximum: Decimal | None = Field(default=None, gt=0, allow_inf_nan=False)


class BidStats(_Response):
    bid_count: Count
    bid_avg: Decimal | None = Field(default=None, ge=0, allow_inf_nan=False)


class Job(_Response):
    id: Id
    name: str


class Project(_Response):
    id: Id
    title: str
    status: str
    type: Literal["fixed", "hourly"]
    currency: Currency
    budget: Budget
    bid_stats: BidStats
    jobs: tuple[Job, ...] = ()
    language: str = "en"
    time_submitted: Id
    description: str | None = None
    owner_id: Id | None = None


class RawProjectPage(_Response):
    """The page envelope; each project is validated on its own afterwards."""

    projects: tuple[object, ...]
    total_count: Count


class ProjectPage(_Response):
    projects: tuple[Project, ...]
    total_count: Count
    # Entries the API returned that did not match ``Project`` and were left out.
    rejected: Count = 0


class MembershipPackage(_Response):
    name: str
    bid_limit: Count
    bid_refresh_rate: Decimal = Field(ge=0, allow_inf_nan=False)


class SelfUser(_Response):
    id: Id
    username: str
    membership_package: MembershipPackage | None = None


class Bid(_Response):
    id: Id
    project_id: Id
    bidder_id: Id
    amount: Decimal = Field(gt=0, allow_inf_nan=False)
    period: Count
    retracted: bool = False
    time_submitted: Id


class BidPage(_Response):
    bids: tuple[Bid, ...]
