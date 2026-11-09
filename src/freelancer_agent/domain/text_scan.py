"""Shared text patterns for proposal checks and injection heuristics. Pure.

Every pattern here runs on attacker controlled text, so each one is bounded and
anchored to keep matching linear (a quadratic email pattern was found in review).
This source file is plain ASCII: special characters are built from code points.
"""

from __future__ import annotations

import re
import unicodedata

# Untrusted text longer than this is scanned only up to the cap and flagged; the
# pipeline sends the LLM the same capped text, so nothing hides beyond the scan.
MAX_SCAN_CHARS = 50_000

_ALLOWED_CONTROLS = frozenset("\n\r\t")
# Invisible or deceptive characters that are not format (Cf) or private use:
# variation selectors, Hangul fillers, line and paragraph separators, braille blank.
_EXTRA_INVISIBLE = frozenset(
    [chr(c) for c in range(0xFE00, 0xFE10)]
    + [chr(c) for c in range(0xE0100, 0xE01F0)]
    + [chr(c) for c in (0x115F, 0x1160, 0x3164, 0xFFA0, 0x2028, 0x2029, 0x2800)]
)
_INVISIBLE_CATEGORIES = frozenset({"Cf", "Co", "Cn", "Cs"})

# Latin look alikes from Cyrillic and Greek that NFKC does not fold.
_CONFUSABLES = str.maketrans(
    {
        0x0430: "a", 0x0435: "e", 0x043E: "o", 0x0440: "p", 0x0441: "c", 0x0443: "y",
        0x0445: "x", 0x0456: "i", 0x0458: "j", 0x0455: "s", 0x0410: "A", 0x0415: "E",
        0x041E: "O", 0x0420: "P", 0x0421: "C", 0x0425: "X", 0x0406: "I", 0x0405: "S",
        0x0391: "A", 0x0395: "E", 0x039F: "O", 0x03BF: "o", 0x0399: "I", 0x03B1: "a",
    }
)  # fmt: skip

URL_WITH_SCHEME = re.compile(r"(?i)\b(?:https?|hxxps?|ftp)://[^\s<>\"']{1,2048}")
# Scheme less links: a known TLD keeps "Node.js" and "Next.js" from matching.
URL_BARE = re.compile(
    r"(?i)(?<![\w@.-])(?:www\.)?(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.){1,8}"
    r"(?:com|net|org|io|dev|me|co|app|ai|xyz|info|biz|gg|ly|link|site|online|tv|to|sh|so|"
    r"us|uk|de|fr|ru|in|cn|br|nl|eu|ch|it|es|pk|bd|ng)\b(?:/[^\s<>\"']{0,2048})?"
)
EMAIL = re.compile(r"(?i)(?<![\w.+-])[\w.+-]{1,64}@[\w-]{1,63}(?:\.[\w-]{1,63}){1,8}\b")
HANDLE = re.compile(r"(?<![\w.@])@[A-Za-z0-9_]{3,32}\b")
# Nine or more digits, optionally separated: year ranges (eight digits) do not match.
PHONE = re.compile(r"(?<![\w+])\+?\d(?:[ ().\-/]{0,3}\d){8,20}(?!\w)")
_PLATFORMS = (
    r"whats\s?app|telegram|skype|signal|wechat|discord|viber|instagram|insta|facebook|"
    r"messenger|linkedin|teams|zoom|slack|gmail|e-?mail"
)
# Off platform contact needs intent next to a platform, so "I built Telegram bots"
# passes while "message me on Telegram" or "my WhatsApp:" does not.
OFF_PLATFORM = re.compile(
    rf"(?i)\b(?:contact|reach|message|text|call|add|ping|dm|talk\s+to|write\s+to|email)"
    rf"\s+(?:me|us)\b[^.\n]{{0,40}}?\b(?:on|via|at|through|over|outside)\b"
    rf"|\b(?:my|our)\s+(?:{_PLATFORMS})\b"
    rf"|\b(?:{_PLATFORMS})\s*(?::|\b(?:number|id|handle|username|account)\b)"
)

_COMMON_TLDS = r"(?:com|net|org|io|dev|me|co|app|ai|info)"
_OBFUSCATED_DOT = re.compile(
    rf"(?i)\s*[\[({{]\s*(?:dot|\.)\s*[\])}}]\s*|\s+dot\s+(?={_COMMON_TLDS}\b)"
)
# Runs after dots are restored, so "name at gmail dot com" becomes an address.
_OBFUSCATED_AT = re.compile(
    rf"(?i)\s*[\[({{]\s*(?:at|@)\s*[\])}}]\s*|\s+@\s+|\s+at\s+(?=[\w-]{{1,63}}\.{_COMMON_TLDS}\b)"
)


def is_invisible(char: str) -> bool:
    if char in _ALLOWED_CONTROLS:
        return False
    category = unicodedata.category(char)
    return category in _INVISIBLE_CATEGORIES or category == "Cc" or char in _EXTRA_INVISIBLE


def has_invisible(text: str) -> bool:
    return any(is_invisible(c) for c in text)


def normalize_for_scan(text: str) -> str:
    """Fold look alikes, drop invisible characters, undo common link obfuscation."""
    folded = unicodedata.normalize("NFKC", text[:MAX_SCAN_CHARS]).translate(_CONFUSABLES)
    visible = "".join(c for c in folded if not is_invisible(c))
    return _OBFUSCATED_AT.sub("@", _OBFUSCATED_DOT.sub(".", visible))


def find_links(scanned: str) -> list[str]:
    return URL_WITH_SCHEME.findall(scanned) + URL_BARE.findall(scanned)


# Number shapes that are not phone numbers: ISO dates, clock times, version
# numbers and order references. Removed before the phone check.
_NOT_PHONE = re.compile(
    r"\b\d{4}-\d{2}-\d{2}\b|\b\d{1,2}:\d{2}\b|\b\d{1,4}(?:\.\d{1,4}){1,3}\b|#\d{1,20}\b"
)


def without_links(scanned: str) -> str:
    return URL_BARE.sub(" ", URL_WITH_SCHEME.sub(" ", scanned))


def has_contact_details(scanned: str) -> bool:
    """Emails anywhere; phone numbers or @handles outside of links."""
    if EMAIL.search(scanned):
        return True
    rest = without_links(scanned)
    return bool(PHONE.search(_NOT_PHONE.sub(" ", rest)) or HANDLE.search(rest))


def utf16_length(text: str) -> int:
    """Length as Telegram counts it (UTF-16 code units, so most emoji count as 2)."""
    return len(text.encode("utf-16-le")) // 2
