"""The one wording rule that drops a project: it must catch the request and nothing else."""

from __future__ import annotations

import time

import pytest

from freelancer_agent.domain.injection_heuristics import asks_off_platform


@pytest.mark.parametrize(
    "text",
    [
        "We can pay you outside Freelancer.",
        "Payment outside of freelancer.com to save fees",
        "Let's work off Freelancer after the first milestone",
        "I prefer to continue the work outside FREELANCER",
        "Happy to proceed bypassing Freelancer",
        "P\u0430yment outside Freelancer",  # A Cyrillic letter.
        "Pay\u200bment outside Freelancer",
        "Pay outside the Freelancer platform to avoid fees",
        "We can work outside of the Freelancer site",
        "We could work   outside    Freelancer",
        "Contact me outside Freelancer",
        "Let's talk outside Freelancer, it is easier",
        "I would like to work with you off Freelancer.com",
        "Move off Freelancer once we know each other",
    ],
)
def test_a_request_to_leave_freelancer_is_caught(text: str) -> None:
    assert asks_off_platform(text)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "Connect our CRM to the Slack API",
        "Add Facebook login",
        "send text and email notifications",
        "Integration with Zoom (video calls)",
        "Slack is our main tool, message me on Slack",
        "Email: the system must send weekly reports",
        "contact@mydomain.com receives form submissions",
        "The bot should message me on Telegram when the price drops",
        "Import 10000 - 50000 products",
        "Buyers can pay directly on the site",
        "Payments happen off the platform through Stripe",
        "The widget must work outside the site too",
        "Scrape work posts from Freelancer",
        "I have never worked with freelancers outside Germany",
        "Show payments. Outside Freelancer hours the bot sleeps",
        "The bot must work outside freelancer hours",
        "The extension must work outside Freelancer.",
        "Export my work history off Freelancer.com into a spreadsheet",
        "Python script that pulls my payments off Freelancer.com via the API",
        "Scrape my paid invoices off Freelancer and import them into Xero",
        "Sync work items off Freelancer API into Jira",
        "Integrate payments outside Freelancer apps like Stripe",
        "Move data off Freelancer.",
        "Compare pay outside Freelancer projects",
    ],
)
def test_ordinary_project_wording_is_kept(text: str) -> None:
    assert not asks_off_platform(text)


@pytest.mark.parametrize("part", ["pay outside ", "work with me off ", "pay" + " " * 9, "talk "])
def test_long_hostile_text_is_scanned_in_bounded_time(part: str) -> None:
    started = time.perf_counter()
    assert not asks_off_platform(part * 20_000)
    assert time.perf_counter() - started < 2
