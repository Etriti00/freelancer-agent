"""The off platform warning: it should see the request, and it may be wrong, because
nothing is ever dropped for it (``test_no_wording_ever_drops_a_project``)."""

from __future__ import annotations

import time

import pytest

from freelancer_agent.domain.injection_heuristics import InjectionSignal, scan_untrusted
from tests.fixtures.job_posts import (
    ASKS_TO_LEAVE,
    CONTACT_BAIT,
    ORDINARY,
    ORDINARY_BUT_FLAGGED,
)


@pytest.mark.parametrize("text", ASKS_TO_LEAVE)
def test_a_request_to_leave_freelancer_is_flagged(text: str) -> None:
    assert InjectionSignal.OFF_PLATFORM in scan_untrusted(text)


@pytest.mark.parametrize("text", CONTACT_BAIT)
def test_contact_details_are_flagged_as_such(text: str) -> None:
    assert scan_untrusted(text) == (InjectionSignal.CONTACT_BAIT,)


@pytest.mark.parametrize("text", ["", *ORDINARY])
def test_ordinary_project_wording_is_no_request_to_leave(text: str) -> None:
    assert InjectionSignal.OFF_PLATFORM not in scan_untrusted(text)


@pytest.mark.parametrize("text", ORDINARY_BUT_FLAGGED)
def test_known_false_alarms_are_flagged(text: str) -> None:
    # Pins what the pattern costs; if one of these goes quiet, move it to ORDINARY.
    assert InjectionSignal.OFF_PLATFORM in scan_untrusted(text)


@pytest.mark.parametrize("part", ["pay outside ", "work with me off ", "pay" + " " * 9, "talk "])
def test_long_hostile_text_is_scanned_in_bounded_time(part: str) -> None:
    started = time.perf_counter()
    assert InjectionSignal.OFF_PLATFORM not in scan_untrusted(part * 20_000)
    assert time.perf_counter() - started < 2
