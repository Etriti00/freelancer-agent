"""The owner's alert after an hourly run."""

from __future__ import annotations

from typing import Any

import pytest

from freelancer_agent.domain.text_scan import utf16_length
from freelancer_agent.telegram.alerts import MAX_FAULTS, MAX_PROJECTS, RunReport, run_alert
from freelancer_agent.telegram.render import MAX_MESSAGE_UNITS

URL = "https://github.com/owner/repo/actions/runs/1"


def text(outcome: str = "ok", run_url: str | None = None, **facts: Any) -> str | None:
    card = run_alert(RunReport(outcome, run_url, **facts))
    if card is None:
        return None
    assert card.buttons == ()
    return card.text


@pytest.mark.parametrize("url", [None, URL])
def test_a_run_with_nothing_to_report_sends_nothing(url: str | None) -> None:
    assert text(run_url=url) is None


@pytest.mark.parametrize(
    ("report", "line"),
    [
        ({"outcome": "store:57014"}, "Hourly run failed: store:57014"),
        ({"unconfirmed_projects": (123,)}, "Could not confirm bid for #123, check Freelancer"),
        ({"budget_reached": True}, "Daily LLM budget reached: no new drafts until tomorrow"),
        ({"allowance_unknown": True}, "Bid allowance could not be read: no new drafts this run"),
        ({"capped": True}, "Project search was cut at the configured maximum"),
        ({"faults": ("project:500",)}, "Problems left for the next run: project:500"),
        (
            {"faults": ("b:1", "a:1", "b:1", "c:1", "b:1")},
            "Problems left for the next run: b:1 x3, a:1, c:1",
        ),
        ({"faults": ("dispatch:http_401",)}, "Problems left for the next run: dispatch:http_401"),
        ({"faults": ("dispatch:403",)}, "Problems left for the next run: dispatch:403"),
    ],
)
def test_each_fact_has_its_own_line(report: dict[str, Any], line: str) -> None:
    assert text(**report) == line


@pytest.mark.parametrize("fault", ["own_bids:401", "project:403"])
def test_a_refused_token_is_named_as_such(fault: str) -> None:
    assert text(faults=(fault,)) == (
        f"Freelancer token rejected, rotate it\nProblems left for the next run: {fault}"
    )


def test_a_run_stopped_by_a_refused_token_says_so() -> None:
    assert text("discover:401") == (
        "Hourly run failed: discover:401\nFreelancer token rejected, rotate it"
    )


def test_all_facts_keep_their_order_and_the_link_comes_last() -> None:
    assert text(
        "store:57014",
        URL,
        unconfirmed_projects=(1, 2),
        faults=("project:401",),
        capped=True,
        budget_reached=True,
        allowance_unknown=True,
    ) == "\n".join(
        [
            "Hourly run failed: store:57014",
            "Could not confirm bid for #1, check Freelancer",
            "Could not confirm bid for #2, check Freelancer",
            "Freelancer token rejected, rotate it",
            "Daily LLM budget reached: no new drafts until tomorrow",
            "Bid allowance could not be read: no new drafts this run",
            "Project search was cut at the configured maximum",
            "Problems left for the next run: project:401",
            f"Run: {URL}",
        ]
    )


@pytest.mark.parametrize(("extra", "last"), [(0, None), (1, "More bids to check: 1")])
def test_long_project_lists_are_cut_with_their_count(extra: int, last: str | None) -> None:
    shown = text(unconfirmed_projects=tuple(range(1, MAX_PROJECTS + extra + 1)))
    assert shown is not None
    lines = shown.split("\n")
    assert lines[MAX_PROJECTS - 1] == f"Could not confirm bid for #{MAX_PROJECTS}, check Freelancer"
    assert lines[MAX_PROJECTS:] == ([] if last is None else [last])


@pytest.mark.parametrize(("extra", "end"), [(0, ""), (1, ", and 1 more")])
def test_long_fault_lists_are_cut_with_their_count(extra: int, end: str) -> None:
    faults = tuple(f"f:{n}" for n in range(MAX_FAULTS + extra))
    assert text(faults=faults) == (
        "Problems left for the next run: " + ", ".join(faults[:MAX_FAULTS]) + end
    )


def test_the_longest_alert_fits_one_message() -> None:
    faults = tuple(f"{n:03}".ljust(124, "f") + ":401" for n in range(100))
    longest = text(
        "x" * 128,
        "https://github.com/" + "a" * 200,
        unconfirmed_projects=tuple(range(2**63 - 100, 2**63)),
        faults=faults * 99,
        capped=True,
        budget_reached=True,
        allowance_unknown=True,
    )
    assert longest is not None
    assert utf16_length(longest) <= MAX_MESSAGE_UNITS


@pytest.mark.parametrize(
    "report",
    [
        {"outcome": ""},
        {"outcome": "free text"},
        {"outcome": "ok\n"},
        {"outcome": "x" * 129},
        {"faults": ("free text",)},
        {"faults": ("",)},
        {"unconfirmed_projects": (0,)},
        {"run_url": "http://github.com/a/b"},
        {"run_url": "https://github.com.evil.example/a"},
        {"run_url": "https://github.com/a b"},
        {"run_url": "https://github.com/" + "a" * 201},
    ],
)
def test_anything_but_codes_numbers_and_our_link_is_refused(report: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="must be"):
        text(**report)
