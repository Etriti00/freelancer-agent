"""Versioned prompts and the labelled sections every model request is built from.

A prompt file (``<name>.v<version>.md`` in this package) holds only the system
rules. The user message is assembled in code from labelled sections (ADR 0005):
facts that code computed, then untrusted text written by strangers, each piece in
a block delimited with a random per call nonce. The system rules say that block
content is data and never instructions; instructions never appear inside a block.
"""

from __future__ import annotations

import re
import secrets
from dataclasses import dataclass
from functools import cache
from importlib import resources

_FILE = re.compile(r"^(?P<name>[a-z_]{1,32})\.v(?P<version>[1-9][0-9]{0,3})\.md$")
_LABEL = re.compile(r"^[a-z_]{1,32}$")
_NONCE_BYTES = 8


@dataclass(frozen=True, slots=True)
class Prompt:
    name: str
    version: int
    system: str

    @property
    def id(self) -> str:
        """What ``llm_calls.prompt_version`` records, for example ``triage@1``."""
        return f"{self.name}@{self.version}"


@cache
def load(name: str, version: int) -> Prompt:
    """The prompt file ``<name>.v<version>.md`` shipped in this package."""
    file_name = f"{name}.v{version}.md"
    if not _FILE.fullmatch(file_name):
        raise ValueError("a prompt is named by lowercase letters and a positive version")
    system = (
        resources.files("freelancer_agent.prompts").joinpath(file_name).read_text(encoding="utf-8")
    )
    return Prompt(name=name, version=version, system=system.strip())


def facts(label: str, lines: list[str]) -> str:
    """A section of facts computed by code; never contains client text."""
    _check_label(label)
    return f"## {label}\n" + "\n".join(f"- {line}" for line in lines)


def untrusted(label: str, text: str) -> str:
    """``text`` written by a stranger, inside a block only this call can close.

    The nonce is random per call and never in the text, so the text cannot end
    the block early and pose as instructions. Unpaired surrogates (possible in
    API JSON) cannot be sent as UTF-8 and become U+FFFD; nothing else changes.
    """
    _check_label(label)
    data = text.encode("utf-8", "surrogatepass").decode("utf-8", "replace")
    nonce = secrets.token_hex(_NONCE_BYTES)
    while nonce in data:
        nonce = secrets.token_hex(_NONCE_BYTES)
    return f'<untrusted source="{label}" id="{nonce}">\n{data}\n</untrusted id="{nonce}">'


def clip(text: str | None, limit: int) -> str:
    """At most ``limit`` characters, marking a cut so the model knows text is missing."""
    if not text:
        return ""
    return text if len(text) <= limit else text[:limit] + "\n[truncated]"


def _check_label(label: str) -> None:
    if not _LABEL.fullmatch(label):
        raise ValueError("a section label is lowercase letters and underscores")
