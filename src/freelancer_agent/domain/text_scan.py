"""Shared text scanning for proposal checks and injection heuristics. Pure.

Every pattern runs on attacker controlled text, so every quantifier is bounded,
including whitespace (an unbounded ``\\s*`` before a literal was quadratic).
This source file is plain ASCII: special characters are built from code points.

Two kinds of results come out of here. High precision findings (invisible
characters, real email addresses, phone numbers, explicit links) may block a
proposal. Ambiguous findings (bare domains, handles, contact wording, obfuscated
contacts) are only warnings: the owner sees every character before approving.
"""

from __future__ import annotations

import re
import unicodedata

# Untrusted text longer than this is scanned only up to the cap and flagged; the
# pipeline sends the LLM the same capped text, so nothing hides beyond the scan.
MAX_SCAN_CHARS = 50_000

_ALLOWED_CONTROLS = frozenset("\n\r\t")
_INVISIBLE_CATEGORIES = frozenset({"Cf", "Co", "Cn", "Cs", "Cc"})
# Unicode Default_Ignorable_Code_Point (DerivedCoreProperties) plus separators and
# the braille blank. Covers combining grapheme joiner, Mongolian and other
# variation selectors, Hangul fillers and tag characters.
_DEFAULT_IGNORABLE_RANGES = (
    (0x00AD, 0x00AD),
    (0x034F, 0x034F),
    (0x061C, 0x061C),
    (0x115F, 0x1160),
    (0x17B4, 0x17B5),
    (0x180B, 0x180F),
    (0x200B, 0x200F),
    (0x2028, 0x202E),
    (0x2060, 0x206F),
    (0x2800, 0x2800),
    (0x3164, 0x3164),
    (0xFE00, 0xFE0F),
    (0xFEFF, 0xFEFF),
    (0xFFA0, 0xFFA0),
    (0xFFF0, 0xFFF8),
    (0x1BCA0, 0x1BCA3),
    (0x1D173, 0x1D17A),
    (0xE0000, 0xE0FFF),
)
_VARIATION_SELECTOR_16 = chr(0xFE0F)
_ZERO_WIDTH_JOINER = chr(0x200D)
_EMOJI_CATEGORIES = frozenset({"So", "Sk"})

# Latin look alikes from Cyrillic and Greek that NFKC does not fold. Used only to
# match wording; links are judged on unfolded text so a homograph stays visible.
_CONFUSABLES = str.maketrans(
    {
        0x0430: "a", 0x0435: "e", 0x043E: "o", 0x0440: "p", 0x0441: "c", 0x0443: "y",
        0x0445: "x", 0x0456: "i", 0x0458: "j", 0x0455: "s", 0x0410: "A", 0x0415: "E",
        0x041E: "O", 0x0420: "P", 0x0421: "C", 0x0425: "X", 0x0406: "I", 0x0405: "S",
        0x0391: "A", 0x0395: "E", 0x039F: "O", 0x03BF: "o", 0x0399: "I", 0x03B1: "a",
    }
)  # fmt: skip

# Explicit links: a scheme (any, including obfuscated ones) or a www. host.
LINK_EXPLICIT = re.compile(r"(?i)\b(?:[a-z][a-z0-9+.-]{1,15}://|www\.)[^\s<>\"']{1,2048}")
# Bare host with a path, such as t.me/name or linkedin.com/in/name. Host labels use
# \w so look alike letters are captured (and then refused as non ASCII).
LINK_BARE_PATH = re.compile(r"(?<![\w@./-])(?:[\w-]{1,63}\.){1,8}[^\W\d_]{2,24}/[^\s<>\"']{1,2048}")
# Bare host without a path: only a warning, because "Booking.com" or "Socket.io"
# in a sentence is usually a name, not a link.
LINK_BARE_HOST = re.compile(
    r"(?<![\w@./-])(?:[\w-]{1,63}\.){1,8}"
    r"(?:com|net|org|io|dev|me|co|app|ai|xyz|info|biz|gg|ly|link|site|online|tv|to|sh|so|"
    r"tech|pro|shop|store|us|uk|de|fr|ru|in|cn|br|nl|eu|ch|it|es|pk|bd|ng)\b(?![\w/-])"
)
EMAIL = re.compile(r"(?i)(?<![\w.+-])[\w.+-]{1,64}@[\w-]{1,63}(?:\.[\w-]{1,63}){1,8}\b")
# Lower case handles not used as code: decorators (@Component), packages
# (@types/node) and CSS at rules (@media.x) are skipped.
HANDLE = re.compile(r"(?<![\w.@])@[a-z0-9_]{3,32}\b(?![/(.\w])")
PHONE = re.compile(r"(?<![\w+])\+?\d(?:[ ().\-/]{0,3}\d){8,20}(?!\w)")
# Number shapes that are not phone numbers when they hold fewer than nine digits:
# ISO and US dates, clock times, version numbers and order references.
# Dates and times must be valid calendar values, so "0491-23-45" is not a date.
_NUMBER_SHAPES = re.compile(
    r"\b(?:19|20)\d{2}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])\b"
    r"|\b(?:0?[1-9]|1[0-2])/(?:0?[1-9]|[12]\d|3[01])/(?:(?:19|20)\d{2}|\d{2})\b"
    r"|\b(?:[01]?\d|2[0-3]):[0-5]\d\b"
    r"|\b\d{1,4}(?:\.\d{1,4}){1,3}\b|#\d{1,20}\b"
)

_PLATFORMS = (
    r"whats\s?app|telegram|skype|signal|wechat|discord|viber|instagram|facebook|"
    r"messenger|linkedin|teams|zoom|slack|e-?mail"
)
_INTENT = (
    r"contact|reach|message|text|call|ping|dm|write|talk|chat|find|add|connect|"
    r"move|continue|switch|hit\s+me\s+up"
)
# Platform and intent together, "<platform> me", "send me an email", or a
# "<platform>: <value>" pair. Freelancer, "here" and "chat" alone are fine.
OFF_PLATFORM = re.compile(
    rf"(?i)\b(?:{_INTENT})\b[^.\n]{{0,30}}?\b(?:{_PLATFORMS})\b"
    rf"|\b(?:{_PLATFORMS})\s{{1,3}}me\b"
    rf"|\bsend\s{{1,3}}me\s{{1,3}}an?\s{{1,3}}e-?mail\b"
    rf"|\b(?:{_PLATFORMS})\s{{0,3}}(?:id|number|handle|username)?\s{{0,3}}:\s{{0,3}}[\w@+.]"
)

_MAIL_PROVIDERS = r"(?:gmail|googlemail|yahoo|outlook|hotmail|live|proton(?:mail)?|icloud|gmx|mail)"
_OBFUSCATED_DOT = re.compile(
    r"(?i)[ \t]{0,3}[\[({][ \t]{0,3}(?:dot|\.)[ \t]{0,3}[\])}][ \t]{0,3}"
    r"|[ \t]{1,3}dot[ \t]{1,3}(?=(?:com|net|org|io|dev|me|co)\b)"
)
_OBFUSCATED_AT = re.compile(
    r"(?i)[ \t]{0,3}[\[({][ \t]{0,3}(?:at|@)[ \t]{0,3}[\])}][ \t]{0,3}"
    r"|[ \t]{1,3}@[ \t]{1,3}"
    rf"|[ \t]{{1,3}}at[ \t]{{1,3}}(?={_MAIL_PROVIDERS}\.)"
)


def invisible_positions(text: str) -> list[int]:
    """Indexes of characters a reader cannot see.

    Emoji presentation is allowed: a variation selector 16 or zero width joiner
    directly after a symbol (or after another such joiner). Zero width non joiner,
    needed in Persian, is flagged on purpose because bids are written in English.
    """
    found: list[int] = []
    for index, char in enumerate(text):
        if char in _ALLOWED_CONTROLS or not _is_invisible(char):
            continue
        if char in (_VARIATION_SELECTOR_16, _ZERO_WIDTH_JOINER) and index > 0:
            previous = text[index - 1]
            if (
                unicodedata.category(previous) in _EMOJI_CATEGORIES
                or previous == _VARIATION_SELECTOR_16
            ):
                continue
        found.append(index)
    return found


def _is_invisible(char: str) -> bool:
    code = ord(char)
    if unicodedata.category(char) in _INVISIBLE_CATEGORIES:
        return True
    return any(low <= code <= high for low, high in _DEFAULT_IGNORABLE_RANGES)


def has_invisible(text: str) -> bool:
    return bool(invisible_positions(text))


def visible_nfkc(text: str) -> str:
    """NFKC with invisible characters removed. Used for links: no look alike folding."""
    capped = unicodedata.normalize("NFKC", text[:MAX_SCAN_CHARS])
    return "".join(c for c in capped if c in _ALLOWED_CONTROLS or not _is_invisible(c))


def fold_for_wording(visible: str) -> str:
    """Fold Cyrillic and Greek look alikes so wording checks cannot be dodged."""
    return visible.translate(_CONFUSABLES)


def deobfuscate(text: str) -> str:
    """Undo ``(dot)``, ``[at]`` and similar. Dots first so ``x at gmail dot com`` works."""
    return _OBFUSCATED_AT.sub("@", _OBFUSCATED_DOT.sub(".", text))


def explicit_links(visible: str) -> list[str]:
    links = LINK_EXPLICIT.findall(visible)
    for match in LINK_BARE_PATH.finditer(visible):
        host = match.group(0).split("/", 1)[0]
        # Capitalised names with a slash ("ASP.NET/Core") read as tech names.
        if host == host.lower():
            links.append(match.group(0))
    return links


def bare_hosts(visible: str) -> list[str]:
    return [h for h in LINK_BARE_HOST.findall(visible) if h == h.lower()]


def strip_links(text: str) -> str:
    return LINK_BARE_PATH.sub(" ", LINK_EXPLICIT.sub(" ", text))


def has_email(text: str) -> bool:
    return bool(EMAIL.search(text))


def has_phone(text: str) -> bool:
    def _drop_short(match: re.Match[str]) -> str:
        # Order references are never phone numbers; other shapes only when short.
        token = match.group(0)
        digits = sum(ch.isdigit() for ch in token)
        return " " if token.startswith("#") or digits < 9 else token

    return bool(PHONE.search(_NUMBER_SHAPES.sub(_drop_short, strip_links(text))))


def has_handle(text: str) -> bool:
    return bool(HANDLE.search(strip_links(text)))


def utf16_length(text: str) -> int:
    """Length as Telegram counts it (UTF-16 code units, so most emoji count as 2)."""
    return len(text.encode("utf-16-le")) // 2
