"""Deterministic checks on a proposal before it can reach the owner or Freelancer.

These run on LLM output and on owner edits alike. They catch what a reviewer
would reject outright; tone and quality are judged by the critic model instead.
"""

from __future__ import annotations

import re
from enum import StrEnum

from freelancer_agent.domain.text_scan import (
    EMAIL,
    HIDDEN_CHARS,
    OFF_PLATFORM,
    PHONE,
    URL,
    normalize_for_scan,
    utf16_length,
)

# Card budget (spec 4.6): the proposal gets at most 3200 UTF-16 units of the 4096.
MAX_PROPOSAL_UNITS = 3200
# Very short bids read as spam. Freelancer's own minimum is unverified; this is ours.
MIN_PROPOSAL_CHARS = 100

PLACEHOLDER = re.compile(
    r"\[(?:[^\]\n]{0,40}(?:name|client|company|insert|your|project)[^\]\n]{0,40})\]"
    r"|\{[^}\n]{0,40}\}"
    r"|<\s*insert[^>\n]*>"
    r"|(?i:lorem ipsum)"
    r"|(?i:\bTODO\b)",
    re.IGNORECASE,
)


class ProposalIssue(StrEnum):
    EMPTY = "empty"
    TOO_SHORT = "too_short"
    TOO_LONG = "too_long"
    HIDDEN_CHARACTERS = "hidden_characters"
    PLACEHOLDER = "placeholder"
    DISALLOWED_URL = "disallowed_url"
    CONTACT_DETAILS = "contact_details"
    OFF_PLATFORM_CONTACT = "off_platform_contact"


def check_proposal(
    text: str, allowed_url_prefixes: tuple[str, ...] = ()
) -> tuple[ProposalIssue, ...]:
    """Return every issue found, in a stable order. Empty tuple means it may proceed.

    Contact details and off platform contact break Freelancer's terms and would put
    the account at risk; links are allowed only to the owner's own portfolio.
    """
    issues: list[ProposalIssue] = []
    if not text.strip():
        return (ProposalIssue.EMPTY,)
    scanned = normalize_for_scan(text)
    if len(scanned.strip()) < MIN_PROPOSAL_CHARS:
        issues.append(ProposalIssue.TOO_SHORT)
    if utf16_length(text) > MAX_PROPOSAL_UNITS:
        issues.append(ProposalIssue.TOO_LONG)
    if HIDDEN_CHARS.search(text):
        issues.append(ProposalIssue.HIDDEN_CHARACTERS)
    if PLACEHOLDER.search(scanned):
        issues.append(ProposalIssue.PLACEHOLDER)
    if any(not _allowed(url, allowed_url_prefixes) for url in URL.findall(scanned)):
        issues.append(ProposalIssue.DISALLOWED_URL)
    without_urls = URL.sub(" ", scanned)
    if EMAIL.search(without_urls) or PHONE.search(without_urls):
        issues.append(ProposalIssue.CONTACT_DETAILS)
    if OFF_PLATFORM.search(scanned):
        issues.append(ProposalIssue.OFF_PLATFORM_CONTACT)
    return tuple(issues)


def _allowed(url: str, prefixes: tuple[str, ...]) -> bool:
    bare = re.sub(r"(?i)^(?:https?://)?(?:www\.)?", "", url).rstrip(".,;:!?)")
    return any(bare.lower().startswith(p.lower()) for p in prefixes)
