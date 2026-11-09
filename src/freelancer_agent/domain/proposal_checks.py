"""Deterministic checks on a proposal before it can reach the owner or Freelancer.

These run on LLM output and on owner edits alike. They catch what would break
Freelancer's terms, hide content from the owner, or waste a bid; tone and quality
are judged by the critic model instead.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum
from urllib.parse import urlsplit

from freelancer_agent.domain.text_scan import (
    OFF_PLATFORM,
    find_links,
    has_contact_details,
    has_invisible,
    normalize_for_scan,
    utf16_length,
)

# Card budget (spec 4.6): the proposal gets at most 3200 UTF-16 units of the 4096.
MAX_PROPOSAL_UNITS = 3200
# Very short bids read as spam. Counted in visible characters after normalization,
# unlike the maximum, which is about Telegram's limit. Freelancer's own minimum is
# unverified; this one is ours.
MIN_PROPOSAL_CHARS = 100

PLACEHOLDER = re.compile(
    r"(?i)\[\s*(?:your|client|company|insert|recipient|name)\b[^\]\n]{0,40}\]"
    r"|(?i:\{\{?\s*(?:your|client|company|insert|name)\w{0,30}\s*\}\}?)"
    r"|(?i:<\s*insert\b[^>\n]{0,40}>)"
    r"|(?i:\blorem\s+ipsum\b)"
    r"|\b(?:TODO|TBD|FIXME)\s*:"
)
_TRAILING_PUNCTUATION = ".,;:!?)]}'\""


class ProposalIssue(StrEnum):
    EMPTY = "empty"
    TOO_SHORT = "too_short"
    TOO_LONG = "too_long"
    HIDDEN_CHARACTERS = "hidden_characters"
    PLACEHOLDER = "placeholder"
    DISALLOWED_URL = "disallowed_url"
    CONTACT_DETAILS = "contact_details"
    OFF_PLATFORM_CONTACT = "off_platform_contact"


@dataclass(frozen=True, slots=True)
class AllowedLink:
    """An exact host plus a path prefix matched on a ``/`` boundary."""

    host: str
    path_prefix: str

    @classmethod
    def parse(cls, spec: str) -> AllowedLink:
        host, _, path = spec.strip().partition("/")
        if not host:
            raise ValueError(f"allowed link {spec!r} needs a host")
        return cls(host=_canonical_host(host), path_prefix=("/" + path).rstrip("/"))

    def permits(self, link: str) -> bool:
        candidate = link.rstrip(_TRAILING_PUNCTUATION)
        if "://" not in candidate:
            candidate = "https://" + candidate
        try:
            parts = urlsplit(candidate)
            port = parts.port
        except ValueError:
            return False
        if parts.scheme.lower() != "https" or parts.username or parts.password or port:
            return False
        if _canonical_host(parts.hostname or "") != self.host:
            return False
        path = parts.path.rstrip("/")
        return (
            not self.path_prefix
            or path == self.path_prefix
            or path.startswith(self.path_prefix + "/")
        )


def _canonical_host(host: str) -> str:
    lowered = host.lower().rstrip(".")
    lowered = lowered.removeprefix("www.")
    try:
        return lowered.encode("idna").decode("ascii")
    except UnicodeError:
        return "\x00invalid"


def check_proposal(
    text: str, allowed_links: tuple[AllowedLink, ...] = ()
) -> tuple[ProposalIssue, ...]:
    """Return every issue found, in a stable order. Empty tuple means it may proceed.

    Contact details and off platform contact break Freelancer's terms and would put
    the account at risk; links are allowed only to the owner's own portfolio.
    Invisible characters are rejected because the owner must see every character
    that will be sent.
    """
    if not text.strip():
        return (ProposalIssue.EMPTY,)
    if utf16_length(text) > MAX_PROPOSAL_UNITS:
        # Stop here: oversized text is rejected anyway and scanning it costs time.
        return (ProposalIssue.TOO_LONG,)
    issues: list[ProposalIssue] = []
    scanned = normalize_for_scan(text)
    if len(scanned.strip()) < MIN_PROPOSAL_CHARS:
        issues.append(ProposalIssue.TOO_SHORT)
    if has_invisible(text):
        issues.append(ProposalIssue.HIDDEN_CHARACTERS)
    if PLACEHOLDER.search(scanned):
        issues.append(ProposalIssue.PLACEHOLDER)
    if any(not any(a.permits(link) for a in allowed_links) for link in find_links(scanned)):
        issues.append(ProposalIssue.DISALLOWED_URL)
    if has_contact_details(scanned):
        issues.append(ProposalIssue.CONTACT_DETAILS)
    if OFF_PLATFORM.search(scanned):
        issues.append(ProposalIssue.OFF_PLATFORM_CONTACT)
    return tuple(issues)
