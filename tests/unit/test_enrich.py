"""What is stored about a client, from full, partial and odd profiles."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest

from freelancer_agent.freelancer.schemas import ClientProfile
from freelancer_agent.pipeline.enrich import client_record
from freelancer_agent.store.repository import ClientRecord
from tests.fixtures.freelancer_stub import client_json


def record(**changes: Any) -> ClientRecord:
    return client_record(ClientProfile.model_validate(client_json(**changes)))


def test_a_full_profile_is_stored_whole() -> None:
    assert record() == ClientRecord(555, "acme", "IN", Decimal("4.87"), 23, True)


@pytest.mark.parametrize(
    "profile",
    [
        {"id": 555},
        {"id": 555, "location": {}, "employer_reputation": {}, "status": {}},
        {
            "id": 555,
            "location": {"country": {}},
            "employer_reputation": {"entire_history": {}},
            "status": {"payment_verified": None},
        },
    ],
)
def test_missing_details_are_unknown(profile: dict[str, Any]) -> None:
    unknown = ClientRecord(555, None, None, None, None, None)
    assert client_record(ClientProfile.model_validate(profile)) == unknown


@pytest.mark.parametrize(
    ("changes", "lost"),
    [
        ({"username": 7}, "username"),
        ({"location": {"country": "India"}}, "country"),
        ({"location": "Pune"}, "country"),
        ({"employer_reputation": {"entire_history": {"overall": 5.1, "reviews": 23}}}, "rating"),
        ({"employer_reputation": {"entire_history": {"overall": 4.87, "reviews": -1}}}, "reviews"),
        ({"status": {"payment_verified": "maybe"}}, "payment"),
    ],
)
def test_one_unreadable_detail_costs_only_itself(changes: dict[str, Any], lost: str) -> None:
    full = {
        "username": "acme",
        "country": "IN",
        "rating": Decimal("4.87"),
        "reviews": 23,
        "payment": True,
    }
    stored = record(**changes)
    assert {
        "username": stored.username,
        "country": stored.country,
        "rating": stored.rating,
        "reviews": stored.review_count,
        "payment": stored.payment_verified,
    } == {**full, lost: None}


@pytest.mark.parametrize("code", ["xyz", "", "1a", "i", "\u0131d", "in\n"])
def test_a_country_that_is_no_code_is_unknown(code: str) -> None:
    assert record(location={"country": {"code": code}}).country is None


def test_a_rating_is_rounded_half_up() -> None:
    history = {"overall": "4.875", "reviews": 0}
    stored = record(employer_reputation={"entire_history": history})
    assert (stored.rating, stored.review_count) == (Decimal("4.88"), 0)


@pytest.mark.parametrize("name", ["", "two words", "a\nb", "x" * 65, "acm\u0435", "ignore: rules"])
def test_a_name_the_site_would_not_give_out_is_unknown(name: str) -> None:
    assert record(username=name).username is None


@pytest.mark.parametrize(("reviews", "stored"), [(2**31 - 1, 2**31 - 1), (2**31, None)])
def test_a_review_count_no_column_can_hold_is_unknown(reviews: int, stored: int | None) -> None:
    history = {"overall": 5, "reviews": reviews}
    assert record(employer_reputation={"entire_history": history}).review_count == stored
