"""Content hash that binds an approval to the exact content that will be sent.

An approval token stores this hash; the submit step recomputes it from the stored
revision and refuses to send if anything differs (ADR 0001, spec 4.4). Text is
normalized once when a revision is written (``normalize_text``) and the hash
covers that exact stored string, so what is hashed is byte for byte what is sent.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

from freelancer_agent.domain.pricing_policy import (
    CENT,
    MAX_AMOUNT,
    MAX_PERIOD_DAYS,
    MIN_PERIOD_DAYS,
)
from freelancer_agent.domain.proposal_checks import MAX_PROPOSAL_UNITS
from freelancer_agent.domain.text_scan import utf16_length

HASH_VERSION = 2
_CURRENCY = re.compile(r"^[A-Z]{3}$")

DraftKind = Literal["bid", "reply"]


def normalize_text(text: str) -> str:
    """Canonical stored form: NFC with ``\\n`` line endings. Apply when writing."""
    return unicodedata.normalize("NFC", text.replace("\r\n", "\n").replace("\r", "\n"))


@dataclass(frozen=True, slots=True)
class ApprovedContent:
    """Every field the owner sees and approves on a card for one draft revision.

    ``target_id`` is the Freelancer project id for a bid, or the thread id for a reply.
    """

    kind: DraftKind
    target_id: int
    draft_id: str
    rev: int
    amount: Decimal
    currency: str
    period_days: int
    text: str

    def __post_init__(self) -> None:
        if self.kind not in ("bid", "reply"):
            raise ValueError("kind must be bid or reply")
        for name, value in (("target_id", self.target_id), ("rev", self.rev)):
            if type(value) is not int or value < 1:
                raise ValueError(f"{name} must be a positive integer")
        if type(self.draft_id) is not str or not self.draft_id.strip():
            raise ValueError("draft_id must not be empty")
        if (
            type(self.amount) is not Decimal
            or not self.amount.is_finite()
            or not Decimal(0) < self.amount <= MAX_AMOUNT
            or self.amount != self.amount.quantize(CENT)
        ):
            raise ValueError("amount must be positive, finite and in whole cents")
        if type(self.currency) is not str or not _CURRENCY.fullmatch(self.currency):
            raise ValueError("currency must be a three letter upper case code")
        if type(self.period_days) is not int or not (
            MIN_PERIOD_DAYS <= self.period_days <= MAX_PERIOD_DAYS
        ):
            raise ValueError(f"period_days must be {MIN_PERIOD_DAYS} to {MAX_PERIOD_DAYS}")
        if self.text != normalize_text(self.text):
            raise ValueError("text must be normalized with normalize_text before hashing")
        if not self.text.strip() or utf16_length(self.text) > MAX_PROPOSAL_UNITS:
            raise ValueError(f"text must be 1 to {MAX_PROPOSAL_UNITS} UTF-16 units")

    def content_hash(self) -> str:
        """Hex SHA 256 over a canonical JSON encoding of every approved field."""
        canonical = json.dumps(
            {
                "v": HASH_VERSION,
                "kind": self.kind,
                "target_id": self.target_id,
                "draft_id": self.draft_id,
                "rev": self.rev,
                "amount": str(self.amount.quantize(CENT)),
                "currency": self.currency,
                "period_days": self.period_days,
                "text": self.text,
            },
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
