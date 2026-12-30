"""``python -m evals.calibrate``: the judge against the owner, with a model that is a stub."""

from __future__ import annotations

import json
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from evals.calibrate import Calibration, Draft, calibrate, load_drafts, main
from evals.cases import Case, CaseError
from evals.judge import Judgement
from tests.e2e.test_eval_judge import MODEL, SCORES
from tests.e2e.test_pipeline_draft import GOOD as TEXT
from tests.fixtures.llm_stub import Reply, StubLLM, openai_error, output_text, response
from tests.unit.test_eval_cases import GOOD, write

ACCEPT = {"case": "fit-01", "text": TEXT, "verdict": "accept"}
REJECT = {**ACCEPT, "verdict": "reject", "reason": "Too general."}

type Run = Callable[..., int]


@pytest.fixture
def run(openai_stub: StubLLM, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Run:
    monkeypatch.setenv("FA_OPENAI_API_KEY", "test-key")
    (tmp_path / "cases").mkdir()
    write(tmp_path / "cases", GOOD)

    def run(drafts: list[dict[str, Any]], opinions: list[bool], *more: str) -> int:
        """``opinions``: whether the judge finds each draft good."""
        path = tmp_path / "drafts.jsonl"
        drafts = [one | {"text": f"{one['text']} {n}"} for n, one in enumerate(drafts)]
        path.write_text("\n".join(map(json.dumps, drafts)) + "\n", encoding="utf-8")
        texts = [json.dumps(SCORES | {"tone": 5 if good else 2}) for good in opinions]
        openai_stub.reply(
            MODEL, *(Reply(body=response(output_text(one), model=MODEL)) for one in texts)
        )
        given = [f"--datasets={tmp_path / 'cases'}", f"--drafts={path}", *more]
        return main(given, base_urls={"openai": f"{openai_stub.base_url}/v1"})

    return run


def test_a_judge_that_agrees_is_trusted(run: Run, capsys: pytest.CaptureFixture[str]) -> None:
    drafts = [ACCEPT] * 13 + [REJECT] * 12
    assert run(drafts, [True] * 13 + [False] * 12) == 0
    assert "the judge can be trusted" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("accepted", "rejected", "wrong"),
    [
        (12, 12, 0),  # One draft too few.
        (13, 12, 4),  # Kappa 0.68, though 84 percent are the same.
        (21, 9, 0),  # Too few that the owner turned down.
        (25, 0, 0),  # Nothing shows that it would find a bad one.
    ],
)
def test_a_judge_is_not_trusted_too_early(
    run: Run, capsys: pytest.CaptureFixture[str], accepted: int, rejected: int, wrong: int
) -> None:
    opinions = [True] * accepted + [False] * rejected
    opinions[:wrong] = [False] * wrong
    assert run([ACCEPT] * accepted + [REJECT] * rejected, opinions) == 1
    out = capsys.readouterr().out
    assert "NOT TRUSTED" in out
    assert out.count("DIFFERENT") == wrong


def test_the_limit_itself_is_enough() -> None:
    limit = Calibration(
        drafts=25,
        accepted=10,
        agreement=Decimal("0.85"),
        kappa=Decimal("0.7"),
        kappa_at_least=Decimal("0.4"),
    )
    assert limit.trusted
    for worse in ({"kappa": Decimal("0.69")}, {"kappa_at_least": Decimal("0.39")}, {"accepted": 9}):
        assert not limit.model_copy(update=worse).trusted


def test_the_lower_limit_of_kappa() -> None:
    good, bad = (Judgement.model_validate(SCORES | {"tone": tone}) for tone in (5, 2))
    labels = [Draft.model_validate(one) for one in [ACCEPT] * 10 + [REJECT] * 10]
    found = calibrate(labels, [good] * 9 + [bad] * 10 + [good])
    # Agreement 0.9 and chance 0.5: 0.8 - 1.96 * sqrt(0.9 * 0.1 / 20) / 0.5
    assert found.kappa == Decimal("0.8")
    assert found.kappa_at_least is not None
    assert found.kappa_at_least.quantize(Decimal("0.001")) == Decimal("0.537")


def test_a_text_that_is_there_twice_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "drafts.jsonl"
    path.write_text(f"{json.dumps(ACCEPT)}\n{json.dumps(REJECT)}\n", encoding="utf-8")
    with pytest.raises(CaseError, match="line 2: this text is there twice"):
        load_drafts(path, {"fit-01": Case.model_validate(GOOD)})


def test_a_draft_the_owner_would_change_is_not_good() -> None:
    edit = Draft.model_validate({**REJECT, "verdict": "edit"})
    assert (edit.good, Draft.model_validate(ACCEPT).good) == (False, True)


@pytest.mark.parametrize(
    ("draft", "why"),
    [
        ({**ACCEPT, "case": "fit-99"}, "drafts.jsonl, line 2: there is no case fit-99"),
        ({**REJECT, "reason": " "}, "needs a reason"),
        ({**ACCEPT, "verdict": None}, "line 2"),
    ],
)
def test_a_wrong_line_is_named_before_any_money_is_spent(
    run: Run, openai_stub: StubLLM, capsys: pytest.CaptureFixture[str], draft: Any, why: str
) -> None:
    assert run([ACCEPT, draft], [True]) == 2
    assert why in capsys.readouterr().err
    assert openai_stub.requests == []


def test_a_judge_that_does_not_answer_is_no_result(
    run: Run, openai_stub: StubLLM, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run([ACCEPT] * 2, [True], "--budget-usd=0.001") == 2
    assert run([ACCEPT], [True], f"--drafts={tmp_path / 'nowhere'}") == 2
    openai_stub.reply(MODEL, openai_error(400, "invalid_request_error"))
    given = [f"--datasets={tmp_path / 'cases'}", f"--drafts={tmp_path / 'drafts.jsonl'}"]
    assert main(given, base_urls={"openai": f"{openai_stub.base_url}/v1"}) == 2
    assert capsys.readouterr().err.count("not calibrated") == 3
