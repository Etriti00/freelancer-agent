"""The limits of one paid call from the laptop."""

from __future__ import annotations

import time
from pathlib import Path
from typing import cast

import pytest

from freelancer_agent.config import load_config
from freelancer_agent.llm.service import Allowance, LLMService
from freelancer_agent.mcp_server.analysing import MAX_SECONDS, for_one_call, refusing
from freelancer_agent.mcp_server.proposing import RefusedError

CONFIG = load_config(Path("config/config.yaml"))  # 2 dollars a day, 0.50 for one run.


class Models:
    def within(self, allowance: Allowance) -> Allowance:
        return allowance


def allowance(spent: int) -> Allowance:
    return cast("Allowance", for_one_call(cast("LLMService", Models()), CONFIG, spent=spent))


@pytest.mark.parametrize(("spent", "left"), [(0, 500_000), (500_000, 500_000), (999_999, 1)])
def test_a_call_gets_one_run_but_never_more_than_the_half_that_is_left(
    spent: int, left: int
) -> None:
    assert allowance(spent).budget_usd_micros == left


def test_without_anything_left_no_call_starts() -> None:
    with pytest.raises(RefusedError, match="its half of the budget"):
        allowance(1_000_000)


def test_a_call_that_takes_too_long_ends(monkeypatch: pytest.MonkeyPatch) -> None:
    now = 100.0
    monkeypatch.setattr(time, "monotonic", lambda: now)
    given = allowance(0)
    now += MAX_SECONDS - 1
    given.check()
    now += 1
    with pytest.raises(RefusedError, match="the models took too long"), refusing():
        given.check()
