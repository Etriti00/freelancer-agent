"""Whether a bid that Claude Code wrote may be stored for the owner's decision.

The same rules as for the drafts of the hourly run. The card and the submit check them
again, since this computer is not trusted; here they give Claude an answer it can act on.
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from typing import Final

from freelancer_agent.config import AppConfig
from freelancer_agent.domain.content_hash import normalize_text
from freelancer_agent.domain.injection_heuristics import scan_untrusted
from freelancer_agent.domain.money import exact_minor, from_minor
from freelancer_agent.domain.pricing_policy import (
    FloorAboveCeilingError,
    OwnerPriceVerdict,
    PriceBounds,
    PricingContext,
    ProjectType,
    check_owner_price,
    price_bounds,
)
from freelancer_agent.domain.proposal_checks import AllowedLink, check_proposal
from freelancer_agent.store.proposing import LaptopBid
from freelancer_agent.store.reading import Row

OPEN: Final = "active"


class RefusedError(Exception):
    """Why a bid may not be stored, in words for whoever proposed it."""


def checked_bid(  # noqa: PLR0913
    project_id: int,
    project: Row | None,
    config: AppConfig,
    *,
    text: str,
    amount_minor: int,
    currency: str,
    period_days: int,
) -> tuple[LaptopBid, tuple[str, ...]]:
    """The bid to store and what the owner's card will warn about."""
    if project is None:
        raise RefusedError("no such project is stored")
    if project["status"] != OPEN:
        raise RefusedError("the project is not open for bids")
    if currency != project["currency"]:
        raise RefusedError(f"the project is priced in {project['currency']}")
    bounds = price_limits(project, config)
    if check_owner_price(from_minor(amount_minor), bounds.floor, bounds.ceiling) is not (
        OwnerPriceVerdict.ACCEPT
    ):
        raise RefusedError(
            f"amount_minor must be from {exact_minor(bounds.floor)} to"
            f" {exact_minor(bounds.ceiling)} ({bounds.floor} to {bounds.ceiling} {currency})"
            f" and was {amount_minor}"
        )
    stored = normalize_text(text)
    links = tuple(AllowedLink.parse(spec) for spec in config.profile.allowed_links)
    report = check_proposal(stored, links)
    if report.blocked:
        raise RefusedError(f"the text cannot be sent: {', '.join(report.issues)}")
    theirs = "\n".join(part for part in (project["title"], project["description"]) if part)
    bid = LaptopBid(
        project_id=project_id,
        text=stored,
        amount_minor=amount_minor,
        currency=currency,
        period_days=period_days,
        bounds=bounds,
        usd_per_unit=project["exchange_rate"],
        injection_flag=bool(scan_untrusted(theirs)),
        ttl=timedelta(hours=config.caps.draft_ttl_hours),
        status=project["status"],
        fetched_at=project["fetched_at"],
    )
    return bid, tuple(warning.value for warning in report.warnings)


def price_limits(project: Row, config: AppConfig) -> PriceBounds:
    """Without an estimate of the hours only the owner's minimum counts (design, section 5)."""
    if project["budget_max_minor"] is None:
        raise RefusedError("the project has no maximum budget, so its price limits are unknown")
    try:
        context = PricingContext(
            project_type=ProjectType(project["type"]),
            currency=project["currency"],
            usd_per_unit=project["exchange_rate"],
            budget_min=from_minor(project["budget_min_minor"]),
            budget_max=from_minor(project["budget_max_minor"]),
        )
        return price_bounds(context, config.pricing, Decimal(0))
    except FloorAboveCeilingError:
        raise RefusedError("the budget of the project is below the owner's minimum") from None
    except ValueError:
        raise RefusedError("the budget of the project cannot be used") from None
