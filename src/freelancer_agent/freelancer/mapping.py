"""Map validated API responses into domain values. Pure."""

from __future__ import annotations

from freelancer_agent.domain.injection_heuristics import InjectionSignal, scan_untrusted
from freelancer_agent.domain.pricing_policy import PricingContext, ProjectType
from freelancer_agent.domain.selection import ProjectFacts
from freelancer_agent.freelancer.schemas import BidPage, Project


class UnusableProjectError(ValueError):
    """The project lacks what pricing needs (for example no maximum budget)."""


def pricing_context(project: Project) -> PricingContext:
    if project.budget.maximum is None:
        raise UnusableProjectError(f"project {project.id} has no maximum budget")
    try:
        return PricingContext(
            project_type=ProjectType(project.type),
            currency=project.currency.code,
            usd_per_unit=project.currency.exchange_rate,
            budget_min=project.budget.minimum,
            budget_max=project.budget.maximum,
        )
    except ValueError as exc:
        # Budgets and rates are set by clients and the API: an implausible rate, a
        # minimum above the maximum or an absurd amount makes the project unusable,
        # not the run.
        raise UnusableProjectError(f"project {project.id} has unusable pricing: {exc}") from exc


def project_facts(
    project: Project, *, already_bid: bool, client_country: str | None
) -> ProjectFacts:
    text = project.title + "\n" + (project.description or "")
    contact_bait = InjectionSignal.CONTACT_BAIT in scan_untrusted(text)
    return ProjectFacts(
        project_id=project.id,
        pricing=pricing_context(project),
        skill_ids=frozenset(job.id for job in project.jobs),
        bid_count=project.bid_stats.bid_count,
        language=project.language,
        client_country=client_country,
        already_bid=already_bid,
        contact_bait=contact_bait,
    )


def projects_already_bid(bids: BidPage) -> frozenset[int]:
    """Projects with a live (not retracted) bid from the owner."""
    return frozenset(bid.project_id for bid in bids.bids if not bid.retracted)
