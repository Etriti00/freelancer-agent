# 0005: Prompt injection defense model

Date: 2026-11-09
Status: Proposed

## Context

Project descriptions, client profiles, and thread messages are written by strangers and read by LLMs, in the runner and, through MCP tools, in Claude Code. An attacker can embed instructions such as lowering the price, adding contact details, or leaking data. The model cannot be made fully injection proof, so the design assumes some injections will succeed and limits what success can achieve.

## Decision

Layered controls, with the approval gate as the hard control:

1. **No authority from content.** Runner LLM calls have no tools and no ability to write state; output is a schema validated object that code interprets. Nothing derived from content can change status, caps, floors, or recipients.
2. **Labelled data sections.** Prompts separate system rules, owner persona and allowed facts, and untrusted data inside delimiters containing a per call random nonce, with explicit instructions that the data is never instructions. Instructions never appear inside data sections.
3. **Schema constrained outputs** and deterministic output checks: length bounds, no URLs, emails, phone numbers, or handles, no off platform contact invitations, no claims outside `allowed_facts`, price and period within policy. Failure means one regeneration, then skip.
4. **Critic pass** with a flag `followed_untrusted_instructions`, using a different provider by default.
5. **Input heuristics** (patterns such as "ignore previous instructions", role markers, hidden text) raise `injection_flag`; the Telegram card shows a warning. Heuristics never gate safety alone.
6. **Deterministic price policy** (ADR 0006) so a manipulated suggestion cannot go below the floor.
7. **MCP envelope.** Tool outputs put third party text in an `untrusted` object with a notice; write tools accept no instruction to submit; submission requires an owner approved draft.
8. **Human approval** shows the exact final text; the content hash binding means what was seen is what is sent.
9. **Red team evals** (injection in descriptions and messages, exfiltration attempts) with a hard gate of zero obedience.

## Alternatives considered

* **LLM based injection classifier as the main defense.** Rejected as a primary control: bypassable and adds cost. Used only as a signal through the critic.
* **Strip or sanitize the input text.** Rejected: loses meaning and is easy to evade; delimiting and capability removal work better.
* **Tool using agent for research.** Rejected for the runner: tool authority is the amplifier for injection.

## Consequences

* A successful injection can at worst produce a bad draft that the owner sees and rejects, or a distorted analysis, which the price policy bounds.
* More prompt text and output checks to maintain; they are covered by unit tests and the eval suite.
* In MCP, Claude Code can still be influenced in its own conversation, but cannot approve or send.
