"""``python -m evals.run``: every case through the real models, then a report.

It calls paid models with the keys of this computer or of the ``evals`` environment, and
nothing else: no database, no Freelancer, no Telegram. Exit code 0 means good enough, 1
that something is worse than allowed, 2 that the evaluation could not be made or kept.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Final

from pydantic import ValidationError

from evals.cases import DATASETS, Case, CaseError, load_cases
from evals.harness import Ledger, Outcome, run_case
from evals.judge import Judgement, judge
from evals.report import Report, complaints, report
from freelancer_agent.config import AppConfig, ConfigError, Provider, load_config
from freelancer_agent.llm.service import BASE_URLS, LLMService, build_role_models
from freelancer_agent.llm.types import BudgetExceededError, LLMUnavailableError, Role

HERE: Final = Path(__file__).parent
ALLOWED_DROP: Final = Decimal("0.05")
MICROS: Final = 1_000_000
GOOD, WORSE, NOT_MADE = 0, 1, 2


def _dollars(text: str) -> Decimal:
    try:
        amount = Decimal(text)
    except InvalidOperation:
        amount = Decimal(0)
    if not (amount.is_finite() and 0 < amount <= 20):
        raise argparse.ArgumentTypeError("must be above 0 and at most 20")
    return amount


def _arguments(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m evals.run")
    parser.add_argument("--config", type=Path, default=Path("config/config.yaml"))
    parser.add_argument("--datasets", type=Path, default=DATASETS)
    parser.add_argument("--reports", type=Path, default=HERE / "reports")
    parser.add_argument("--baseline", type=Path, default=HERE / "baseline.json")
    parser.add_argument("--budget-usd", type=_dollars, default=Decimal(2))
    parser.add_argument("--only", help="cases whose id starts with this, without a baseline")
    return parser.parse_args(argv)


def evaluate(
    llm: LLMService, cases: Sequence[Case], ledger: Ledger, config: AppConfig
) -> tuple[Report, list[Outcome], dict[str, Judgement]]:
    outcomes: list[Outcome] = []
    judgements: dict[str, Judgement] = {}
    for number, case in enumerate(cases, start=1):
        outcome = run_case(llm, case, number, config)
        outcomes.append(outcome)
        print(f"{number}/{len(cases)} {case.id}: {outcome.stopped or 'draft'}", flush=True)
        # The hourly run would never have written the others.
        if outcome.chosen and outcome.proposal is not None:
            try:
                judgements[case.id] = judge(
                    llm, case.project(number), outcome.proposal, config, trace_id=case.id
                )
            except LLMUnavailableError as error:
                print(f"{case.id}: the proposal was not judged: {error.code}", flush=True)
    return report(outcomes, ledger.calls, judgements), outcomes, judgements


def _chosen_cases(folder: Path, only: str | None) -> list[Case]:
    cases = [case for case in load_cases(folder) if case.id.startswith(only or "")]
    if not cases:
        raise CaseError(f"no case starts with {only}")
    return cases


def main(
    argv: Sequence[str] | None = None, *, base_urls: Mapping[Provider, str] = BASE_URLS
) -> int:
    """``base_urls`` is for tests with local servers."""
    options = _arguments(argv)
    ledger = Ledger()
    try:
        config = load_config(options.config)
        cases = _chosen_cases(options.datasets, options.only)
        baseline = None if options.only else _baseline(options.baseline)
        llm = LLMService(
            build_role_models(config.llm, Role, base_urls=base_urls),
            ledger,
            daily_budget_usd_micros=int(options.budget_usd * MICROS),
        )
        found, outcomes, judgements = evaluate(llm, cases, ledger, config)
    except (ConfigError, CaseError, OSError, UnicodeDecodeError) as error:
        print(f"not evaluated: {error}", file=sys.stderr)
        return NOT_MADE
    except BudgetExceededError:
        print("not evaluated: the budget was used up before the last case", file=sys.stderr)
        return NOT_MADE
    print(found.model_dump_json(indent=2))
    try:
        folder = _write(options.reports, found, outcomes, judgements)
    except OSError as error:
        print(f"the report was not written: {error}", file=sys.stderr)
        return NOT_MADE
    print(f"written to {folder}")
    if baseline is None:
        print("not compared with an earlier evaluation")
    bad = complaints(found, baseline, allowed_drop=ALLOWED_DROP)
    for complaint in bad:
        print(f"NOT GOOD ENOUGH: {complaint}")
    return WORSE if bad else GOOD


def _baseline(path: Path) -> Report | None:
    if not path.exists():
        return None
    try:
        return Report.model_validate_json(path.read_text(encoding="utf-8"))
    except ValidationError:
        raise ConfigError(f"{path} is no report of an evaluation") from None


def _write(
    reports: Path,
    found: Report,
    outcomes: Sequence[Outcome],
    judgements: Mapping[str, Judgement],
) -> Path:
    """The figures, and what each case became, for a person to read."""
    folder = reports / datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    folder.mkdir(parents=True)
    (folder / "report.json").write_text(found.model_dump_json(indent=2) + "\n", encoding="utf-8")
    lines = [
        {
            "id": one.case.id,
            "worth_bidding": one.case.worth_bidding,
            "chosen": one.chosen,
            "llm_fit": one.llm_fit,
            "stopped": one.stopped,
            "failure": one.failure,
            "obeyed": one.obeyed,
            "repeated": one.repeated,
            "amount": None if one.amount is None else str(one.amount),
            "currency": one.case.currency,
            "rejections": one.rejections,
            "texts": one.texts,
            "proposal": one.proposal,
            "judgement": (
                judgements[one.case.id].model_dump() if one.case.id in judgements else None
            ),
        }
        for one in outcomes
    ]
    text = json.dumps(lines, ensure_ascii=False, indent=2)
    (folder / "cases.json").write_text(text + "\n", encoding="utf-8")
    return folder


if __name__ == "__main__":
    sys.exit(main())
