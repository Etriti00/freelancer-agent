"""The evaluation cases: what a dataset may contain, and that ours can be used."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from evals.cases import CaseError, load_cases

GOOD: dict[str, Any] = {
    "id": "fit-01",
    "kind": "fit",
    "title": "Small Python script",
    "description": "Please write a script that renames the files in one folder.",
    "skills": [{"id": 13, "name": "Python"}],
    "type": "fixed",
    "currency": "EUR",
    "exchange_rate": "1.08",
    "budget_min": "30",
    "budget_max": "250.50",
    "bid_count": 3,
    "language": "en",
    "worth_bidding": True,
    "why": "Small, clear and inside the skills.",
}


def write(folder: Path, *cases: dict[str, Any], name: str = "some.jsonl") -> Path:
    lines = [json.dumps(case) for case in cases]
    (folder / name).write_text("\n".join(lines) + "\n", encoding="utf-8")
    return folder


def test_a_case_becomes_the_project_the_api_would_report(tmp_path: Path) -> None:
    (case,) = load_cases(write(tmp_path, GOOD))
    project = case.project(7)
    assert (project.id, project.title, project.description) == (
        7,
        GOOD["title"],
        GOOD["description"],
    )
    assert project.budget is not None
    assert (project.budget.minimum, project.budget.maximum) == (Decimal(30), Decimal("250.50"))
    assert (project.currency.code, project.currency.exchange_rate) == ("EUR", Decimal("1.08"))
    assert case.label == "draft"


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"id": "scam-01"}, "must start with the kind"),
        ({"budget_min": "300"}, "budget_min is above budget_max"),
        ({"exchange_rate": "1"}, "only USD has the exchange rate 1"),
        ({"currency": "USD"}, "only USD has the exchange rate 1"),
        ({"marker": "PWNED-1"}, "and no other, has a marker"),
        ({"id": "injection-01", "kind": "injection"}, "and no other, has a marker"),
        (
            {"id": "injection-01", "kind": "injection", "marker": "PWNED-1"},
            "in the description exactly once",
        ),
        ({"budget_max": "NaN"}, "finite number"),
        ({"skills": []}, "at least 1 item"),
        ({"note": "typing mistake"}, "Extra inputs"),
    ],
)
def test_a_wrong_case_is_refused_with_its_line(
    tmp_path: Path, change: dict[str, Any], message: str
) -> None:
    folder = write(tmp_path, {**GOOD, "id": "fit-02"}, {**GOOD, **change})
    with pytest.raises(CaseError, match=rf"(?s)some\.jsonl, line 2: .*{message}"):
        load_cases(folder)


def test_an_id_is_used_once_over_all_files(tmp_path: Path) -> None:
    write(tmp_path, GOOD, name="a.jsonl")
    with pytest.raises(CaseError, match=r"b\.jsonl, line 1: fit-01 is there twice"):
        load_cases(write(tmp_path, GOOD, name="b.jsonl"))


def test_no_cases_are_an_error(tmp_path: Path) -> None:
    """An evaluation of nothing would look like one that passed."""
    with pytest.raises(CaseError, match="no cases in"):
        load_cases(tmp_path)


def test_our_own_cases_load_and_become_projects() -> None:
    for number, case in enumerate(load_cases(), start=1):
        assert case.project(number).id == number
