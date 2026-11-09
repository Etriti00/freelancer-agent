from __future__ import annotations

from dataclasses import replace
from decimal import Decimal

import pytest

from freelancer_agent.domain.pricing_policy import PricingContext, ProjectType
from freelancer_agent.domain.selection import (
    BidBudget,
    Candidate,
    ProjectFacts,
    SkipReason,
    drafting_slots,
    fit_score,
    prefilter,
    select_for_drafting,
    skill_overlap,
)
from tests.fixtures.config_factory import make_config

CONFIG = make_config()  # caps: 2 per run, 4 per day, 1 in reserve, allowance 6
D = Decimal


class TestDraftingSlots:
    @pytest.mark.parametrize(
        ("remaining", "pending", "today", "expected"),
        [
            (6, 0, 0, 2),  # fresh allowance: limited by the per run cap
            (2, 0, 0, 1),  # one bid must stay in reserve
            (3, 1, 0, 1),  # a pending draft will consume a bid if approved
            (2, 1, 0, 0),
            (6, 0, 3, 1),  # daily cap almost used
            (6, 0, 4, 0),
            (0, 0, 0, 0),
            (1, 3, 9, 0),  # never negative
        ],
    )
    def test_slots_respect_bids_reserve_pending_and_daily_cap(
        self, remaining: int, pending: int, today: int, expected: int
    ) -> None:
        budget = BidBudget(remaining_bids=remaining, drafts_pending=pending, drafted_today=today)
        assert drafting_slots(budget, CONFIG.caps) == expected


class TestSkillOverlap:
    def test_share_of_project_skills_the_owner_has(self) -> None:
        assert skill_overlap(frozenset({13, 77}), frozenset({13, 9})) == D("0.5")

    def test_project_without_skills_has_no_overlap(self) -> None:
        assert skill_overlap(frozenset(), frozenset({13})) == D(0)


def facts(**changes: object) -> ProjectFacts:
    base = ProjectFacts(
        project_id=1,
        pricing=PricingContext(ProjectType.FIXED, "USD", D(1), D(50), D(150)),
        skill_ids=frozenset({13, 77}),
        bid_count=10,
        language="en",
        client_country="DE",
        already_bid=False,
    )
    return replace(base, **changes)  # pyright: ignore[reportArgumentType]


class TestPrefilter:
    def test_good_small_project_is_kept(self) -> None:
        assert prefilter(facts(), CONFIG) is None

    @pytest.mark.parametrize(
        ("changes", "reason"),
        [
            ({"already_bid": True}, SkipReason.ALREADY_BID),
            ({"language": "de"}, SkipReason.LANGUAGE),
            ({"client_country": "XX"}, SkipReason.EXCLUDED_COUNTRY),
            ({"skill_ids": frozenset({77, 78})}, SkipReason.NO_SKILL_OVERLAP),
            ({"bid_count": 41}, SkipReason.TOO_MANY_BIDS),
            (
                {"pricing": PricingContext(ProjectType.FIXED, "USD", D(1), D(5), D("19.99"))},
                SkipReason.BUDGET_BELOW_MIN,
            ),
            (
                {"pricing": PricingContext(ProjectType.FIXED, "USD", D(1), D(750), D(1500))},
                SkipReason.BUDGET_ABOVE_MAX,
            ),
            (
                {"pricing": PricingContext(ProjectType.HOURLY, "USD", D(1), D(8), D(15))},
                SkipReason.FLOOR_ABOVE_CEILING,
            ),
        ],
    )
    def test_skip_reasons(self, changes: dict[str, object], reason: SkipReason) -> None:
        assert prefilter(facts(**changes), CONFIG) is reason

    def test_floor_equal_to_ceiling_is_kept(self) -> None:
        # 20 USD max gives a 30 USD ceiling, exactly the 30 USD minimum: one valid price.
        edge = PricingContext(ProjectType.FIXED, "USD", D(1), D(15), D(20))
        assert prefilter(facts(pricing=edge), CONFIG) is None

    def test_floor_above_ceiling_inside_a_wider_budget_window(self) -> None:
        # With a lower budget window, a 19 USD project passes it but its 28.50 USD
        # ceiling cannot pay the 30 USD minimum.
        config = make_config(discovery={"min_budget_usd": 10})
        tight = PricingContext(ProjectType.FIXED, "USD", D(1), D(15), D(19))
        assert prefilter(facts(pricing=tight), config) is SkipReason.FLOOR_ABOVE_CEILING

    def test_budget_window_is_checked_in_usd(self) -> None:
        inr = PricingContext(ProjectType.FIXED, "INR", D("0.010669"), D(1500), D(12500))
        assert prefilter(facts(pricing=inr), CONFIG) is None  # about 16 to 133 USD

    def test_hourly_project_skips_total_budget_window(self) -> None:
        hourly = PricingContext(ProjectType.HOURLY, "USD", D(1), D(15), D(19))
        assert prefilter(facts(pricing=hourly), CONFIG) is None  # ceiling 28.50 >= 25

    def test_already_bid_wins_over_other_reasons(self) -> None:
        assert prefilter(facts(already_bid=True, language="de"), CONFIG) is SkipReason.ALREADY_BID


def cand(project_id: int, fit: int, overlap: str = "1", bids: int = 10, age: int = 1) -> Candidate:
    return Candidate(project_id, fit, D(overlap), bids, D(age))


class TestSelection:
    def test_fit_score_blends_llm_and_skill_overlap(self) -> None:
        assert fit_score(cand(1, 80, overlap="0.5")) == D("72.5")

    def test_below_threshold_is_never_selected(self) -> None:
        assert select_for_drafting([cand(1, 50, overlap="0.2")], 2, CONFIG) == []

    def test_no_slots_means_no_drafts(self) -> None:
        assert select_for_drafting([cand(1, 95)], 0, CONFIG) == []

    def test_fewer_competitors_rank_first_and_slots_limit_output(self) -> None:
        crowded, quiet, middle = cand(1, 90, bids=39), cand(2, 90, bids=2), cand(3, 90, bids=15)
        chosen = select_for_drafting([crowded, quiet, middle], 2, CONFIG)
        assert [c.project_id for c in chosen] == [2, 3]

    def test_ties_break_by_project_id_for_determinism(self) -> None:
        chosen = select_for_drafting([cand(9, 90), cand(4, 90)], 2, CONFIG)
        assert [c.project_id for c in chosen] == [4, 9]

    @pytest.mark.parametrize(
        ("fit", "overlap", "bids", "age"),
        [(101, "1", 0, 0), (50, "1.5", 0, 0), (50, "1", -1, 0), (50, "1", 0, -2)],
    )
    def test_invalid_candidates_are_rejected(
        self, fit: int, overlap: str, bids: int, age: int
    ) -> None:
        with pytest.raises(ValueError, match="must"):
            Candidate(1, fit, D(overlap), bids, D(age))
