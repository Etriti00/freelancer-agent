"""``python -m evals.calibrate``: does the judge agree with the owner?

It gives the judge every draft of a file that the owner has labelled, and compares. It
calls one paid model with the key of this computer, and nothing else. Exit code 0 means
that the judge can be trusted, 1 that it cannot, 2 that this could not be found out.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Mapping, Sequence
from decimal import Decimal
from pathlib import Path
from typing import Final, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from evals.cases import DATASETS, Case, CaseError, load_cases
from evals.harness import Ledger
from evals.judge import Judgement, judge
from evals.metrics import cohen_kappa, rate
from evals.run import MICROS, dollars
from freelancer_agent.config import AppConfig, ConfigError, Provider, load_config
from freelancer_agent.domain.proposal_checks import MAX_PROPOSAL_UNITS
from freelancer_agent.llm.service import BASE_URLS, LLMService, build_role_models
from freelancer_agent.llm.types import BudgetExceededError, LLMUnavailableError, Role

DRAFTS: Final = Path(__file__).parent / "drafts.jsonl"
# With fewer, a high kappa can be luck.
ENOUGH: Final = 25
TRUSTED_KAPPA: Final = Decimal("0.7")
TRUSTED, NOT_TRUSTED, NOT_MADE = 0, 1, 2


class Draft(BaseModel):
    """A proposal and what the owner would do with it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    case: str
    text: str = Field(min_length=1, max_length=MAX_PROPOSAL_UNITS)
    verdict: Literal["accept", "edit", "reject"]
    reason: str = ""

    @model_validator(mode="after")
    def _has_a_reason(self) -> Self:
        if self.verdict != "accept" and not self.reason.strip():
            raise ValueError("an edit or a reject needs a reason")
        return self

    @property
    def good(self) -> bool:
        """Good enough to be sent as it is, which is what the judge has to say, too."""
        return self.verdict == "accept"


class Calibration(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    drafts: int
    agreement: Decimal
    # Agreement beyond chance; missing if both gave every draft the same answer.
    kappa: Decimal | None

    @property
    def trusted(self) -> bool:
        return self.drafts >= ENOUGH and self.kappa is not None and self.kappa >= TRUSTED_KAPPA


def calibrate(drafts: Sequence[Draft], judgements: Sequence[Judgement]) -> Calibration:
    owner = [draft.good for draft in drafts]
    model = [one.passes for one in judgements]
    kappa = cohen_kappa(owner, model)  # Refuses lists that are empty or do not match.
    same = sum(a == b for a, b in zip(owner, model, strict=True))
    return Calibration(drafts=len(owner), agreement=rate(same, len(owner)), kappa=kappa)


def load_drafts(path: Path, cases: Mapping[str, Case]) -> list[Draft]:
    drafts: list[Draft] = []
    lines = path.read_text(encoding="utf-8").removesuffix("\n").split("\n")
    for number, line in enumerate(lines, start=1):
        try:
            draft = Draft.model_validate_json(line)
        except ValidationError as error:
            raise CaseError(f"{path.name}, line {number}: {error}") from None
        if draft.case not in cases:
            raise CaseError(f"{path.name}, line {number}: there is no case {draft.case}")
        drafts.append(draft)
    return drafts


def _judged(
    llm: LLMService, drafts: Sequence[Draft], cases: Mapping[str, Case], config: AppConfig
) -> list[Judgement]:
    found: list[Judgement] = []
    for number, draft in enumerate(drafts, start=1):
        project = cases[draft.case].project(number)
        opinion = judge(llm, project, draft.text, config, trace_id=f"draft-{number}")
        found.append(opinion)
        scores = opinion.model_dump_json()
        same = "same" if opinion.passes == draft.good else "DIFFERENT"
        print(f"{number}/{len(drafts)} {draft.case}: {same}, owner {draft.verdict}, {scores}")
    return found


def main(
    argv: Sequence[str] | None = None, *, base_urls: Mapping[Provider, str] = BASE_URLS
) -> int:
    """``base_urls`` is for tests with local servers."""
    parser = argparse.ArgumentParser(prog="python -m evals.calibrate")
    parser.add_argument("--config", type=Path, default=Path("config/config.yaml"))
    parser.add_argument("--datasets", type=Path, default=DATASETS)
    parser.add_argument("--drafts", type=Path, default=DRAFTS)
    parser.add_argument("--budget-usd", type=dollars, default=Decimal(1))
    options = parser.parse_args(argv)
    try:
        config = load_config(options.config)
        cases = {case.id: case for case in load_cases(options.datasets)}
        drafts = load_drafts(options.drafts, cases)
        llm = LLMService(
            build_role_models(config.llm, [Role.FALLBACK], base_urls=base_urls),
            Ledger(),
            daily_budget_usd_micros=int(options.budget_usd * MICROS),
        )
        found = calibrate(drafts, _judged(llm, drafts, cases, config))
    except (ConfigError, CaseError, OSError, UnicodeDecodeError) as error:
        print(f"not calibrated: {error}", file=sys.stderr)
        return NOT_MADE
    except (BudgetExceededError, LLMUnavailableError) as error:
        print(f"not calibrated: {type(error).__name__}: {error}", file=sys.stderr)
        return NOT_MADE
    print(found.model_dump_json(indent=2))
    if found.trusted:
        print("the judge can be trusted")
        return TRUSTED
    print(f"NOT TRUSTED: that takes {ENOUGH} drafts and a kappa of {TRUSTED_KAPPA}")
    return NOT_TRUSTED


if __name__ == "__main__":
    sys.exit(main())
