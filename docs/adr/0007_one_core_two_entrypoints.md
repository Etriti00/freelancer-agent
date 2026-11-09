# 0007: One core library, two thin entrypoints

Date: 2026-11-09
Status: Proposed

## Context

The MCP server (interactive, on the owner's laptop) and the hourly runner (headless, on Actions) need the same Freelancer client, LLM layer, pricing policy, drafting pipeline, store, and submit logic. Duplicated logic would diverge, and divergent approval or submit paths would be a security risk.

## Decision

Build a modular monolith: one Python package `freelancer_agent` with modules `domain`, `freelancer`, `llm`, `pipeline`, `store`, `telegram`, and thin composition roots `runner` and `mcp_server`. Dependencies point inward to `domain`. Both entrypoints call the same pipeline services and the same submit service, which is the only code path that can place a bid or send a reply. The Cloudflare Worker is the only code outside the package. Python 3.12, uv with a committed lockfile, Pydantic v2, ruff, pyright strict, pytest, sync code with httpx and psycopg 3. The MCP server uses the official MCP Python SDK over stdio; its license, maintenance, and API (including any elicitation support) are confirmed when PR 14 is opened.

## Alternatives considered

* **Two separate projects sharing a library package.** More release overhead for one owner.
* **MCP server calling the hourly runner through a local API.** An extra moving part and a new network surface.
* **Async everywhere, matching the social engagement tool.** The workload is sequential and rate limited; sync is simpler to test and reason about. The tool's naming, config validation style (pydantic-settings plus strict YAML), layering, and test layout are otherwise reused.

## Consequences

* One implementation of every safety rule (allowlist, price policy, hash check, idempotent submit).
* The package must not read untrusted input from the environment of either entrypoint without validation; config is validated at startup in both.
* Interactive and headless paths cannot drift, and E2E tests for the shared services cover both.
