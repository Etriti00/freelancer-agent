"""Pure rules for calling models: schemas, corrections, cost and backoff.

No I/O here, so every rule is unit tested directly; ``service`` applies them.
"""

from __future__ import annotations

import math
from decimal import ROUND_CEILING, Decimal
from typing import Any, cast

from pydantic import BaseModel, ValidationError

MAX_ATTEMPTS = 3
BACKOFF_BASE_S = 1.0
BACKOFF_CAP_S = 20.0
# A correction quotes at most this many schema errors, by location and type only.
MAX_REPORTED_ERRORS = 10


def json_schema_for(schema: type[BaseModel]) -> dict[str, Any]:
    """The model's JSON schema with every object closed to extra properties.

    Structured output requires closed objects; output models also forbid extra
    fields themselves, and the same Pydantic model validates every response.
    """
    document = schema.model_json_schema()
    _close_objects(document)
    return document


def _close_objects(node: object) -> None:
    if isinstance(node, dict):
        mapping = cast(dict[str, Any], node)
        if mapping.get("type") == "object":
            mapping["additionalProperties"] = False
        for value in mapping.values():
            _close_objects(value)
    elif isinstance(node, list):
        for item in cast(list[Any], node):
            _close_objects(item)


def correction_message(user: str, error: ValidationError) -> str:
    """The original request plus what was wrong, by field and error type only.

    The rejected values are never quoted back: they are model output that may
    carry injected instructions, and they could be long.
    """
    problems = [
        f"- {'.'.join(str(part) for part in item['loc']) or '(root)'}: {item['type']}"
        for item in error.errors(include_input=False, include_url=False)[:MAX_REPORTED_ERRORS]
    ]
    return (
        f"{user}\n\nYour previous reply did not match the required JSON schema:\n"
        + "\n".join(problems)
        + "\nReply again with only JSON that matches the schema."
    )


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
