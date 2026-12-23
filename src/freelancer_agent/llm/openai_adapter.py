"""OpenAI adapter: one configured GPT model behind ``ProviderAdapter``.

It uses the Responses API with a strict ``json_schema`` text format, so the reply
follows the schema's grammar; the service still validates it with the full
Pydantic model. Strict mode needs every property listed as required, which
``wire_schema`` arranges: a field that has a default is then always produced,
which the model validates the same way. Depth is tuned with ``reasoning.effort``
(sampling parameters are not sent: the GPT-6 models are reasoning models), and
``store`` is off, so prompts and replies are not kept for later retrieval.

As with Anthropic, the SDK's retries are off and the client depends only on its
arguments: an explicit base URL and key, no proxy or certificate settings from
the environment, no redirects followed, and a refusal to start while any other
``OPENAI_*`` variable is set (the SDK reads those to change the endpoint, add
organization, project or custom headers, or log requests).
"""

from __future__ import annotations

import copy
import logging
from dataclasses import dataclass
from http import HTTPStatus
from typing import Any, cast

import openai
from openai.types.responses import (
    Response,
    ResponseOutputMessage,
    ResponseOutputRefusal,
    ResponseOutputText,
    ResponseTextConfigParam,
)
from openai.types.shared_params import Reasoning

from freelancer_agent.config import ModelConfig
from freelancer_agent.llm.transport import (
    checked_key,
    code_part,
    isolated_transport,
    refuse_environment,
    status_failure,
    transport_failure,
)
from freelancer_agent.llm.types import (
    MAX_TOKEN_COUNT,
    Completion,
    LLMError,
    PermanentLLMError,
    RefusalError,
    TruncatedError,
    Usage,
)

API_BASE_URL = "https://api.openai.com/v1"
ALLOWED_ENV = frozenset({"OPENAI_API_KEY"})
# The name the format is sent under: letters, digits, underscores and dashes.
SCHEMA_NAME = "reply"
# Codes of a rejected request that blame the text of the prompt, as listed in
# ``openai.types.responses.ResponseError``. Any other 400 is about us: a wrong
# parameter, for example.
_FLAGGED = frozenset({"invalid_prompt", "bio_policy"})
# JSON nesting levels walked when making a schema strict (strict mode itself
# allows 10 levels of objects, each a few JSON levels deep).
MAX_SCHEMA_DEPTH = 64
_QUIET_LOGGERS = ("openai", "httpx2", "httpcore2")


def refuse_openai_environment(environ: dict[str, str] | None = None) -> None:
    """Fail fast if the SDK would pick up endpoint, header or logging settings."""
    refuse_environment("OPENAI_", ALLOWED_ENV, environ)


def strict_schema(json_schema: dict[str, Any]) -> dict[str, Any]:
    """A copy of ``json_schema`` in the form strict structured outputs accept.

    Every object lists all its properties as required, a ``None`` default is
    dropped (a nullable field stays nullable), and a ``$ref`` with sibling keys
    is replaced by its definition merged with those keys, which strict mode
    cannot combine. Objects are already closed by ``json_schema_for``.
    """
    root = copy.deepcopy(json_schema)
    return _strict_node(root, root, 0)


# Keywords whose value is one subschema, a list of them, or a map of them. Only
# these are walked, so a property that happens to be named like a keyword (say
# "properties") is never taken for one.
_ONE_SCHEMA = ("items", "additionalProperties", "not")
_SCHEMA_LISTS = ("anyOf", "oneOf", "allOf", "prefixItems")
_SCHEMA_MAPS = ("properties", "$defs", "definitions")


def _strict_node(node: object, root: dict[str, Any], depth: int) -> dict[str, Any]:
    if depth > MAX_SCHEMA_DEPTH:
        # Inlining a reference to a model that contains itself would never end.
        raise ValueError("the output schema is nested too deeply for strict mode")
    if not isinstance(node, dict):
        raise TypeError("a subschema must be a JSON object")
    schema = dict(cast(dict[str, Any], node))
    ref = schema.get("$ref")
    if isinstance(ref, str) and len(schema) > 1:
        siblings = {key: value for key, value in schema.items() if key != "$ref"}
        schema = {**copy.deepcopy(_resolve(ref, root)), **siblings}
    if "default" in schema and schema["default"] is None:
        del schema["default"]
    for key in _ONE_SCHEMA:
        if isinstance(schema.get(key), dict):
            schema[key] = _strict_node(schema[key], root, depth + 1)
    for key in _SCHEMA_LISTS:
        if isinstance(schema.get(key), list):
            schema[key] = [_strict_node(item, root, depth + 1) for item in schema[key]]
    for key in _SCHEMA_MAPS:
        if isinstance(schema.get(key), dict):
            schema[key] = {
                name: _strict_node(item, root, depth + 1) for name, item in schema[key].items()
            }
    if isinstance(schema.get("properties"), dict):
        schema["required"] = list(schema["properties"])
    return schema


def _resolve(ref: str, root: dict[str, Any]) -> dict[str, Any]:
    if not ref.startswith("#/"):
        raise ValueError("only local schema references are supported")
    target: object = root
    for part in ref[2:].split("/"):
        if not isinstance(target, dict) or part not in target:
            raise ValueError("a schema reference points nowhere")
        target = cast(object, target[part])
    if not isinstance(target, dict):
        raise TypeError("a schema reference must point to an object")
    return cast(dict[str, Any], target)


class OpenAIAdapter:
    def __init__(self, config: ModelConfig, *, api_key: str, base_url: str = API_BASE_URL) -> None:
        if config.provider != "openai":
            raise ValueError("OpenAIAdapter needs an openai model config")
        refuse_openai_environment()
        for name in _QUIET_LOGGERS:
            # Debug logs of the SDK include full request options (prompts).
            logging.getLogger(name).setLevel(logging.WARNING)
        self._config = config
        self._client = openai.OpenAI(
            api_key=checked_key("openai_api_key", api_key),
            base_url=base_url,
            timeout=config.timeout_s,
            max_retries=0,
            # Redirects are never followed (the SDK default follows them): the
            # prompt would go to the other host and its reply pass as the model's.
            http_client=openai.DefaultHttpx2Client(
                transport=isolated_transport(), trust_env=False, follow_redirects=False
            ),
        )

    @property
    def provider(self) -> str:
        return "openai"

    @property
    def model(self) -> str:
        return self._config.model

    @property
    def max_tokens(self) -> int:
        return self._config.max_tokens

    def wire_schema(self, json_schema: dict[str, Any]) -> dict[str, Any]:
        return strict_schema(json_schema)

    def complete(self, *, system: str, user: str, json_schema: dict[str, Any]) -> Completion:
        text: ResponseTextConfigParam = {
            "format": {
                "type": "json_schema",
                "name": SCHEMA_NAME,
                "schema": json_schema,
                "strict": True,
            }
        }
        response = self._send(system, user, text)
        if isinstance(response, LLMError):
            # Raised here, outside any except clause, so no provider error is chained.
            raise response
        outcome = _read(response)
        if isinstance(outcome, LLMError):
            raise outcome
        return outcome

    def _send(self, system: str, user: str, text: ResponseTextConfigParam) -> Response | LLMError:
        """The response, or the classified failure (returned, not raised).

        As in the Anthropic adapter, sending and decoding are separate steps so
        each catch covers one side only.
        """
        reasoning: Reasoning | openai.Omit = openai.omit
        if self._config.effort is not None:
            reasoning = {"effort": self._config.effort}
        try:
            raw = self._client.responses.with_raw_response.create(
                model=self._config.model,
                instructions=system,
                input=user,
                max_output_tokens=self._config.max_tokens,
                text=text,
                reasoning=reasoning,
                store=False,
            )
        except openai.APIConnectionError as exc:
            # Includes timeouts (APITimeoutError is a subclass).
            return transport_failure(
                exc.__cause__, timed_out=isinstance(exc, openai.APITimeoutError)
            )
        except openai.APIStatusError as exc:
            code: object = exc.code  # As sent, so not always the text it should be.
            if exc.status_code == HTTPStatus.BAD_REQUEST and str(code) in _FLAGGED:
                return RefusalError(f"refusal:{code}")
            return status_failure(exc.status_code, exc.response.headers)
        try:
            return raw.parse()
        except (openai.APIError, ValueError, RecursionError):
            # A 200 whose body is not a valid response (see the Anthropic adapter).
            return PermanentLLMError("bad_response", maybe_billed=True)


@dataclass(frozen=True, slots=True)
class _Reply:
    usage: Usage
    status: object
    incomplete: object
    output: list[object]


def _unpack(response: object) -> _Reply | None:
    """The fields of a well formed response, or None for anything malformed."""
    if not isinstance(response, Response):
        return None
    try:
        # The SDK builds responses without validating them: any field may be
        # missing or hold any JSON type.
        reported: Any = response.usage
        usage = Usage(reported.input_tokens, reported.output_tokens)
        reply = _Reply(usage, response.status, response.incomplete_details, list(response.output))
    except (AttributeError, TypeError):
        return None
    counts = (usage.input_tokens, usage.output_tokens)
    if not all(type(count) is int and 0 <= count <= MAX_TOKEN_COUNT for count in counts):
        return None
    return reply


def _read(response: object) -> Completion | LLMError:
    """A completion from a well formed completed response, else the classified failure."""
    reply = _unpack(response)
    if reply is None:
        # Possibly billed: the request reached the provider but nothing is readable.
        return PermanentLLMError("bad_response", maybe_billed=True)
    usage = reply.usage
    if reply.status == "incomplete":
        return _incomplete_failure(getattr(reply.incomplete, "reason", None), usage)
    if reply.status != "completed":
        return PermanentLLMError(f"status:{code_part(reply.status) or 'other'}", usage)
    parts = [
        part
        for item in reply.output
        if isinstance(item, ResponseOutputMessage)
        for part in _content(item)
    ]
    if any(isinstance(part, ResponseOutputRefusal) for part in parts):
        return RefusalError("refusal", usage)
    text = next(
        (getattr(part, "text", None) for part in parts if isinstance(part, ResponseOutputText)),
        None,
    )
    if not isinstance(text, str):
        return PermanentLLMError("no_text", usage)
    return Completion(text=text, usage=usage)


def _content(message: ResponseOutputMessage) -> list[object]:
    content: object = getattr(message, "content", None)
    return list(cast(list[object], content)) if isinstance(content, list) else []


def _incomplete_failure(reason: object, usage: Usage) -> LLMError:
    if reason == "max_output_tokens":
        return TruncatedError("max_output_tokens", usage)
    if reason == "content_filter":
        return RefusalError("refusal:content_filter", usage)
    return PermanentLLMError(f"stop:{code_part(reason) or 'other'}", usage)
