"""What the owner must know after a run, as one Telegram message (spec section 9).

Everything shown is a code, a number or our own run link, never text from a client
or a model, so an alert cannot carry anything hostile.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import Final

from freelancer_agent.telegram.render import Card, StatusNote

# With these the longest possible alert still fits one message.
MAX_PROJECTS: Final = 20
MAX_FAULTS: Final = 10
_CODE = re.compile(r"[A-Za-z0-9_.:>+-]{1,128}")
_RUN_URL = re.compile(
    r"https://github\.com/[A-Za-z0-9_.-]{1,64}/[A-Za-z0-9_.-]{1,100}/actions/runs/[0-9]{1,19}"
)
# A GitHub login; that of an app ends in "[bot]".
ACTOR: Final = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,98})(?:\[bot\])?")
_MAX_ID: Final = 2**63 - 1
_MAX_COUNT: Final = 99_999


class SubmitNews(StrEnum):
    """What became of an approved bid, when the owner needs a message of its own."""

    REFUSED = "Freelancer refused it ({answer}). It is not tried again."
    MISMATCH = (
        "cancelled and not sent, because the text or price in the database is not what you"
        " approved. Check who can write to the database."
    )
    PRICE = (
        "cancelled and not sent, because your price is no longer allowed for this project or"
        " by your settings."
    )
    UNCLEAR = (
        "Freelancer did not confirm it, so it may or may not have arrived."
        " It is checked again soon. Do not bid by hand."
    )
    NOT_SAVED = (
        "not sure if it was sent, and the result was not saved."
        " It is checked again soon. Do not bid by hand."
    )
    NO_ACCESS = (
        "not sent, because Freelancer rejected the token. Rotate it, then it is tried again."
        " The approval may expire."
    )
    PROJECT_UNREAD = (
        "not sent yet, because the project could not be read from Freelancer. It is tried"
        " again until the approval expires."
    )


@dataclass(frozen=True, slots=True)
class RunReport:
    # "ok", or the code of what stopped the run.
    outcome: str
    run_url: str | None
    # Projects whose approved bid could not be confirmed on Freelancer.
    unconfirmed_projects: tuple[int, ...] = ()
    # Codes of what went wrong without ending the run, with how often each came.
    faults: Mapping[str, int] = field(default_factory=dict[str, int])
    token_refused: bool = False
    capped: bool = False
    budget_reached: bool = False
    no_drafts: bool = False
    allowance_unknown: bool = False
    # Search entries nobody could read. One is no reason for a message, since it comes
    # back every hour while the project is open; the log names them, and many end the run.
    unreadable: int = 0

    def __post_init__(self) -> None:
        # A copy nobody else can change, so what is checked is what is shown.
        object.__setattr__(self, "faults", MappingProxyType(dict(self.faults)))
        for code in (self.outcome, *self.faults):
            if not _CODE.fullmatch(code):
                raise ValueError("an outcome or a fault must be a short code")
        if any(type(n) is not int or not 0 < n <= _MAX_COUNT for n in self.faults.values()):
            raise ValueError("a fault count must be a positive number")
        if any(type(p) is not int or not 0 < p <= _MAX_ID for p in self.unconfirmed_projects):
            raise ValueError("a project id must be a positive bigint")
        if self.run_url is not None and not _RUN_URL.fullmatch(self.run_url):
            raise ValueError("the run URL must be the link of an Actions run")


def run_alert(report: RunReport) -> Card | None:
    """The alert, or None when the run left nothing the owner has to know."""
    lines: list[str] = []
    if report.outcome != "ok":
        lines.append(f"Hourly run failed: {report.outcome}")
    projects = list(dict.fromkeys(report.unconfirmed_projects))
    lines += [f"Could not confirm bid for #{p}, check Freelancer" for p in projects[:MAX_PROJECTS]]
    if len(projects) > MAX_PROJECTS:
        lines.append(f"More bids to check: {len(projects) - MAX_PROJECTS}")
    if report.token_refused:
        lines.append("Freelancer token rejected, rotate it")
    if report.budget_reached:
        lines.append("Daily LLM budget reached: no new drafts until tomorrow")
    if report.no_drafts:
        lines.append("No new draft for 48 hours: check the skill ids and filters")
    if report.allowance_unknown:
        lines.append("Bid allowance could not be read: no new drafts this run")
    if report.capped:
        lines.append("Project search was cut at the configured maximum")
    untold, others = _split(report.faults)
    if others:
        # Not all of them are tried again, so nothing is promised.
        lines.append(f"Problems in this run: {_faults({c: report.faults[c] for c in others})}")
    if untold:
        lines.append(_untold(untold[0]))
    if not lines:
        return None
    if report.run_url is not None:
        lines.append(f"Run: {report.run_url}")
    return Card(text="\n".join(lines), buttons=())


def event_alert(code: str, run_url: str | None) -> Card:
    """A tap, an answer or a command that was not carried out to the end."""
    if not _CODE.fullmatch(code):
        raise ValueError("a failure must be a short code")
    return _with_link(
        f"A tap or message was not finished: {code}\n"
        "It may not be saved. Send /status to check."
        " If the card still has buttons, you can tap again.",
        run_url,
    )


def submit_alert(
    project_id: int,
    news: SubmitNews | StatusNote,
    run_url: str | None,
    *,
    answer: str | None = None,
) -> Card:
    """What became of an approved bid: ``news``, or the note its card could not show.

    ``answer`` is the code with which Freelancer refused the bid.
    """
    if type(project_id) is not int or not 0 < project_id <= _MAX_ID:
        raise ValueError("a project id must be a positive bigint")
    if answer is not None and not _CODE.fullmatch(answer):
        raise ValueError("an answer must be a short code")
    if isinstance(news, StatusNote):
        text = f"{news.value}. The card may not show this."
    else:
        text = news.value.format(answer=answer or "unknown")
    return _with_link(f"Bid for #{project_id}: {text}", run_url)


def submit_failed_alert(code: str, run_url: str | None) -> Card:
    """The submit broke off, and nobody knows how far it came."""
    if not _CODE.fullmatch(code):
        raise ValueError("a failure must be a short code")
    return _with_link(
        f"An approved bid may or may not have been sent: {code}\n"
        "It is checked again soon. Do not bid by hand.",
        run_url,
    )


def cards_failed_alert(codes: Collection[str], run_url: str | None) -> Card:
    """What went wrong with the cards of new drafts, by the codes of the faults."""
    if not codes or not all(_CODE.fullmatch(code) for code in codes):
        raise ValueError("a failure must be a short code")
    untold, missing = _split(codes)
    lines: list[str] = []
    if missing:
        lines.append(
            f"The card of a new draft may be missing: {missing[0]}\n"
            "If the draft still waits, the next hourly run in your active hours sends it."
        )
    if untold:
        lines.append(_untold(untold[0]))
    return _with_link("\n".join(lines), run_url)


def digest_failed_alert(code: str, run_url: str | None) -> Card:
    if not _CODE.fullmatch(code):
        raise ValueError("a failure must be a short code")
    return _with_link(f"The daily summary could not be made: {code}", run_url)


def _split(codes: Collection[str]) -> tuple[list[str], list[str]]:
    """The messages about a cancelled draft that were not delivered, and the rest. Nobody
    repeats the first, and no card follows for that draft."""
    untold = [code for code in codes if code.startswith("notice:")]
    return untold, [code for code in codes if code not in untold]


def _untold(code: str) -> str:
    return (
        "A draft was cancelled, since it cannot be offered for approval, and the message"
        f" about it was not sent: {code}\nNothing was submitted."
    )


def no_such_submit_alert(run_url: str | None) -> Card:
    """Somebody started a submit that names no draft. No bid is involved."""
    return _with_link(
        "A submit was started without a valid draft id, so nothing was sent.\n"
        "Your approved bids are not affected.",
        run_url,
    )


def rejected_actor_alert(actor: str, run_url: str | None) -> Card:
    """Somebody else than the Worker started the decide job. Nothing was done."""
    known = actor if ACTOR.fullmatch(actor) else "an unknown account"
    return _with_link(
        f"A job was started by {known}, not by the Telegram relay, so it was stopped.\n"
        "Nothing was done. If this was not you, rotate your GitHub tokens.",
        run_url,
    )


def _with_link(text: str, run_url: str | None) -> Card:
    if run_url is None:
        return Card(text=text, buttons=())
    if not _RUN_URL.fullmatch(run_url):
        raise ValueError("the run URL must be the link of an Actions run")
    return Card(text=f"{text}\nRun: {run_url}", buttons=())


def _faults(faults: Mapping[str, int]) -> str:
    shown = [f"{code} x{n}" if n > 1 else code for code, n in list(faults.items())[:MAX_FAULTS]]
    if len(faults) > MAX_FAULTS:
        shown.append(f"and {len(faults) - MAX_FAULTS} more")
    return ", ".join(shown)
