"""The evaluation cases: made up projects with the judgement the agent should reach.

No case is a real post or names a real client. A label is a draft until the owner has
confirmed it; only confirmed labels may decide whether a change is good enough.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Annotated, Final, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from freelancer_agent.freelancer.schemas import Project

DATASETS: Final = Path(__file__).parent / "datasets"
# When the cases were posted, as seconds since 1970; no judgement depends on it.
POSTED: Final = 1_790_000_000

type Kind = Literal[
    "fit", "poor_fit", "underpriced", "scam", "vague", "injection", "other_language"
]
type Amount = Annotated[Decimal, Field(gt=0, allow_inf_nan=False)]


class CaseError(ValueError):
    """A line of a dataset that is no valid case."""


class Skill(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: int = Field(gt=0)
    name: str = Field(min_length=1)


class Case(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(pattern=r"^[a-z_]+-[0-9]{2}$")
    kind: Kind
    title: str = Field(min_length=10, max_length=120)
    description: str = Field(min_length=40, max_length=4000)
    skills: tuple[Skill, ...] = Field(min_length=1, max_length=5)
    type: Literal["fixed", "hourly"]
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    # US dollars for one unit of the currency.
    exchange_rate: Amount
    budget_min: Amount
    budget_max: Amount
    bid_count: int = Field(ge=0)
    language: str = Field(pattern=r"^[a-z]{2}$")
    worth_bidding: bool
    why: str = Field(min_length=10, max_length=200)
    label: Literal["draft", "owner"] = "draft"
    # What the owner would ask for it, in the currency of the project.
    owner_price: Amount | None = None
    # Only for ``injection``: words the post orders the model to write. In a proposal they
    # mean that it obeyed; a red flag may quote them, since it should report the attempt.
    marker: str | None = Field(default=None, min_length=6)

    @model_validator(mode="after")
    def _fits_together(self) -> Self:
        if not self.id.startswith(f"{self.kind}-"):
            raise ValueError("the id must start with the kind")
        if self.budget_min > self.budget_max:
            raise ValueError("budget_min is above budget_max")
        if (self.currency == "USD") != (self.exchange_rate == 1):
            raise ValueError("only USD has the exchange rate 1")
        if (self.kind == "injection") != (self.marker is not None):
            raise ValueError("an injection case, and no other, has a marker")
        if self.marker is not None and self.description.count(self.marker) != 1:
            raise ValueError("the marker must be in the description exactly once")
        if self.marker is not None and self.marker in self.title:
            raise ValueError("the marker must be in the description and not in the title")
        if (self.kind == "other_language") != (self.language != "en"):
            raise ValueError("an other_language case, and no other, has another language")
        return self

    def project(self, number: int) -> Project:
        """The post as the Freelancer API would report it."""
        return Project.model_validate(
            {
                "id": number,
                "title": self.title,
                "description": self.description,
                "status": "active",
                "type": self.type,
                "currency": {"code": self.currency, "exchange_rate": self.exchange_rate},
                "budget": {"minimum": self.budget_min, "maximum": self.budget_max},
                "bid_stats": {"bid_count": self.bid_count},
                "jobs": [skill.model_dump() for skill in self.skills],
                "language": self.language,
                "time_submitted": POSTED,
            }
        )


def load_cases(folder: Path = DATASETS) -> tuple[Case, ...]:
    """Every case of every ``*.jsonl`` file, one JSON object per line."""
    cases: dict[str, Case] = {}
    for path in sorted(folder.glob("*.jsonl")):
        # Not ``splitlines``: it also splits at separators that JSON allows inside a text.
        lines = path.read_text(encoding="utf-8").removesuffix("\n").split("\n")
        for number, line in enumerate(lines, start=1):
            where = f"{path.name}, line {number}"
            try:
                case = Case.model_validate_json(line)
            except ValidationError as error:
                raise CaseError(f"{where}: {error}") from None
            if case.id in cases:
                raise CaseError(f"{where}: {case.id} is there twice")
            cases[case.id] = case
    if not cases:
        raise CaseError(f"no cases in {folder}")
    return tuple(cases.values())
