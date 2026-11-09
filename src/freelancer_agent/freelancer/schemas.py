"""Typed views of Freelancer API responses (shapes verified live on 2026-11-09).

Only fields this project uses are validated; the API sends many more and they are
ignored. Money arrives as JSON numbers and is parsed straight to ``Decimal`` (the
client loads JSON with ``parse_float=Decimal``) so exchange rates stay exact.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class _Response(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)


class Currency(_Response):
    code: str = Field(pattern=r"^[A-Z]{3}$")
    exchange_rate: Decimal = Field(gt=0, allow_inf_nan=False)


class Budget(_Response):
    minimum: Decimal = Field(ge=0, allow_inf_nan=False)
    maximum: Decimal | None = Field(default=None, gt=0, allow_inf_nan=False)


class BidStats(_Response):
    bid_count: int = Field(ge=0)
    bid_avg: Decimal | None = Field(default=None, ge=0, allow_inf_nan=False)


class Job(_Response):
    id: int = Field(gt=0)
    name: str


class Project(_Response):
    id: int = Field(gt=0)
    title: str
    status: str
    type: Literal["fixed", "hourly"]
    currency: Currency
    budget: Budget
    bid_stats: BidStats
    jobs: tuple[Job, ...] = ()
    language: str = "en"
    time_submitted: int = Field(gt=0)
    description: str | None = None
    owner_id: int | None = None


class ProjectPage(_Response):
    projects: tuple[Project, ...]
    total_count: int = Field(ge=0)


class MembershipPackage(_Response):
    name: str
    bid_limit: int = Field(ge=0)
    bid_refresh_rate: Decimal = Field(ge=0, allow_inf_nan=False)


class SelfUser(_Response):
    id: int = Field(gt=0)
    username: str
    membership_package: MembershipPackage | None = None


class Bid(_Response):
    id: int = Field(gt=0)
    project_id: int = Field(gt=0)
    bidder_id: int = Field(gt=0)
    amount: Decimal = Field(gt=0, allow_inf_nan=False)
    period: int = Field(ge=0)
    retracted: bool = False
    time_submitted: int = Field(gt=0)


class BidPage(_Response):
    bids: tuple[Bid, ...]
