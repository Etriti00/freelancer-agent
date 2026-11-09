"""Content hash that binds an approval to the exact price, period and text shown.

An approval token stores this hash; the submit step recomputes it from the stored
revision and refuses to send if anything differs (ADR 0001, spec 4.4).
"""

from __future__ import annotations

import hashlib
import json
import unicodedata
from dataclasses import dataclass
from decimal import Decimal

from freelancer_agent.domain.pricing_policy import CENT

HASH_VERSION = 1


def normalize_text(text: str) -> str:
    """NFC normalize and unify line endings so equal looking text hashes equally."""
    return unicodedata.normalize("NFC", text.replace("\r\n", "\n").replace("\r", "\n"))


@dataclass(frozen=True, slots=True)
class ApprovedContent:
    """Every field the owner sees and approves on a card for one draft revision."""

    draft_id: str
    rev: int
    amount: Decimal
    currency: str
    period_days: int
    text: str

    def __post_init__(self) -> None:
        if not self.amount.is_finite() or self.amount != self.amount.quantize(CENT):
            raise ValueError("amount must be a finite value in whole cents")
        if self.rev < 1:
            raise ValueError("rev must be at least 1")

    def content_hash(self) -> str:
        """Hex SHA 256 over a canonical JSON encoding of every approved field."""
        canonical = json.dumps(
            {
                "v": HASH_VERSION,
                "draft_id": self.draft_id,
                "rev": self.rev,
                "amount": str(self.amount.quantize(CENT)),
                "currency": self.currency,
                "period_days": self.period_days,
                "text": normalize_text(self.text),
            },
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
