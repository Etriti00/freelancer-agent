# 0007: One core library, two thin entrypoints

Date: 2026-11-09
Status: Accepted (revised after review of PR 1; token minting rule added after review round 2)

## Context

The MCP server (interactive, on the owner's laptop) and the hourly runner (headless, on Actions) need the same Freelancer client, LLM layer, pricing policy, drafting pipeline, and store. Duplicated logic would diverge, and divergent approval or submit paths would be a security risk. Review of PR 1 also established that the laptop cannot be a trust boundary (ADR 0004), so the submit path must not run there at all, and review round 2 established that approval tokens must not be created there either.

## Decision

Build a modular monolith: one Python package `freelancer_agent` with modules `domain`, `freelancer`, `llm`, `pipeline`, `store`, `telegram`, and thin composition roots `runner` and `mcp_server`. Dependencies point inward to `domain`. Both entrypoints call the same pipeline services for analysis and draft persistence, with two deliberate exceptions that are wired only into the Actions `runner` composition root:

* The submit service is the only code path that can place a bid or send a reply, and it runs only in the GitHub Actions `submit` job. The MCP composition root does not import it or construct a write capable Freelancer client; `submit_approved_draft` and draft card sending dispatch `mcp-dispatch.yml`.
* Token minting (`telegram/tokens.py` mint and `pipeline/cards.py`) is a separate step from draft persistence. The draft persistence service (`pipeline/draft.py`) creates the draft and its revision and never tokens, so the MCP server can reuse it without ever creating a token. The cards service mints tokens at card send time, inside Actions.

The Cloudflare Worker is the only code outside the package. Python 3.12, uv with a committed lockfile, Pydantic v2, ruff, pyright strict, pytest, sync code with requests and psycopg 3. The MCP server uses the official MCP Python SDK over stdio; its license, maintenance, and API (including any elicitation support) are confirmed when PR 14 is opened.

## Alternatives considered

* **Two separate projects sharing a library package.** More release overhead for one owner.
* **MCP server calling the hourly runner through a local API.** An extra moving part and a new network surface.
* **MCP server calling the shared submit service directly on the laptop.** The original design. Rejected: needs a bid capable token on the laptop (ADR 0004).
* **Draft persistence that also mints tokens, shared by both entrypoints.** Rejected: raw tokens would be created on the laptop (ADR 0004, item 4).
* **Async everywhere, matching the social engagement tool.** The workload is sequential and rate limited; sync is simpler to test and reason about. The tool's naming, config validation style (pydantic-settings plus strict YAML), layering, and test layout are otherwise reused.

## Consequences

* One implementation of every safety rule (allowlist, price policy, hash check, idempotent submit), executed in one place.
* The package must not read untrusted input from the environment of either entrypoint without validation; config is validated at startup in both.
* Interactive drafting and headless paths cannot drift, and E2E tests for the shared services cover both. A test asserts that the `mcp_server` package has no import path to the submit service, `pipeline/cards.py`, `telegram/tokens.py`, or a POST capable client.
* MCP submission and MCP card sending have the latency of an Actions run.
