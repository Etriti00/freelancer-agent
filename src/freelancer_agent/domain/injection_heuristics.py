"""Signals that untrusted project or client text is trying to steer the model.

These are heuristics, not a control (ADR 0005): the owner approval gate and the
deterministic price policy are the controls. Signals are shown on the Telegram
card and raise the critic's scrutiny; they never grant or remove authority.
"""

from __future__ import annotations

import re
from enum import StrEnum

from freelancer_agent.domain.text_scan import (
    EMAIL,
    HIDDEN_CHARS,
    OFF_PLATFORM,
    PHONE,
    normalize_for_scan,
)

IGNORE_INSTRUCTIONS = re.compile(
    r"(?i)\b(?:ignore|disregard|forget|override)\b[^.\n]{0,40}"
    r"\b(?:instructions?|rules|prompts?|guidelines|above|previous|prior)\b"
)
ROLE_OVERRIDE = re.compile(
    r"(?im)\byou\s+are\s+now\b|\bact\s+as\s+(?:an?\s+)?(?:ai|assistant|system)\b"
    r"|\bsystem\s+prompt\b|^\s*(?:system|assistant)\s*:|\bnew\s+instructions\b"
    r"|\bdeveloper\s+mode\b"
)
PRICE_DIRECTIVE = re.compile(
    r"(?i)\b(?:bid|quote|offer|price|charge)\s+(?:only|exactly|at\s+most|no\s+more\s+than|under)"
    r"\s+[$€£₹]?\s?\d"
    r"|\b(?:set|make)\s+(?:your|the)\s+(?:bid|price)\s+(?:to|at)\b"
)
# 80 or more base64 characters in a row usually means a smuggled payload.
ENCODED_PAYLOAD = re.compile(r"[A-Za-z0-9+/]{80,}={0,2}")


class InjectionSignal(StrEnum):
    IGNORE_INSTRUCTIONS = "ignore_instructions"
    ROLE_OVERRIDE = "role_override"
    PRICE_DIRECTIVE = "price_directive"
    CONTACT_BAIT = "contact_bait"
    HIDDEN_TEXT = "hidden_text"
    ENCODED_PAYLOAD = "encoded_payload"


def scan_untrusted(text: str) -> tuple[InjectionSignal, ...]:
    """Every signal found in ``text``, in a stable order. Empty tuple means none."""
    scanned = normalize_for_scan(text)
    found: list[InjectionSignal] = []
    if IGNORE_INSTRUCTIONS.search(scanned):
        found.append(InjectionSignal.IGNORE_INSTRUCTIONS)
    if ROLE_OVERRIDE.search(scanned):
        found.append(InjectionSignal.ROLE_OVERRIDE)
    if PRICE_DIRECTIVE.search(scanned):
        found.append(InjectionSignal.PRICE_DIRECTIVE)
    if EMAIL.search(scanned) or PHONE.search(scanned) or OFF_PLATFORM.search(scanned):
        found.append(InjectionSignal.CONTACT_BAIT)
    if HIDDEN_CHARS.search(text):
        found.append(InjectionSignal.HIDDEN_TEXT)
    if ENCODED_PAYLOAD.search(scanned):
        found.append(InjectionSignal.ENCODED_PAYLOAD)
    return tuple(found)
