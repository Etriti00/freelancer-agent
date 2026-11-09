"""Shared text patterns for proposal checks and injection heuristics. Pure."""

from __future__ import annotations

import re
import unicodedata

# Zero width and bidirectional control characters hide or reorder text for the
# reader while the model still sees it. Built from code points so this source file
# itself contains no invisible characters.
_HIDDEN_RANGES = (
    (0x200B, 0x200F),
    (0x202A, 0x202E),
    (0x2060, 0x2064),
    (0x2066, 0x2069),
    (0xFEFF, 0xFEFF),
)
HIDDEN_CHARS = re.compile(
    "[" + "".join(f"{re.escape(chr(a))}-{re.escape(chr(b))}" for a, b in _HIDDEN_RANGES) + "]"
)
URL = re.compile(r"(?i)\b(?:https?://|www\.)[^\s<>\"']+")
EMAIL = re.compile(r"(?i)\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+\b")
# Nine or more digits, optionally separated by spaces, dots, dashes or parentheses.
# Nine keeps year ranges such as 2019-2026 (eight digits) from matching.
PHONE = re.compile(r"(?<!\w)\+?\d(?:[\s().-]*\d){8,}(?!\w)")
OFF_PLATFORM = re.compile(
    r"(?i)\b(?:whats\s?app|telegram|skype|signal|wechat|discord|viber)\b"
    r"|\b(?:contact|reach|message|email|call)\s+me\s+(?:at|on|via|outside)\b"
)


def normalize_for_scan(text: str) -> str:
    """NFKC fold look alike characters and drop hidden ones before matching."""
    return HIDDEN_CHARS.sub("", unicodedata.normalize("NFKC", text))


def utf16_length(text: str) -> int:
    """Length as Telegram counts it (UTF-16 code units, so most emoji count as 2)."""
    return len(text.encode("utf-16-le")) // 2
