"""The owner's alerts after a run."""

from __future__ import annotations

from typing import Any

import pytest

from freelancer_agent.domain.text_scan import utf16_length
from freelancer_agent.telegram.alerts import (
    MAX_FAULTS,
    MAX_PROJECTS,
    RunReport,
    SubmitNews,
    cards_failed_alert,
    event_alert,
    rejected_actor_alert,
    run_alert,
    submit_alert,
    submit_failed_alert,
)
from freelancer_agent.telegram.render import MAX_MESSAGE_UNITS, StatusNote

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
        ({"no_drafts": True}, "No new draft for 48 hours: check the skill ids and filters"),
        ({"capped": True}, "Project search was cut at the configured maximum"),
        ({"token_refused": True}, "Freelancer token rejected, rotate it"),
        (
            {"faults": {"b:1": 3, "a:401": 1, "c:1": 2}},
            "Problems in this run: b:1 x3, a:401, c:1 x2",
        ),
    ],
)
def test_each_fact_has_its_own_line(report: dict[str, Any], line: str) -> None:
    assert text(**report) == line


def test_a_project_is_named_once() -> None:
    assert text(unconfirmed_projects=(7, 7)) == "Could not confirm bid for #7, check Freelancer"


def test_all_facts_keep_their_order_and_the_link_comes_last() -> None:
    assert text(
        "store:57014",
        URL,
        unconfirmed_projects=(1, 2),
        faults={"project:401": 1},
        token_refused=True,
        capped=True,
        budget_reached=True,
        no_drafts=True,
        allowance_unknown=True,
    ) == "\n".join(
        [
            "Hourly run failed: store:57014",
            "Could not confirm bid for #1, check Freelancer",
            "Could not confirm bid for #2, check Freelancer",
            "Freelancer token rejected, rotate it",
            "Daily LLM budget reached: no new drafts until tomorrow",
            "No new draft for 48 hours: check the skill ids and filters",
            "Bid allowance could not be read: no new drafts this run",
            "Project search was cut at the configured maximum",
            "Problems in this run: project:401",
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
    faults = [f"f:{n}" for n in range(MAX_FAULTS + extra)]
    assert text(faults=dict.fromkeys(faults, 1)) == (
        "Problems in this run: " + ", ".join(faults[:MAX_FAULTS]) + end
    )


def test_the_longest_alert_fits_one_message() -> None:
    faults = {f"{n:03}".ljust(128, "f"): 99_999 for n in range(100)}
    longest = text(
        "x" * 128,
        f"https://github.com/{'o' * 64}/{'r' * 100}/actions/runs/{'9' * 19}",
        unconfirmed_projects=tuple(range(2**63 - 100, 2**63)),
        faults=faults,
        token_refused=True,
        capped=True,
        budget_reached=True,
        no_drafts=True,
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
        {"faults": {"free text": 1}},
        {"faults": {"": 1}},
        {"unconfirmed_projects": (0,)},
        {"unconfirmed_projects": (2**63,)},
        {"unconfirmed_projects": (True,)},
        {"faults": {"a:1": 0}},
        {"faults": {"a:1": 100_000}},
        {"faults": {"a:1": True}},
        {"run_url": "http://github.com/a/b/actions/runs/1"},
        {"run_url": "https://github.com.evil.example/a/b/actions/runs/1"},
        {"run_url": "https://github.com/a/b/issues/1"},
        {"run_url": URL + "/x"},
    ],
)
def test_anything_but_codes_numbers_and_our_link_is_refused(report: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="must be"):
        text(**report)


def test_a_report_does_not_change_after_its_check() -> None:
    faults = {"a:1": 1}
    report = RunReport("ok", None, faults=faults)
    faults["free text"] = 1
    card = run_alert(report)
    assert card is not None
    assert card.text == "Problems in this run: a:1"


@pytest.mark.parametrize("url", [None, URL])
def test_an_unfinished_event_says_what_to_do_next(url: str | None) -> None:
    card = event_alert("prompt:api_403", url)
    assert card.buttons == ()
    assert card.text == (
        "A tap or message was not finished: prompt:api_403\n"
        "It may not be saved. Send /status to check."
        " If the card still has buttons, you can tap again."
    ) + ("" if url is None else f"\nRun: {url}")


@pytest.mark.parametrize(
    ("actor", "named"),
    [
        ("some-user", "some-user"),
        ("relay[bot]", "relay[bot]"),
        ("", "an unknown account"),
        ("two words", "an unknown account"),
        ("line\nbreak", "an unknown account"),
        ("user\n", "an unknown account"),
        ("[bot]", "an unknown account"),
        ("a" * 200, "an unknown account"),
    ],
)
def test_a_stranger_is_named_only_if_it_can_be_a_login(actor: str, named: str) -> None:
    text = rejected_actor_alert(actor, URL).text
    assert text.startswith(f"A job was started by {named}, not by the Telegram relay")
    assert text.endswith(f"\nRun: {URL}")


@pytest.mark.parametrize("code", ["", "free text", "a\nb", "a" * 129])
def test_an_event_alert_takes_only_a_short_code(code: str) -> None:
    with pytest.raises(ValueError, match="short code"):
        event_alert(code, URL)


@pytest.mark.parametrize(
    "url",
    ["", "https://evil.example/1", f"{URL}?x=1", f"{URL}\nmore", URL.replace("https", "http")],
)
def test_only_the_link_of_a_run_is_shown(url: str) -> None:
    with pytest.raises(ValueError, match="link of an Actions run"):
        event_alert("a:1", url)
    with pytest.raises(ValueError, match="link of an Actions run"):
        rejected_actor_alert("some-user", url)


@pytest.mark.parametrize("news", [*SubmitNews, *StatusNote])
def test_a_submit_alert_names_the_bid_and_fits(news: SubmitNews | StatusNote) -> None:
    card = submit_alert(5, news, URL, answer="A" * 100)
    assert card.text.startswith("Bid for #5: ")
    assert card.text.endswith(f"\nRun: {URL}")
    assert "{" not in card.text
    assert utf16_length(card.text) <= 400


def test_a_refused_bid_is_shown_with_the_answer() -> None:
    text = submit_alert(5, SubmitNews.REFUSED, None, answer="ProjectExceptionCodes.X").text
    assert text == (
        "Bid for #5: Freelancer refused it (ProjectExceptionCodes.X). It is not tried again."
    )


def test_a_refusal_without_an_answer_is_shown_as_unknown() -> None:
    text = submit_alert(5, SubmitNews.REFUSED, None).text
    assert text == "Bid for #5: Freelancer refused it (unknown). It is not tried again."


def test_a_note_its_card_could_not_show_is_told_as_it_is() -> None:
    text = submit_alert(5, StatusNote.REFUSED, None).text
    assert text == f"Bid for #5: {StatusNote.REFUSED.value}. The card may not show this."


@pytest.mark.parametrize("project_id", [0, -1, 2**63, True])
def test_a_submit_alert_needs_a_project_id(project_id: int) -> None:
    with pytest.raises(ValueError, match="positive bigint"):
        submit_alert(project_id, SubmitNews.PRICE, URL)


@pytest.mark.parametrize("code", ["", "free text", "a\nb", "a" * 129])
def test_submit_alerts_take_only_short_codes(code: str) -> None:
    with pytest.raises(ValueError, match="short code"):
        submit_alert(5, SubmitNews.REFUSED, URL, answer=code)
    with pytest.raises(ValueError, match="short code"):
        submit_failed_alert(code, URL)
    with pytest.raises(ValueError, match="short code"):
        cards_failed_alert(["card:ok", code], URL)


def test_a_submit_that_broke_off_says_nobody_knows() -> None:
    assert submit_failed_alert("OSError:7", URL).text == (
        "An approved bid may or may not have been sent: OSError:7\n"
        f"It is checked again soon. Do not bid by hand.\nRun: {URL}"
    )


def test_an_hourly_run_tells_of_a_cancelled_draft_apart_from_its_problems() -> None:
    card = run_alert(RunReport("ok", None, faults={"notice:http_502": 1, "a": 2}))
    assert card is not None
    problems, cancelled, nothing = card.text.split("\n")
    assert problems == "Problems in this run: a x2"
    assert cancelled.startswith("A draft was cancelled")
    assert cancelled.endswith("was not sent: notice:http_502")
    assert nothing == "Nothing was submitted."
    alone = run_alert(RunReport("ok", None, faults={"notice:http_502": 1}))
    assert alone is not None
    assert "Problems" not in alone.text


def test_missing_cards_and_untold_cancellations_are_told_apart() -> None:
    missing = "The card of a new draft may be missing: card:send_failed:http_502\n"
    untold = "the message about it was not sent: notice:http_502\nNothing was submitted.\n"
    both = cards_failed_alert(["notice:http_502", "card:send_failed:http_502"], URL).text
    assert both.startswith(missing)
    assert untold in both
    assert "sends it" not in cards_failed_alert(["notice:http_502"], URL).text
    with pytest.raises(ValueError, match="short code"):
        cards_failed_alert([], URL)
