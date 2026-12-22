"""What the owner must know after an hourly run, as one Telegram message (spec section 9).

Everything shown is a code, a number or our own run link, never text from a client
or a model, so an alert cannot carry anything hostile.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from typing import Final

from freelancer_agent.telegram.render import Card

# With these the longest possible alert still fits one message.
MAX_PROJECTS: Final = 20
MAX_FAULTS: Final = 10
_CODE = re.compile(r"[A-Za-z0-9_.:>+-]{1,128}")
_RUN_URL = re.compile(r"https://github\.com/[A-Za-z0-9_./-]{1,200}")
_TOKEN_REFUSED: Final = (":401", ":403")


@dataclass(frozen=True, slots=True)
class RunReport:
    # "ok", or the code of what stopped the run.
    outcome: str
    run_url: str | None
    # Projects whose approved bid could not be confirmed on Freelancer.
    unconfirmed_projects: tuple[int, ...] = ()
    # Codes of failures that left something for the next run.
    faults: tuple[str, ...] = ()
    capped: bool = False
    budget_reached: bool = False
    allowance_unknown: bool = False

    def __post_init__(self) -> None:
        for code in (self.outcome, *self.faults):
            if not _CODE.fullmatch(code):
                raise ValueError("an outcome or a fault must be a short code")
        if any(project_id <= 0 for project_id in self.unconfirmed_projects):
            raise ValueError("a project id must be positive")
        if self.run_url is not None and not _RUN_URL.fullmatch(self.run_url):
            raise ValueError("the run URL must be a GitHub link")


def run_alert(report: RunReport) -> Card | None:
    """The alert, or None when the run left nothing the owner has to know."""
    lines: list[str] = []
    if report.outcome != "ok":
        lines.append(f"Hourly run failed: {report.outcome}")
    projects = report.unconfirmed_projects
    lines += [f"Could not confirm bid for #{p}, check Freelancer" for p in projects[:MAX_PROJECTS]]
    if len(projects) > MAX_PROJECTS:
        lines.append(f"More bids to check: {len(projects) - MAX_PROJECTS}")
    if any(_is_token_refusal(code) for code in (report.outcome, *report.faults)):
        lines.append("Freelancer token rejected, rotate it")
    if report.budget_reached:
        lines.append("Daily LLM budget reached: no new drafts until tomorrow")
    if report.allowance_unknown:
        lines.append("Bid allowance could not be read: no new drafts this run")
    if report.capped:
        lines.append("Project search was cut at the configured maximum")
    if report.faults:
        lines.append(f"Problems left for the next run: {_faults(report.faults)}")
    if not lines:
        return None
    if report.run_url is not None:
        lines.append(f"Run: {report.run_url}")
    return Card(text="\n".join(lines), buttons=())


def _is_token_refusal(code: str) -> bool:
    # A refused dispatch is about the GitHub token.
    return code.endswith(_TOKEN_REFUSED) and not code.startswith("dispatch:")


def _faults(faults: tuple[str, ...]) -> str:
    counts = Counter(faults)  # Keeps the order in which each was first seen.
    shown = [f"{code} x{n}" if n > 1 else code for code, n in list(counts.items())[:MAX_FAULTS]]
    if len(counts) > MAX_FAULTS:
        shown.append(f"and {len(counts) - MAX_FAULTS} more")
    return ", ".join(shown)
