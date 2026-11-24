"""Shared text scanning for proposal checks and injection heuristics. Pure.

Every pattern runs on attacker controlled text, so every quantifier is bounded,
including whitespace (an unbounded ``\\s*`` before a literal was quadratic).
This source file is plain ASCII: special characters are built from code points.

Two kinds of results come out of here. High precision findings (invisible
characters, real email addresses, phone numbers, explicit links) may block a
proposal. Ambiguous findings (bare or capitalised hosts, handles, contact
wording, obfuscated or split contacts) are warnings: the owner sees every
character before approving, and the critic sees the warnings (ADR 0005).

Known trade off: a plain run of nine or more digits (or an IPv4 address) blocks
as a possible phone number. That is rare in bids and safer than letting numbers through.
"""

from __future__ import annotations

import re
import unicodedata
from functools import cache, lru_cache

# Untrusted text longer than this is scanned only up to the cap and flagged; the
# pipeline sends the LLM the same capped text, so nothing hides beyond the scan.
# The cap applies again after NFKC, which can expand some characters 18 fold.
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
# A single VS16 may follow a pictographic symbol (So), a non ASCII Sm or Sk symbol
# (arrows), or a keycap base only when the keycap mark U+20E3 follows it.
_VS16_SYMBOL_CATEGORIES = frozenset({"Sm", "Sk"})
_KEYCAP_BASES = frozenset("0123456789#*")
_KEYCAP_MARK = chr(0x20E3)

# Latin look alikes from Cyrillic and Greek that NFKC does not fold. Used only to
# match wording; links are judged on unfolded text so a homograph stays visible.
_CONFUSABLES = str.maketrans(
    {
        0x0430: "a", 0x0435: "e", 0x043E: "o", 0x0440: "p", 0x0441: "c", 0x0443: "y",
        0x0445: "x", 0x0456: "i", 0x0458: "j", 0x0455: "s", 0x0410: "A", 0x0415: "E",
        0x041E: "O", 0x0420: "P", 0x0421: "C", 0x0425: "X", 0x0406: "I", 0x0405: "S",
        0x0391: "A", 0x0395: "E", 0x039F: "O", 0x03BF: "o", 0x0399: "I", 0x03B1: "a",
        0x0131: "i",  # Turkish dotless i, allowed in names, so folded for wording
    }
)  # fmt: skip
# Ideographic and small full stops act as dots in some link parsers.
_DOT_LIKE = str.maketrans({0x3002: ".", 0xFF61: ".", 0xFE52: "."})

_KNOWN_TLDS = frozenset(
    [
        "com",
        "net",
        "org",
        "io",
        "dev",
        "me",
        "co",
        "app",
        "ai",
        "xyz",
        "info",
        "biz",
        "gg",
        "ly",
        "link",
        "site",
        "online",
        "tv",
        "to",
        "sh",
        "so",
        "tech",
        "pro",
        "shop",
        "store",
        "us",
        "uk",
        "de",
        "fr",
        "ru",
        "in",
        "cn",
        "br",
        "nl",
        "eu",
        "ch",
        "it",
        "es",
        "pk",
        "bd",
        "ng",
        "ee",
        "cc",
        "ws",
        # Seen in review probes as personal page domains.
        "rs",
        "al",
        "xk",
        "ca",
        "pl",
        "top",
        "live",
        "club",
        "click",
        "space",
    ]
)
# Link shorteners and chat links: always contact routes, whatever their case.
_CONTACT_HOSTS = frozenset(
    [
        "t.me",
        "telegram.me",
        "wa.me",
        "m.me",
        "bit.ly",
        "tinyurl.com",
        "linktr.ee",
        "discord.gg",
        "discord.com",
        "instagram.com",
        "ig.me",
        "goo.gl",
        "forms.gle",
        "youtu.be",
        "lnk.bio",
        "is.gd",
        "rb.gy",
        "cutt.ly",
        "t.co",
        "calendly.com",
    ]
)
# Extensions that are also country domains: never ignored, only warned about.
_AMBIGUOUS_EXTENSIONS = frozenset(["sh", "rs", "md", "py"])
# A bare "name.ext/..." whose last part is a source file extension is a file path,
# not a link. Everything else with a path is treated as a link (fails closed).
_FILE_EXTENSIONS = frozenset(
    [
        *("js", "mjs", "cjs", "ts", "tsx", "jsx", "py", "pyi", "json", "md", "mdx"),
        *("yml", "yaml", "toml", "lock", "css", "scss", "html", "htm", "vue", "svelte"),
        *("go", "rs", "rb", "php", "java", "kt", "cs", "cpp", "hpp", "sql", "sh", "ps1"),
        *("env", "txt", "xml", "csv", "ini", "cfg"),
        # Media and documents. zip, mov and ai are real domains and stay out.
        *("png", "jpg", "jpeg", "gif", "svg", "webp", "avif", "ico", "pdf", "doc", "docx"),
        *("xls", "xlsx", "ppt", "pptx", "odt", "mp3", "mp4", "wav", "webm", "psd", "fig"),
        "sketch",
    ]
)

# Explicit links: any scheme (including obfuscated ones like hxxps), a protocol
# relative //host, or a www. host.
LINK_EXPLICIT = re.compile(
    r"(?i)(?:\b[a-z][a-z0-9+.-]{1,15}://|(?<![\w:/])//(?=[\w-]{1,63}\.)|\bwww\.)"
    r"[^\s<>\"']{1,2048}"
)
# Bare host with a path, such as t.me/name or linkedin.com/in/name. Host labels use
# \w so look alike letters are captured (and then refused as non ASCII).
LINK_BARE_PATH = re.compile(
    r"(?<![\w@./-])((?:[\w-]{1,63}\.){1,8}([^\W\d_]{2,24})\.?)/[^\s<>\"']{1,2048}"
)
# Bare host without a path, such as "etrit.dev" or "Booking.com".
LINK_BARE_HOST = re.compile(r"(?<![\w@./-])(?:[\w-]{1,63}\.){1,8}([^\W\d_]{2,24})\b(?![\w/-])")
EMAIL = re.compile(r"(?i)(?<![\w.+-])[\w.+-]{1,64}@[\w-]{1,63}(?:\.[\w-]{1,63}){1,8}\b")
# Lower case handles not used as code: decorators (@Component), packages
# (@types/node) and CSS at rules (@media.x) are skipped.
HANDLE = re.compile(r"(?<![\w.@])@[a-z0-9_]{3,32}\b(?![/(.\w])")
PHONE = re.compile(r"(?<![\w+])\+?\d(?:[ ().\-/]{0,3}\d){8,20}(?!\w)")
# Number shapes that are not phone numbers: valid ISO and US dates, clock times,
# version numbers (each only when shorter than nine digits) and order references.
_NUMBER_SHAPES = re.compile(
    r"\b(?:19|20)\d{2}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])\b"
    r"|\b(?:0?[1-9]|1[0-2])/(?:0?[1-9]|[12]\d|3[01])/(?:(?:19|20)\d{2}|\d{2})\b"
    r"|\b(?:[01]?\d|2[0-3]):[0-5]\d\b"
    r"|\b\d{1,4}(?:\.\d{1,4}){1,3}\b|#\d{1,20}\b"
)
# Digits outside known shapes in a phone shaped run: fewer than this is noise.
_SPLIT_PHONE_MIN_DIGITS = 4

_PLATFORMS = (
    r"whats\s?app|telegram|skype|signal|wechat|discord|viber|instagram|facebook|"
    r"messenger|linkedin|teams|zoom|slack|e-?mail|ig|tg|wa"
)
_INTENT = (
    r"contact|reach|message|text|call|ping|dm|write|talk|chat|find|add|connect|"
    r"move|continue|switch|hit\s{1,3}me\s{1,3}up|drop\s{1,3}me\s{1,3}a\s{1,3}line"
)
# Platform and intent together, "<platform> me", "send me an email", a platform
# followed by a value ("Skype: x", "Telegram is x", "on Telegram as x"), or a
# platform followed by a handle shaped token. Freelancer and "chat" alone are fine.
OFF_PLATFORM = re.compile(
    rf"(?i)\b(?:{_INTENT})\b[^.\n]{{0,30}}?\b(?:{_PLATFORMS})\b"
    rf"|\b(?:{_PLATFORMS})\s{{1,3}}me\b"
    rf"|\bsend\s{{1,3}}me\s{{1,3}}an?\s{{1,3}}e-?mail\b"
    # Taking the work or the payment off Freelancer, which its terms forbid. A
    # payment or work word must come first: "scrape prices off the site" and "a
    # wrapper around the platform API" are ordinary project wording.
    r"|\b(?:pay(?:ment)?|paid|work|deal|settle|contract|transaction|continue)\b[^.\n]{0,30}?"
    r"\b(?:outside|off|bypass(?:ing)?)\s{1,3}(?:of\s{1,3})?(?:the\s{1,3})?"
    r"(?:freelancer|platform|site)\b"
    r"|\bpay\s{1,3}(?:me\s{1,3})?directly\b"
    rf"|\b(?:{_PLATFORMS})\s{{0,3}}(?:id|number|handle|username)?\s{{0,3}}"
    rf"(?::|=|\(|\bis\b|\bas\b)\s{{0,3}}@?[\w+.]"
    rf"|\b(?:{_PLATFORMS})\s{{1,3}}@?[a-z][a-z0-9]{{0,29}}[_.\d][\w.]{{1,30}}"
    # A dash with a space on one side, then a handle shaped value or a Skype id;
    # "Telegram - based alerts" has no handle shape and stays quiet.
    rf"|\b(?:{_PLATFORMS})(?:\s{{1,3}}-|-\s{{1,3}})\s{{0,3}}"
    rf"(?:live:[\w.]{{1,30}}|@?[a-z][a-z0-9]{{0,29}}[_.\d][\w.]{{0,30}})"
)

_MAIL_PROVIDERS = (
    r"(?:gmail|googlemail|yahoo|yandex|outlook|hotmail|live|proton(?:mail)?|icloud|gmx|mail)"
)
_OBFUSCATED_DOT = re.compile(
    r"(?i)[ \t]{0,3}[\[({][ \t]{0,3}(?:dot|\.)[ \t]{0,3}[\])}][ \t]{0,3}"
    r"|[ \t]{1,3}dot[ \t]{1,3}(?=[a-z]{2,24}\b)"
)
_OBFUSCATED_AT_MARKED = re.compile(
    r"(?i)[ \t]{0,3}[\[({][ \t]{0,3}(?:at|@)[ \t]{0,3}[\])}][ \t]{0,3}|[ \t]{1,3}@[ \t]{1,3}"
)
# Plain " at " only becomes "@" before a mail provider, or (when the text also
# spelled out a dot) before any domain: "engineer at Booking.com" stays prose.
_PLAIN_AT_PROVIDER = re.compile(rf"(?i)[ \t]{{1,3}}at[ \t]{{1,3}}(?={_MAIL_PROVIDERS}\.)")
_PLAIN_AT_DOMAIN = re.compile(r"(?i)[ \t]{1,3}at[ \t]{1,3}(?=[\w-]{1,63}\.[a-z]{2,24}\b)")


def invisible_positions(text: str) -> list[int]:
    """Indexes of characters a reader cannot see.

    Emoji presentation is allowed narrowly: one VS16 directly after a symbol or a
    keycap base, and a ZWJ only between two emoji. Longer runs could encode data
    in their length, so they are flagged. Zero width non joiner, needed in
    Persian, is flagged on purpose because bids are written in English.
    """
    found: list[int] = []
    for index, char in enumerate(text):
        if char in _ALLOWED_CONTROLS or not _is_invisible(char):
            continue
        previous = text[index - 1] if index > 0 else ""
        following = text[index + 1] if index + 1 < len(text) else ""
        if char == _VARIATION_SELECTOR_16 and _is_vs16_base(previous, following):
            continue
        if char == _ZERO_WIDTH_JOINER and _joins_emoji(previous, following, text, index):
            continue
        found.append(index)
    return found


def _is_vs16_base(previous: str, following: str) -> bool:
    if not previous:
        return False
    if previous in _KEYCAP_BASES:
        return following == _KEYCAP_MARK
    category = unicodedata.category(previous)
    return category == "So" or (category in _VS16_SYMBOL_CATEGORIES and not previous.isascii())


def _joins_emoji(previous: str, following: str, text: str, index: int) -> bool:
    if not following or unicodedata.category(following) != "So":
        return False
    if previous and unicodedata.category(previous) in ("So", "Sk"):
        return True
    # Emoji, VS16, ZWJ: the VS16 must itself sit on an emoji.
    # Emoji, VS16, ZWJ, emoji: the VS16 must sit on a pictographic symbol.
    return (
        previous == _VARIATION_SELECTOR_16
        and index >= 2
        and unicodedata.category(text[index - 2]) == "So"
    )


_ASCII_VISIBLE = frozenset(chr(c) for c in range(0x20, 0x7F))


def _is_invisible(char: str) -> bool:
    # Printable ASCII is the overwhelming majority of real text and never invisible.
    if char in _ASCII_VISIBLE:
        return False
    return _is_invisible_slow(char)


# Bounded: untrusted text can contain any of 1.1 million code points, and an unbounded
# cache would grow to about 100 MB for the life of the process. 65,536 entries stay a
# few MB and still avoid thrashing on large non Latin inputs (measured in review).
@lru_cache(maxsize=65_536)
def _is_invisible_slow(char: str) -> bool:
    """Category and range lookup, cached per distinct character."""
    code = ord(char)
    if unicodedata.category(char) in _INVISIBLE_CATEGORIES:
        return True
    return any(low <= code <= high for low, high in _DEFAULT_IGNORABLE_RANGES)


def has_invisible(text: str) -> bool:
    return bool(invisible_positions(text))


def visible_nfkc(text: str) -> str:
    """NFKC with invisible characters removed and dot like characters folded.

    Used for links, so no look alike folding happens here.
    """
    normalized = _nfkc_capped(text[:MAX_SCAN_CHARS])
    visible = "".join(c for c in normalized if c in _ALLOWED_CONTROLS or not _is_invisible(c))
    return visible.translate(_DOT_LIKE)


_NFKC_CHUNK = 2_000


@cache
def _composition_followers() -> frozenset[str]:
    """Characters that can be the second half of a canonical composition.

    Built from the Unicode data: the second code point of every two part canonical
    decomposition (an over approximation, which only makes splits rarer), plus the
    Hangul vowel and trailing jamo that compose algorithmically.
    """
    followers: set[str] = set()
    for code in range(0x30000):  # every canonical decomposition lies below this
        mapping = unicodedata.decomposition(chr(code))
        parts = mapping.split()
        if len(parts) == 2 and not mapping.startswith("<"):
            followers.add(chr(int(parts[1], 16)))
    followers.update(chr(c) for c in range(0x1161, 0x1176))
    followers.update(chr(c) for c in range(0x11A8, 0x11C3))
    return frozenset(followers)


def _safe_split(text: str, index: int) -> bool:
    """Whether NFKC of ``text`` equals NFKC of the parts split before ``index``.

    Decided from the right side only, so no amount of left context can matter: the
    character must decompose to a starter (combining class 0, so nothing reorders
    across the split) that can never be the second half of a composition (so
    nothing on the left can compose with it, however long the composing run).
    """
    decomposed = unicodedata.normalize("NFKD", text[index])
    if not decomposed:
        return False
    first = decomposed[0]
    return unicodedata.combining(first) == 0 and first not in _composition_followers()


def _nfkc_capped(text: str) -> str:
    """NFKC that stops once the output reaches the scan cap.

    Some characters expand up to 18 fold, so normalizing all input and truncating
    afterwards does work the scan then throws away. Chunks end only where
    ``_safe_split`` proves the split cannot change the result, so the output is
    exactly ``normalize("NFKC", text)[:MAX_SCAN_CHARS]``.
    """
    parts: list[str] = []
    produced = 0
    start = 0
    while start < len(text) and produced < MAX_SCAN_CHARS:
        end = min(start + _NFKC_CHUNK, len(text))
        while end < len(text) and not _safe_split(text, end):
            end += 1
        chunk = unicodedata.normalize("NFKC", text[start:end])
        parts.append(chunk)
        produced += len(chunk)
        start = end
    return "".join(parts)[:MAX_SCAN_CHARS]


# Greek letters common in technical English that look like no Latin letter: mu
# (the micro sign becomes mu under NFKC, as in 50 micro s), pi, lambda, Delta,
# Sigma, Omega.
_TECHNICAL_LETTERS = frozenset(chr(code) for code in (0x3BC, 0x3C0, 0x3BB, 0x394, 0x3A3, 0x3A9))
# European letters with no decomposition that names and places need.
_PLAIN_EUROPEAN = frozenset(
    chr(code)
    for code in (
        *(0xDF, 0x1E9E, 0x141, 0x142, 0xD8, 0xF8, 0xC6, 0xE6, 0x152, 0x153),
        *(0x110, 0x111, 0xD0, 0xF0, 0xDE, 0xFE, 0x126, 0x127),
        *(0x131, 0x18F, 0x259),  # Turkish dotless i, Azerbaijani schwa
    )
)
# Letterlike symbols such as the estimated sign stand in for letters but are not
# letters, so NFKC keeps them and the letter test alone would not see them.
_LETTERLIKE = range(0x2100, 0x2150)


def has_non_latin_letter(visible: str) -> bool:
    """Whether the text has a letter beyond plain Latin, or a letterlike symbol.

    Proposals are written in English (prompts/proposal), so other letters have
    no use there, while look alikes (Greek, Cyrillic, Armenian, Cherokee, and
    Latin small capitals and IPA "fancy text") can spell card markers, labels
    and contact wording that the word checks would not see. Allowed: ASCII
    letters, letters whose NFKD form starts with one (accented letters in
    names), a few European letters with no decomposition, and the technical
    Greek set. Judging every letter catches whole words of look alikes too.
    """
    return any(_beyond_plain_latin(char) for char in visible)


def _beyond_plain_latin(char: str) -> bool:
    if char.isascii() or char in _TECHNICAL_LETTERS or char in _PLAIN_EUROPEAN:
        return False
    if ord(char) in _LETTERLIKE:
        return True
    if not char.isalpha():
        return False
    base = unicodedata.normalize("NFKD", char)[:1]
    return not (base.isascii() and base.isalpha())


def fold_for_wording(visible: str) -> str:
    """Fold Cyrillic and Greek look alikes so wording checks cannot be dodged."""
    return visible.translate(_CONFUSABLES)


def deobfuscate(text: str) -> str:
    """Undo ``(dot)``, ``[at]``, ``x at gmail dot com`` and similar."""
    dotted = _OBFUSCATED_DOT.sub(".", text)
    marked = _OBFUSCATED_AT_MARKED.sub("@", dotted)
    plain_at = _PLAIN_AT_DOMAIN if dotted != text else _PLAIN_AT_PROVIDER
    return plain_at.sub("@", marked)


def _host_kind(host: str, tld: str) -> str:
    """``block`` for a link to refuse, ``warn`` for a likely name, ``ignore`` otherwise."""
    lowered = host.lower()
    if lowered.removeprefix("www.") in _CONTACT_HOSTS or not host.isascii():
        return "block"
    if tld.lower() in _AMBIGUOUS_EXTENSIONS:
        return "warn"  # .sh, .rs, .md, .py are file names and country domains
    if tld.lower() in _FILE_EXTENSIONS:
        return "ignore"  # file paths such as next.config.js/ts
    return "block" if host == lowered else "warn"


def explicit_links(visible: str) -> list[str]:
    """Links that must be on the allowlist or the proposal is blocked."""
    links = list(LINK_EXPLICIT.findall(visible))
    links += [
        m.group(0)
        for m in LINK_BARE_PATH.finditer(visible)
        if _host_kind(m.group(1).rstrip("."), m.group(2)) == "block"
    ]
    return links


def bare_hosts(visible: str) -> list[str]:
    """Hosts worth a warning: bare names, and capitalised hosts with a path."""
    hosts = [
        m.group(0)
        for m in LINK_BARE_HOST.finditer(visible)
        if m.group(1).lower() in _KNOWN_TLDS and m.group(0) == m.group(0).lower()
    ]
    hosts += [
        m.group(0)  # with its path, so the allowlist can judge the path too
        for m in LINK_BARE_PATH.finditer(visible)
        if _host_kind(m.group(1).rstrip("."), m.group(2)) == "warn"
    ]
    return hosts


def strip_links(text: str) -> str:
    """Remove links that are judged as links, so their paths are not read as numbers."""
    without_explicit = LINK_EXPLICIT.sub(" ", text)
    return LINK_BARE_PATH.sub(
        lambda m: " " if _host_kind(m.group(1).rstrip("."), m.group(2)) == "block" else m.group(0),
        without_explicit,
    )


def has_email(text: str) -> bool:
    return bool(EMAIL.search(text))


def _drop_number_shapes(text: str) -> str:
    def _drop(match: re.Match[str]) -> str:
        token = match.group(0)
        digits = sum(ch.isdigit() for ch in token)
        return " " if token.startswith("#") or digits < 9 else token

    return _NUMBER_SHAPES.sub(_drop, text)


def has_phone(text: str) -> bool:
    """A phone number outside dates, times, versions and order references (blocks)."""
    return bool(PHONE.search(_drop_number_shapes(strip_links(text))))


def has_split_phone(text: str) -> bool:
    """A phone shaped run hiding behind shapes, or a long order reference (warns)."""
    rest = strip_links(text)
    covered: set[int] = set()
    for shape in _NUMBER_SHAPES.finditer(rest):
        token = shape.group(0)
        if not token.startswith("#") and sum(ch.isdigit() for ch in token) < 9:
            covered.update(range(shape.start(), shape.end()))
    for match in PHONE.finditer(rest):
        uncovered = sum(
            1
            for offset, ch in enumerate(match.group(0))
            if ch.isdigit() and match.start() + offset not in covered
        )
        if uncovered >= _SPLIT_PHONE_MIN_DIGITS:
            return True
    return False


def has_handle(text: str) -> bool:
    return bool(HANDLE.search(strip_links(text)))


def utf16_length(text: str) -> int:
    """Length as Telegram counts it (UTF-16 code units, so most emoji count as 2)."""
    return len(text.encode("utf-16-le")) // 2
