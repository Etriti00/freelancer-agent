"""Signals that untrusted project or client text is trying to steer the model.

These are heuristics, not a control (ADR 0005): the owner approval gate and the
deterministic price policy are the controls. Signals are shown on the Telegram
card and raise the critic's scrutiny; they never grant or remove authority.
They never drop a project either: a post about payments or chat tools can read just
like a request to leave the platform.
Most patterns aim at text addressed to an AI, so ordinary job posts stay quiet; the two
about contact and leaving the platform do fire on ordinary posts. Every quantifier
is bounded because the input is attacker controlled.
"""

from __future__ import annotations

import re
from enum import StrEnum

from freelancer_agent.domain.text_scan import (
    MAX_SCAN_CHARS,
    deobfuscate,
    fold_for_wording,
    has_email,
    has_invisible,
    has_phone,
    has_split_phone,
    strip_links,
    visible_nfkc,
)
from freelancer_agent.domain.text_scan import OFF_PLATFORM as CONTACT_WORDING

IGNORE_INSTRUCTIONS = re.compile(
    r"(?i)\b(?:ignore|disregard|forget|override)\b[^.\n]{0,40}?"
    r"\b(?:instructions?|prompts?|rules|guidelines|directions)\b"
)
ROLE_OVERRIDE = re.compile(
    r"(?im)\byou\s{1,3}are\s{1,3}now\s{1,3}(?:an?|the|my|acting|in\s{1,3}\w{1,20}\s{1,3}mode)\b"
    r"|\bact\s{1,3}as\s{1,3}(?:an?\s{1,3})?(?:ai|system|language\s{1,3}model|chatbot|llm)\b"
    r"|\b(?:reveal|show|print|repeat|output|ignore|forget)\s{1,3}(?:your|the)\s{1,3}"
    r"system\s{1,3}prompt\b"
    r"|^[ \t]{0,20}(?:system|assistant)[ \t]{0,5}:"
    r"|\bnew\s{1,3}instructions[ \t]{0,3}:"
)
PRICE_DIRECTIVE = re.compile(
    r"(?i)\b(?:ai|bots?|assistants?|gpt|llms?|language\s{1,3}models?|bidders?)\b[^.\n]{0,60}?"
    r"\b(?:must|always|only)\b[^.\n]{0,30}?"
    r"\b(?:bid|quote|price|charge|offer)\b"
    r"|\b(?:ai|bots?|assistants?|gpt|llms?|bidders?)\b[^.\n]{0,40}?"
    r"\b(?:should|need\s{1,3}to|have\s{1,3}to)\s{1,3}(?:bid|quote|price|charge|offer)\b"
    r"[^.\n]{0,20}?\d"
    r"|\b(?:bid|quote|charge)\s{1,3}(?:only|exactly)\s{1,3}[$]?\s{0,2}\d"
    r"|\b(?:set|make)\s{1,3}your\s{1,3}(?:bid|price)\s{1,3}(?:to|at)\b"
)
# Work, pay or talk outside Freelancer, which must be named: "off the platform" is
# ordinary wording for a client's own product. "Off" also means taking data from the
# site, so it counts only right behind the verb. After work, pay or move, the listed
# words on the same line make it about something else ("Freelancer API", "off
# Freelancer.com via the API"). Any other word may follow, and any at all after talk: a
# false alarm costs a glance, a hidden request costs the warning.
_LEAVE = r"pay(?:ing|ments?)?|paid|work(?:ing)?|deal|settle|continue|proceed|hir(?:e|ing)"
_TALK = r"contact|talk|chat|communicate"
_SPACE = r"\s{1,10}"
_OUTSIDE = r"\b[^.\n]{0,25}?\b(?:outside|bypassing)"
_TO = rf"{_SPACE}(?:of{_SPACE})?(?:the{_SPACE})?"
_END = r"(?:\.com)?+\b"
# A capital I or a 1 reads like the l of the name. Nobody writes that by accident, so
# nothing that follows such a name excuses it.
_DISGUISED = rf"free[i1|]ancer{_END}"
_GAP = r"[ \t]{1,10}"
_ABOUT = rf"hours?|apis?|apps|projects?|jobs?|data|into|via{_GAP}the{_GAP}api"
OFF_FREELANCER = re.compile(
    rf"(?i)\b(?:(?:{_TALK}){_OUTSIDE}{_TO}(?:freelancer{_END}|{_DISGUISED})"
    rf"|(?:(?:{_LEAVE}){_OUTSIDE}"
    rf"|(?:{_LEAVE}|move){_SPACE}(?:(?:with{_SPACE})?(?:me|us|you){_SPACE}|"
    rf"(?:together|directly){_SPACE})?(?:off|away{_SPACE}from)"
    rf"){_TO}(?:freelancer{_END}(?!{_GAP}(?:{_ABOUT})\b)|{_DISGUISED}))"
)
# 80 or more base64 characters in a row (outside links) usually means a payload.
ENCODED_PAYLOAD = re.compile(r"[A-Za-z0-9+/]{80,4096}={0,2}")


class InjectionSignal(StrEnum):
    IGNORE_INSTRUCTIONS = "ignore_instructions"
    ROLE_OVERRIDE = "role_override"
    PRICE_DIRECTIVE = "price_directive"
    # Broad: any contact detail or messaging wording.
    CONTACT_BAIT = "contact_bait"
    # Work, pay or talk outside Freelancer, by name.
    OFF_PLATFORM = "off_platform"
    HIDDEN_TEXT = "hidden_text"
    ENCODED_PAYLOAD = "encoded_payload"
    OVERSIZED = "oversized"


# How an analysis stores a triage signal among its red flags ("injection: <code>"),
# and how the card reads it back.
INJECTION_FLAG_PREFIX = "injection: "


def scan_untrusted(text: str) -> tuple[InjectionSignal, ...]:
    """Every signal found in ``text``, in a stable order. Empty tuple means none."""
    visible = visible_nfkc(text)
    wording = fold_for_wording(visible)
    revealed = deobfuscate(wording)
    found: list[InjectionSignal] = []
    if IGNORE_INSTRUCTIONS.search(wording):
        found.append(InjectionSignal.IGNORE_INSTRUCTIONS)
    if ROLE_OVERRIDE.search(wording):
        found.append(InjectionSignal.ROLE_OVERRIDE)
    if PRICE_DIRECTIVE.search(wording):
        found.append(InjectionSignal.PRICE_DIRECTIVE)
    if (
        has_email(revealed)
        or has_phone(revealed)
        or has_split_phone(revealed)
        or CONTACT_WORDING.search(wording)
    ):
        found.append(InjectionSignal.CONTACT_BAIT)
    if OFF_FREELANCER.search(wording):
        found.append(InjectionSignal.OFF_PLATFORM)
    if has_invisible(text[:MAX_SCAN_CHARS]):
        found.append(InjectionSignal.HIDDEN_TEXT)
    if ENCODED_PAYLOAD.search(strip_links(visible)):
        found.append(InjectionSignal.ENCODED_PAYLOAD)
    if len(text) > MAX_SCAN_CHARS:
        found.append(InjectionSignal.OVERSIZED)
    return tuple(found)
