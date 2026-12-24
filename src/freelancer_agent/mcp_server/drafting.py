"""A draft that the models of the hourly run write for a project Claude Code asks about."""

from __future__ import annotations

from datetime import timedelta

from freelancer_agent.config import AppConfig
from freelancer_agent.domain.money import exact_minor
from freelancer_agent.domain.pricing_policy import ProjectType
from freelancer_agent.freelancer.schemas import Project
from freelancer_agent.llm.service import LLMService
from freelancer_agent.mcp_server.analysing import Rated, refusing
from freelancer_agent.mcp_server.proposing import RefusedError
from freelancer_agent.pipeline.draft import Proposal, Rejected, write_proposal
from freelancer_agent.store.proposing import LaptopBid
from freelancer_agent.store.reading import Row


def write(
    llm: LLMService, project: Project, rated: Rated, config: AppConfig, *, trace_id: str
) -> Proposal:
    """Raises ``RefusedError`` when no text passed the checks and the critic."""
    with refusing():
        written = write_proposal(llm, project, rated.analysed, config, trace_id=trace_id)
    if isinstance(written, Rejected):
        raise RefusedError(f"no text passed the review: {', '.join(written.rejections[-1])}")
    return written


def written_bid(row: Row, rated: Rated, proposal: Proposal, config: AppConfig) -> LaptopBid:
    """``row`` is the version of the project that the models read."""
    analysed, policy = rated.analysed, rated.analysed.policy
    fixed = row["type"] == ProjectType.FIXED
    return LaptopBid(
        project_id=row["id"],
        text=proposal.text,
        amount_minor=exact_minor(policy.amount),
        currency=policy.currency,
        period_days=analysed.period_days,
        bounds=policy.bounds,
        usd_per_unit=policy.usd_per_unit,
        injection_flag=analysed.injection_flag,
        ttl=timedelta(hours=config.caps.draft_ttl_hours),
        status=row["status"],
        fetched_at=row["fetched_at"],
        hours_low=policy.bounds.hours_used if fixed else None,
        adjustments=policy.adjustments,
    )
