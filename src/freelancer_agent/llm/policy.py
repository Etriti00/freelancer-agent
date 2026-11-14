"""Pure rules for calling models: schemas, corrections, cost, sizes and backoff.

No I/O here, so every rule is unit tested directly; ``service`` applies them.
"""

from __future__ import annotations

import math
from decimal import ROUND_CEILING, Decimal
from typing import Any, cast

from pydantic import BaseModel, ValidationError

MAX_ATTEMPTS = 3
# A timeout may already have been billed, so it is retried at most once.
MAX_TIMEOUTS = 2
BACKOFF_BASE_S = 1.0
BACKOFF_CAP_S = 20.0
# A provider's retry-after is honoured, but no single wait exceeds this.
RETRY_AFTER_CAP_S = 60.0
# A correction quotes at most this many schema errors, by location and type only.
MAX_REPORTED_ERRORS = 10
MAX_LOCATION_CHARS = 80
UNEXPECTED_FIELD = "(unexpected field)"
# System plus user text per attempt, in UTF-8 bytes. A token covers at least one
# byte, so this bounds the input tokens of one attempt (with the schema and a
# correction, still far below the 100,000 token prompt size above which Haiku 5.5
# is priced five times higher) and keeps the lost reply estimate a true bound.
MAX_PROMPT_BYTES = 60_000


def utf8_size(*texts: str) -> int:
    """The UTF-8 size of ``texts``; text with an unpaired surrogate is refused.

    Such text cannot be sent at all (the request body is strict UTF-8), so it is
    rejected here, before any attempt. The error is raised after the loop so it
    chains nothing: an encoding error carries the whole text it failed on.
    """
    total = 0
    encodable = True
    for text in texts:
        try:
            total += len(text.encode("utf-8"))
        except UnicodeEncodeError:
            encodable = False
    if not encodable:
        raise ValueError("the prompt is not valid UTF-8 (it has an unpaired surrogate)")
    return total


def json_schema_for(schema: type[BaseModel]) -> dict[str, Any]:
    """The model's JSON schema with every object closed to extra properties.

    Output models also forbid extra fields themselves, and the same Pydantic
    model validates every response, so constraints a provider cannot express in
    its structured output are still enforced. A free form mapping (a ``dict``
    field of any value type, or a model that allows extra fields) is refused:
    structured output would force it empty.
    """
    document = schema.model_json_schema()
    _close_objects(document)
    return document


def _close_objects(node: object) -> None:
    if isinstance(node, dict):
        mapping = cast(dict[str, Any], node)
        if mapping.get("type") == "object":
            # Pydantic emits a schema for dict[str, X], true for dict[str, Any], a
            # bare dict and extra="allow", and false or nothing for closed models.
            if mapping.get("additionalProperties", False) is not False:
                raise ValueError("output models cannot have free form mapping fields")
            mapping["additionalProperties"] = False
        for value in mapping.values():
            _close_objects(value)
    elif isinstance(node, list):
        for item in cast(list[Any], node):
            _close_objects(item)


def declared_fields(schema: dict[str, Any]) -> frozenset[str]:
    """Every property name the schema declares, at any depth."""
    names: set[str] = set()

    def walk(node: object) -> None:
        if isinstance(node, dict):
            mapping = cast(dict[str, Any], node)
            properties = mapping.get("properties")
            if isinstance(properties, dict):
                names.update(cast(dict[str, Any], properties))
            for value in mapping.values():
                walk(value)
        elif isinstance(node, list):
            for item in cast(list[Any], node):
                walk(item)

    walk(schema)
    return frozenset(names)


def correction_message(user: str, error: ValidationError, known_fields: frozenset[str]) -> str:
    """The original request plus what was wrong, by declared field and error type.

    Nothing from the rejected output is quoted back: not its values, and not
    keys the model invented (an extra key can carry injected instructions), which
    appear as a fixed placeholder. Error types are Pydantic's own identifiers.
    """
    problems = [
        f"- {_location(item['loc'], known_fields)}: {item['type']}"
        for item in error.errors(include_input=False, include_url=False)[:MAX_REPORTED_ERRORS]
    ]
    return (
        f"{user}\n\nYour previous reply did not match the required JSON schema:\n"
        + "\n".join(problems)
        + "\nReply again with only JSON that matches the schema."
    )


def _location(loc: tuple[int | str, ...], known_fields: frozenset[str]) -> str:
    parts = [
        str(part) if isinstance(part, int) or part in known_fields else UNEXPECTED_FIELD
        for part in loc
    ]
    return (".".join(parts) or "(root)")[:MAX_LOCATION_CHARS]


def cost_usd_micros(
    input_tokens: int,
    output_tokens: int,
    input_usd_per_mtok: Decimal,
    output_usd_per_mtok: Decimal,
) -> int:
    """Cost in millionths of a USD, rounded up so the cap is never undercounted.

    A price per million tokens in USD is exactly the price per token in micros.
    """
    if input_tokens < 0 or output_tokens < 0:
        raise ValueError("token counts must not be negative")
    total = input_tokens * input_usd_per_mtok + output_tokens * output_usd_per_mtok
    return int(total.to_integral_value(rounding=ROUND_CEILING))


def worst_case_input_tokens(*texts: str) -> int:
    """An upper bound on the input tokens of a request carrying ``texts``.

    Every token covers at least one byte, so the UTF-8 size bounds the token
    count; the request's fixed overhead is covered by a margin.
    """
    return utf8_size(*texts) + 1_000


def backoff_seconds(attempt: int, jitter: float) -> float:
    """Delay before retry number ``attempt`` (1 based): exponential, capped, jittered.

    ``jitter`` is a uniform draw in [0, 1). Equal jitter (between half and all of
    the exponential delay) keeps a minimum wait while spreading retries of
    concurrent runs instead of synchronising them.
    """
    if attempt < 1:
        raise ValueError("attempt numbers start at 1")
    if not 0 <= jitter < 1:
        raise ValueError("jitter must be in [0, 1)")
    ceiling = min(BACKOFF_CAP_S, BACKOFF_BASE_S * math.pow(2, attempt - 1))
    return ceiling * (0.5 + jitter / 2)


def retry_wait_seconds(attempt: int, jitter: float, retry_after_s: float | None) -> float:
    """The backoff, or the provider's requested wait when that is longer (capped)."""
    wait = backoff_seconds(attempt, jitter)
    if retry_after_s is not None and math.isfinite(retry_after_s) and retry_after_s > 0:
        wait = max(wait, min(retry_after_s, RETRY_AFTER_CAP_S))
    return wait
