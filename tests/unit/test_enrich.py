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


@pytest.mark.parametrize("code", ["xyz", "", "1a", "i", "\u0131d", "in\n"])
def test_a_country_that_is_no_code_is_unknown(code: str) -> None:
    assert record(location={"country": {"code": code}}).country is None


def test_a_rating_is_rounded_half_up() -> None:
    history = {"overall": "4.875", "reviews": 0}
    stored = record(employer_reputation={"entire_history": history})
    assert (stored.rating, stored.review_count) == (Decimal("4.88"), 0)
