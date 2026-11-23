# 0003: One LLM interface over Anthropic, OpenAI, and Gemini

Date: 2026-11-09
Status: Accepted
Ported from: social-engagement-tool ADR 0002 (Proposed there; its adapters were never implemented, so this is the first implementation of the design).

## Context

The pipeline needs structured, validated output from several roles: triage, value analysis with price suggestion, proposal generator, and critic. The owner wants Anthropic, OpenAI, and Gemini to be interchangeable, with versioned configuration and prompts. The AI rules require timeouts, retries, fallback, versioned prompts, per call logging, and an eval suite.

## Decision

Define a `ProviderAdapter` protocol (one configured model; `wire_schema(json_schema)` returns the schema in the form the provider accepts, which the service calls once per role per call, and `complete(system, user, json_schema)` takes that prepared schema and returns text and usage, never retrying) and one `LLMService.complete(role, system, user, schema, context)` that callers use, returning a Pydantic validated object plus cost metadata (spec 6.3). One adapter per provider using the official SDK (`anthropic`, `openai`, `google-genai`), each translating the Pydantic schema to the provider's structured output mechanism in `wire_schema` (for Anthropic, the SDK's `transform_schema`). `build_role_models` builds a model per requested role (`triage`, `analyst`, `generator`, `critic`, `fallback`) from `config.yaml`, so provider, model, tuning (effort for Anthropic, whose current API version rejects sampling parameters; temperature for the other providers), prices, and timeout are versioned configuration. A shared wrapper owns timeout, up to 3 attempts with exponential backoff and jitter for transient errors, one retry with the validation error on schema failure, fallback to the `fallback` role, and an `llm_calls` row (no prompt or response bodies) per attempt. The default generator is `claude-sonnet-5-5`; the critic defaults to a different provider to reduce correlated blind spots. Model ids must be confirmed against each provider's model list during implementation.

No role is given tools. Differences from the social engagement design: sync API (workload is sequential), roles for triage and analyst, and cost caps enforced before each call.

## Alternatives considered

* **A multi provider library (for example LiteLLM).** Rejected: extra dependency layer over three official SDKs and a past yanked release incident on another project.
* **A single provider.** Rejected by requirement; a separate critic provider is valuable.
* **Agent frameworks with tool use.** Rejected: nothing in the runner needs tool authority, and removing it removes an injection path (ADR 0005).

## Consequences

* Swapping models per role is a config change, measured by the eval suite.
* Three SDKs to maintain; adapter E2E tests with stub servers catch format drift.
* Provider structured output guarantees differ, so every response is validated by the same Pydantic model.
* Prices per model live in config and drive the spend cap.
