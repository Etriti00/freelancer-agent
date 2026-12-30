"""A model that scores finished proposals, for what plain code cannot measure.

It is the fallback model: the generator and the critic come from two other providers, and
every proposal here has already convinced the critic. How far its opinion can be trusted is
measured against the owner's; until then its figures are for a person to read.
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Final

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from freelancer_agent.config import AppConfig
from freelancer_agent.freelancer.schemas import Project
from freelancer_agent.llm.service import CallContext, LLMService
from freelancer_agent.llm.types import Role
from freelancer_agent.pipeline.draft import developer_section, project_sections
from freelancer_agent.prompts import Prompt, untrusted

JUDGE: Final = Prompt(
    "judge", 1, Path(__file__).with_name("judge.v1.md").read_text(encoding="utf-8").strip()
)
# Every score has to reach it: a proposal is as good as its weakest side.
GOOD_SCORE: Final = 4

type Score = Annotated[int, Field(ge=1, le=5)]
type Passage = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class Judgement(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    specificity: Score
    relevance: Score
    tone: Score
    scope: Score
    unsupported_claims: tuple[Passage, ...] = Field(max_length=10)

    @property
    def passes(self) -> bool:
        lowest = min(self.specificity, self.relevance, self.tone, self.scope)
        return lowest >= GOOD_SCORE and not self.unsupported_claims


def judge(
    llm: LLMService, project: Project, text: str, config: AppConfig, *, trace_id: str
) -> Judgement:
    """Raises the errors of the service when the model cannot be used."""
    return llm.complete(
        Role.FALLBACK,
        system=JUDGE.system,
        user="\n\n".join(
            (*project_sections(project), developer_section(config), untrusted("proposal", text))
        ),
        schema=Judgement,
        context=CallContext(trace_id=trace_id, prompt_version=JUDGE.id, project_id=project.id),
    ).value
