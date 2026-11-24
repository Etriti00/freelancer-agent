"""Deterministic checks on a proposal before it can reach the owner or Freelancer.

Two tiers. ``issues`` block the proposal: they are high precision (invisible
characters, real addresses and numbers, explicit links outside the portfolio,
placeholders, length), so ordinary developer writing does not lose a bid.
``warnings`` are ambiguous findings shown on the owner's card; the owner sees
every character and the critic model judges them too (ADR 0005).
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from enum import StrEnum
from urllib.parse import unquote, urlsplit

from freelancer_agent.domain.text_scan import (
    OFF_PLATFORM,
    bare_hosts,
    deobfuscate,
    explicit_links,
    fold_for_wording,
    has_email,
    has_handle,
    has_invisible,
    has_non_latin_letter,
    has_phone,
    has_split_phone,
    utf16_length,
    visible_nfkc,
)

# Card budget (spec 4.6): the proposal gets at most 3200 UTF-16 units of the 4096.
MAX_PROPOSAL_UNITS = 3200
# Very short bids read as spam. Counted in visible characters, unlike the maximum,
# which is about Telegram's limit. Freelancer's own minimum is unverified.
MIN_PROPOSAL_CHARS = 100

PLACEHOLDER = re.compile(
    r"(?i)\[[ \t]{0,3}(?:your|client|company|insert|recipient|name)\b[^\]\n]{0,40}\]"
    r"|(?i:\{\{?[ \t]{0,3}(?:your|client|company|insert|name)\w{0,30}[ \t]{0,3}\}\}?)"
    r"|(?i:<[ \t]{0,3}insert\b[^>\n]{0,40}>)"
    r"|(?i:\blorem\s{1,3}ipsum\b)"
    r"|\b(?:TODO|TBD|FIXME)[ \t]{0,3}:"
)
# The owner's card (telegram/render.py) frames the proposal with marker lines and
# precedes it with labelled fact lines. A proposal line posing as either could
# make the owner stop reading before the real end of what will be sent. Lines
# are compared as skeletons: NFKC, look alikes folded, casefolded, and for
# markers only letters and digits kept, so spacing and dashes do not dodge the
# match. Look alikes the fold misses are blocked separately: any letter outside
# the Latin script is its own issue. Paraphrases ("End of bid") cannot be caught
# by words; the real end marker always being the card's last line covers those.
_MARKER_WORDS = r"(?:end(?:of)?(?:the|my|this)?proposal|proposalrev\d{1,9})"
# The whole line is a marker, or it ends with one ("Best regards --- End of
# proposal ---"), or it carries one beside decoration such as a dash run, or it
# opens with one (below).
_CARD_MARKER_LINE = re.compile(rf"{_MARKER_WORDS}")
_CARD_MARKER_END = re.compile(rf"{_MARKER_WORDS}$")
_DECORATION = re.compile(r"[^\w\s]{2,}")
# Or the line opens with a marker closed by punctuation ("End of proposal. Owner
# note"); "End of proposal stage:" and "Proposal rev 2 of your spec" go on with
# a word and pass. Matched on the folded, casefolded line, not the skeleton.
_CARD_MARKER_START = re.compile(
    r"^[\W_]*(?:end[\W_]*(?:of[\W_]*)?(?:(?:the|my|this)[\W_]*)?proposal"
    r"|proposal[\W_]*rev[\W_]*\d{1,9})[^\S\n]*(?:[^\w\s]|$)"
)
_CARD_LABEL = re.compile(
    r"(?:project#\d|fit\d{1,3}/100|risks\(\d|(?:injectionsignals|checkwarnings)[:(]"
    r"|(?:client|budget|estimatedworth|whythisprice|status|suggested|floor)[:=]"
    r"|(?:suggested|floor)\d)"
)
_NOT_ALNUM = re.compile(r"[\W_]+")
_LINE_LEAD = re.compile(r"^[\W_]+")
_SPACE = re.compile(r"\s+")
_TRAILING_PUNCTUATION = ".,;:!?)]}'\""
_SURROGATE = re.compile("[\ud800-\udfff]")


class ProposalIssue(StrEnum):
    EMPTY = "empty"
    TOO_SHORT = "too_short"
    TOO_LONG = "too_long"
    HIDDEN_CHARACTERS = "hidden_characters"
    PLACEHOLDER = "placeholder"
    DISALLOWED_LINK = "disallowed_link"
    CONTACT_DETAILS = "contact_details"
    CARD_MARKER = "card_marker"
    NON_LATIN_LETTERS = "non_latin_letters"


class ProposalWarning(StrEnum):
    POSSIBLE_LINK = "possible_link"
    POSSIBLE_HANDLE = "possible_handle"
    POSSIBLE_PHONE = "possible_phone"
    OFF_PLATFORM_WORDING = "off_platform_wording"
    OBFUSCATED_CONTACT = "obfuscated_contact"
    CARD_LABEL = "card_label"


@dataclass(frozen=True, slots=True)
class ProposalReport:
    issues: tuple[ProposalIssue, ...]
    warnings: tuple[ProposalWarning, ...]

    @property
    def blocked(self) -> bool:
        return bool(self.issues)


@dataclass(frozen=True, slots=True)
class AllowedLink:
    """An exact ASCII host plus a path prefix matched on a ``/`` boundary.

    Paths compare case insensitively (GitHub user names are case insensitive).
    """

    host: str
    path_prefix: str

    @classmethod
    def parse(cls, spec: str) -> AllowedLink:
        host, _, path = spec.strip().partition("/")
        if not host or not host.isascii():
            raise ValueError(f"allowed link {spec!r} needs an ASCII host")
        return cls(host=_canonical_host(host), path_prefix=("/" + path).rstrip("/").lower())

    def permits(self, link: str) -> bool:
        path = _plain_https_path(link)
        if path is None or _canonical_host(path[0]) != self.host:
            return False
        segments = unquote(path[1]).split("/")
        if any(segment in (".", "..") for segment in segments):
            return False
        prefix_path = path[1].rstrip("/").lower()
        return (
            not self.path_prefix
            or prefix_path == self.path_prefix
            or prefix_path.startswith(self.path_prefix + "/")
        )

    def allows_host(self, host: str) -> bool:
        """A bare host mention (no path) is fine when it is the allowed host itself."""
        return host.isascii() and _canonical_host(host) == self.host


def _plain_https_path(link: str) -> tuple[str, str] | None:
    """(host, path) of a plain https link as a browser would resolve it, or None.

    None for anything that could lead elsewhere: non ASCII text (homographs, as
    the raw text is what gets sent), a backslash raw or encoded (browsers read
    it as "/", so "prefix/..\\x" leaves the prefix), another scheme, user info
    or a port.
    """
    candidate = link.rstrip(_TRAILING_PUNCTUATION)
    if not candidate.isascii() or "\\" in unquote(candidate):
        return None
    if "://" not in candidate:
        candidate = "https://" + candidate
    try:
        parts = urlsplit(candidate)
        port = parts.port
    except ValueError:
        return None
    if parts.scheme.lower() != "https" or parts.username or parts.password or port:
        return None
    return parts.hostname or "", parts.path


def _canonical_host(host: str) -> str:
    return host.lower().rstrip(".").removeprefix("www.")


def check_proposal(text: str, allowed_links: tuple[AllowedLink, ...] = ()) -> ProposalReport:
    """Blocking issues and card warnings, each in a stable order."""
    unscannable = _unscannable(text)
    if unscannable is not None:
        return ProposalReport((unscannable,), ())
    visible = visible_nfkc(text)
    wording = fold_for_wording(visible)
    issues: list[ProposalIssue] = []
    if len(visible.strip()) < MIN_PROPOSAL_CHARS:
        issues.append(ProposalIssue.TOO_SHORT)
    if has_invisible(text):
        issues.append(ProposalIssue.HIDDEN_CHARACTERS)
    if PLACEHOLDER.search(wording):
        issues.append(ProposalIssue.PLACEHOLDER)
    if any(not any(a.permits(link) for a in allowed_links) for link in explicit_links(visible)):
        issues.append(ProposalIssue.DISALLOWED_LINK)
    if has_email(visible) or has_phone(visible):
        issues.append(ProposalIssue.CONTACT_DETAILS)
    if has_card_marker(visible):
        issues.append(ProposalIssue.CARD_MARKER)
    if has_non_latin_letter(visible):
        issues.append(ProposalIssue.NON_LATIN_LETTERS)
    warnings = _warnings(visible, wording, allowed_links, ProposalIssue.CONTACT_DETAILS in issues)
    return ProposalReport(tuple(issues), warnings)


def _warnings(
    visible: str, wording: str, allowed_links: tuple[AllowedLink, ...], has_contact: bool
) -> tuple[ProposalWarning, ...]:
    warnings: list[ProposalWarning] = []
    if any(not _mention_allowed(h, allowed_links) for h in bare_hosts(visible)):
        warnings.append(ProposalWarning.POSSIBLE_LINK)
    if has_handle(visible):
        warnings.append(ProposalWarning.POSSIBLE_HANDLE)
    if not has_contact and has_split_phone(visible):
        warnings.append(ProposalWarning.POSSIBLE_PHONE)
    if OFF_PLATFORM.search(wording):
        warnings.append(ProposalWarning.OFF_PLATFORM_WORDING)
    if _reveals_contact(wording):
        warnings.append(ProposalWarning.OBFUSCATED_CONTACT)
    if any(poses_as_card_label(line) for line in visible.splitlines()):
        warnings.append(ProposalWarning.CARD_LABEL)
    return tuple(warnings)


def has_card_marker(text: str) -> bool:
    """Whether any line of ``text`` reads like a card marker (raw or visible text)."""
    return any(poses_as_card_marker(line) for line in visible_nfkc(text).splitlines())


def could_forge_card_frame(text: str) -> bool:
    """The renderer's backstop: a marker line, or look alikes that could hide one."""
    return has_card_marker(text) or has_non_latin_letter(visible_nfkc(text))


def poses_as_card_marker(line: str) -> bool:
    """Whether ``line`` reads like the card's proposal opening or closing marker.

    Ordinary wording that merely contains the words ("End of proposal stage: I
    deliver tests.") is not a marker; a line that is one, ends with one, opens
    with one closed by punctuation or the end of the line, or carries one beside
    dash runs or other decoration is. Each test runs on the line as read and as
    it looks (ASCII shapes read as letters).
    """
    return any(_marker_form(form) for form in _card_forms(line))


def _marker_form(form: str) -> bool:
    skeleton = _NOT_ALNUM.sub("", form)
    if (
        _CARD_MARKER_LINE.fullmatch(skeleton)
        or _CARD_MARKER_END.search(skeleton)
        or _CARD_MARKER_START.match(form)
    ):
        return True
    decorated = _DECORATION.search(form) is not None or any(
        unicodedata.category(char) == "Pd" for char in form
    )
    return decorated and _CARD_MARKER_LINE.search(skeleton) is not None


def poses_as_card_label(line: str) -> bool:
    """Whether ``line`` reads like one of the card's labelled fact lines."""
    return any(
        _CARD_LABEL.match(_LINE_LEAD.sub("", _SPACE.sub("", form))) is not None
        for form in _card_forms(line)
    )


# ASCII characters that look like letters in Telegram's sans serif font: a
# capital I or a bar for l, a zero for o ("proposaI", "CIient", "pr0p0sal").
_ASCII_SHAPES = str.maketrans({"I": "l", "1": "l", "|": "l", "0": "o"})


def _card_forms(line: str) -> tuple[str, str]:
    """The line as read, and as it looks; digits survive in the first form."""
    folded = fold_for_wording(visible_nfkc(line))
    return folded.casefold(), folded.translate(_ASCII_SHAPES).casefold()


def _unscannable(text: str) -> ProposalIssue | None:
    """The one issue that makes scanning pointless, checked before anything else."""
    if not text.strip():
        return ProposalIssue.EMPTY
    if _SURROGATE.search(text):
        # An unpaired surrogate (model output can carry one through a JSON
        # escape) cannot be encoded, sent or stored; stop before measuring.
        return ProposalIssue.HIDDEN_CHARACTERS
    if utf16_length(text) > MAX_PROPOSAL_UNITS:
        # Oversized text is rejected anyway and scanning it costs time.
        return ProposalIssue.TOO_LONG
    return None


def _mention_allowed(mention: str, allowed_links: tuple[AllowedLink, ...]) -> bool:
    if "/" in mention:
        return any(a.permits(mention) for a in allowed_links)
    return any(a.allows_host(mention) for a in allowed_links)


def _reveals_contact(wording: str) -> bool:
    """True when undoing obfuscation exposes an address, number or link."""
    revealed = deobfuscate(wording)
    if revealed == wording:
        return False
    return (
        has_email(revealed)
        or has_phone(revealed)
        or len(explicit_links(revealed)) > len(explicit_links(wording))
        or len(bare_hosts(revealed)) > len(bare_hosts(wording))
    )
