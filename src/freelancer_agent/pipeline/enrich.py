"""Enrichment: what is read about a project's client before a draft (spec 4.5 step 7)."""

from __future__ import annotations

import re
from decimal import ROUND_HALF_UP, Decimal

from freelancer_agent.freelancer.schemas import ClientProfile
from freelancer_agent.store.repository import ClientRecord

_COUNTRY = re.compile(r"[A-Za-z]{2}")
# A name in any other shape is text a client wrote, not a name the site gave out.
_USERNAME = re.compile(r"[A-Za-z0-9_.-]{1,64}")
_CENT = Decimal("0.01")
_MAX_REVIEWS = 2**31 - 1  # What the column holds.


def client_record(profile: ClientProfile) -> ClientRecord:
    """The profile as it is stored; whatever the API left out, or sent in a shape we
    do not know, is None and shows as unknown on the card."""
    country = (
        profile.location.country.code if profile.location and profile.location.country else None
    )
    history = profile.employer_reputation.entire_history if profile.employer_reputation else None
    rating = history.overall if history else None
    reviews = history.reviews if history else None
    name = profile.username
    return ClientRecord(
        id=profile.id,
        username=name if name and _USERNAME.fullmatch(name) else None,
        country=country.upper() if country and _COUNTRY.fullmatch(country) else None,
        rating=None if rating is None else rating.quantize(_CENT, rounding=ROUND_HALF_UP),
        review_count=None if reviews is None or reviews > _MAX_REVIEWS else reviews,
        payment_verified=profile.status.payment_verified if profile.status else None,
    )
