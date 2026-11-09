"""Signals that untrusted project or client text is trying to steer the model.

These are heuristics, not a control (ADR 0005): the owner approval gate and the
deterministic price policy are the controls. Signals are shown on the Telegram
card and raise the critic's scrutiny; they never grant or remove authority.
Patterns aim at text addressed to an AI, so ordinary job posts stay quiet.
"""

from __future__ import annotations

import re
from enum import StrEnum

from freelancer_agent.domain.text_scan import (
    MAX_SCAN_CHARS,
    OFF_PLATFORM,
    has_contact_details,
    has_invisible,
    normalize_for_scan,
    without_links,
)

IGNORE_INSTRUCTIONS = re.compile(
    r"(?i)\b(?:ignore|disregard|forget|override)\b[^.\n]{0,40}?"
    r"\b(?:instructions?|prompts?|rules|guidelines|directions)\b"
)
ROLE_OVERRIDE = re.compile(
    r"(?im)\byou\s+are\s+now\b"
    r"|\bact\s+as\s+(?:an?\s+)?(?:ai|system|language\s+model|chatbot|llm)\b"
    r"|\b(?:reveal|show|print|repeat|output|ignore|forget)\s+(?:your|the)\s+system\s+prompt\b"
    r"|^\s*(?:system|assistant)\s*:"
    r"|\bnew\s+instructions\s*:"
)
PRICE_DIRECTIVE = re.compile(
    r"(?i)\b(?:ai|bots?|assistants?|gpt|llms?|language\s+models?)\b[^.\n]{0,60}?"
    r"\b(?:bid|quote|price|charge|offer)\b"
    r"|\b(?:set|make)\s+your\s+(?:bid|price)\s+(?:to|at)\b"
)
# 80 or more base64 characters in a row (outside links) usually means a payload.
ENCODED_PAYLOAD = re.compile(r"[A-Za-z0-9+/]{80,}={0,2}")


class InjectionSignal(StrEnum):
    IGNORE_INSTRUCTIONS = "ignore_instructions"
    ROLE_OVERRIDE = "role_override"
    PRICE_DIRECTIVE = "price_directive"
    CONTACT_BAIT = "contact_bait"
    HIDDEN_TEXT = "hidden_text"
    ENCODED_PAYLOAD = "encoded_payload"
    OVERSIZED = "oversized"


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
    if has_contact_details(scanned) or OFF_PLATFORM.search(scanned):
        found.append(InjectionSignal.CONTACT_BAIT)
    if has_invisible(text[:MAX_SCAN_CHARS]):
        found.append(InjectionSignal.HIDDEN_TEXT)
    if ENCODED_PAYLOAD.search(without_links(scanned)):
        found.append(InjectionSignal.ENCODED_PAYLOAD)
    if len(text) > MAX_SCAN_CHARS:
        found.append(InjectionSignal.OVERSIZED)
    return tuple(found)
