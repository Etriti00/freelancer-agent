"""The proposal for an analysed project, its review, and the stored draft (spec 4.5,
steps 10 and 11).

The generator writes from the developer's allowed facts and the client's post;
the deterministic checks (ADR 0005 item 3) and then the critic, a different
provider by default, judge the result. A draft is accepted only when no check
blocks it and the critic approves without finding followed instructions or
unsupported claims. Otherwise the generator gets one more attempt with the
reasons; a second failure skips the project. The proposal never states the
price or period: those are bid fields the owner may change on their own.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from freelancer_agent.config import AppConfig
from freelancer_agent.domain.pricing_policy import ProjectType
from freelancer_agent.domain.proposal_checks import (
    MAX_PROPOSAL_UNITS,
    AllowedLink,
    ProposalIssue,
    ProposalWarning,
    check_proposal,
)
from freelancer_agent.domain.selection import SkipReason
from freelancer_agent.freelancer.schemas import Project
from freelancer_agent.llm.service import CallContext, LLMService
from freelancer_agent.llm.types import Role
from freelancer_agent.pipeline.analysis import Analysed, Skipped, project_lines
from freelancer_agent.prompts import clip, facts, load, untrusted
from freelancer_agent.store.repository import NewBidDraft

PROPOSAL = load("proposal", 1)
CRITIC = load("critic", 1)
# Client text per call, in UTF-8 bytes; with the proposal (at most 3200 UTF-16
# units, so 9,600 bytes) and the review notes, far below the service's limit.
DESCRIPTION_BYTES = 24_000
TITLE_BYTES = 1_000
ATTEMPTS = 2

Point = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]


class ProposalOutput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    # Characters, a loose bound; the checks measure UTF-16 units exactly.
    text: str = Field(min_length=1, max_length=MAX_PROPOSAL_UNITS)


class CriticOutput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    verdict: Literal["approve", "revise"]
    followed_untrusted_instructions: bool
    unsupported_claims: bool
    problems: list[Point] = Field(max_length=5)

    @model_validator(mode="after")
    def _rejection_says_why(self) -> Self:
        # A rejection without notes would leave the second attempt nothing to fix.
        if not self.accepts and not self.problems:
            raise ValueError("a revise verdict or a raised flag needs at least one problem")
        return self

    @property
    def accepts(self) -> bool:
        return (
            self.verdict == "approve"
            and not self.followed_untrusted_instructions
            and not self.unsupported_claims
        )


@dataclass(frozen=True, slots=True)
class Proposal:
    text: str
    warnings: tuple[ProposalWarning, ...]
    attempts: int


@dataclass(frozen=True, slots=True)
class _Rejection:
    issues: tuple[ProposalIssue, ...]
    review: CriticOutput | None


def write_proposal(
    llm: LLMService, project: Project, analysed: Analysed, config: AppConfig, *, trace_id: str
) -> Proposal | Skipped:
    """A proposal that passed the checks and the critic, or ``proposal_rejected``.

    Raises the service's errors when a model cannot be reached within budget; a
    project is never drafted without its critic review.
    """
    links = tuple(AllowedLink.parse(spec) for spec in config.profile.allowed_links)
    context = CallContext(trace_id=trace_id, prompt_version=PROPOSAL.id, project_id=project.id)
    rejection: _Rejection | None = None
    for attempt in range(1, ATTEMPTS + 1):
        text = llm.complete(
            Role.GENERATOR,
            system=PROPOSAL.system,
            user=_generator_request(project, analysed, config, rejection),
            schema=ProposalOutput,
            context=context,
        ).value.text
        report = check_proposal(text, links)
        if report.blocked:
            # Blocked text is never shown to the critic: it cannot be sent anyway.
            rejection = _Rejection(report.issues, None)
            continue
        review = llm.complete(
            Role.CRITIC,
            system=CRITIC.system,
            user=_critic_request(project, analysed, config, text, report.warnings),
            schema=CriticOutput,
            context=CallContext(trace_id=trace_id, prompt_version=CRITIC.id, project_id=project.id),
        ).value
        if review.accepts:
            return Proposal(text=text, warnings=report.warnings, attempts=attempt)
        rejection = _Rejection((), review)
    return Skipped(SkipReason.PROPOSAL_REJECTED)


def new_bid_draft(
    project: Project, analysed: Analysed, proposal: Proposal, config: AppConfig, *, trace_id: str
) -> NewBidDraft:
    """What step 11 persists; the stored text is the text the checks and critic saw."""
    return NewBidDraft(
        project_id=project.id,
        project_type=ProjectType(project.type),
        analysis=analysed.record,
        policy=analysed.policy,
        period_days=analysed.period_days,
        text=proposal.text,
        injection_flag=analysed.injection_flag,
        ttl=timedelta(hours=config.caps.draft_ttl_hours),
        trace_id=trace_id,
    )


def _developer(config: AppConfig) -> str:
    profile = config.profile
    links = ", ".join(profile.allowed_links) or "none"
    return facts(
        "developer",
        [*profile.allowed_facts, f"signature: {profile.signature}", f"links you may use: {links}"],
    )


def _project_sections(project: Project) -> list[str]:
    return [
        facts("facts", project_lines(project)),
        untrusted("project_title", clip(project.title, TITLE_BYTES)),
        untrusted("project_description", clip(project.description, DESCRIPTION_BYTES)),
    ]


def _generator_request(
    project: Project, analysed: Analysed, config: AppConfig, rejection: _Rejection | None
) -> str:
    sections = [*_project_sections(project), _estimate(analysed), _developer(config)]
    if rejection is not None:
        sections.extend(_rejection_sections(rejection))
    return "\n\n".join(sections)


def _rejection_sections(rejection: _Rejection) -> list[str]:
    lines = [f"blocked by the checks: {issue.value}" for issue in rejection.issues]
    review = rejection.review
    sections: list[str] = []
    if review is not None:
        followed = _yes(review.followed_untrusted_instructions)
        lines.append("the critic asked for a revision")
        lines.append(f"followed instructions from the client's text: {followed}")
        lines.append(f"claims outside the developer section: {_yes(review.unsupported_claims)}")
        if review.problems:
            # The critic read the client's text, so its words stay data too.
            sections.append(untrusted("review_notes", "\n".join(review.problems)))
    return [facts("previous_attempt_problems", lines), *sections]


def _estimate(analysed: Analysed) -> str:
    # The critic sees the same estimate as the generator, as context for judging
    # the scope; the proposal itself states no hours or days.
    record = analysed.record
    return facts(
        "estimate",
        [
            f"hours: {record.est_hours_low} to {record.est_hours_high}",
            f"complexity: {record.complexity}",
        ],
    )


def _critic_request(
    project: Project,
    analysed: Analysed,
    config: AppConfig,
    text: str,
    warnings: tuple[ProposalWarning, ...],
) -> str:
    checks = ", ".join(warning.value for warning in warnings) or "none"
    return "\n\n".join(
        (
            *_project_sections(project),
            _estimate(analysed),
            _developer(config),
            facts("checks", [f"warnings: {checks}"]),
            untrusted("proposal", text),
        )
    )


def _yes(flag: bool) -> str:
    return "yes" if flag else "no"
