"""Approval tokens: minting a card's token set and hashing a tapped one. No I/O.

A token is 128 random bits, URL safe base64 without padding (22 characters), so
``t:<token>`` stays far below Telegram's 64 byte callback limit. Raw tokens go
only into the buttons of the owner's card; the database keeps their SHA 256
(spec section 8). Imported only by ``pipeline/cards.py`` and the decide handler,
never by the MCP server (ADR 0004).
"""

from __future__ import annotations

import hashlib
import re
import secrets
from dataclasses import dataclass

from freelancer_agent.telegram.render import Action

TOKEN_BYTES = 16
RAW_TOKEN = re.compile(r"^[A-Za-z0-9_-]{22}$")


@dataclass(frozen=True, slots=True)
class TokenSet:
    """One card's tokens: ``raw`` for the buttons, ``hashes`` for the database."""

    raw: dict[Action, str]
    hashes: dict[Action, str]


def mint_token_set(actions: tuple[Action, ...] = tuple(Action)) -> TokenSet:
    """A fresh, distinct token for each action."""
    if not actions or len(set(actions)) != len(actions):
        raise ValueError("a token set needs distinct actions")
    raw = {action: secrets.token_urlsafe(TOKEN_BYTES) for action in actions}
    return TokenSet(raw=raw, hashes={action: token_hash(token) for action, token in raw.items()})


def mint_token() -> tuple[str, str]:
    """One token that belongs to no card: the raw one and its hash."""
    raw = secrets.token_urlsafe(TOKEN_BYTES)
    return raw, token_hash(raw)


def token_hash(raw: str) -> str:
    """The stored form of a raw token; refuses anything a mint could not produce."""
    if not RAW_TOKEN.fullmatch(raw):
        raise ValueError("not a raw approval token")
    return hashlib.sha256(raw.encode("ascii")).hexdigest()
