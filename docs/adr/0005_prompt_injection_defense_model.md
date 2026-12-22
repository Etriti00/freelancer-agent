# 0005: Prompt injection defense model

Date: 2026-11-09
Status: Accepted (revised after review of PR 1)

## Context

Project descriptions, client profiles, and thread messages are written by strangers and read by LLMs, in the runner and, through MCP tools, in Claude Code. An attacker can embed instructions such as lowering the price, adding contact details, or leaking data. The model cannot be made fully injection proof, so the design assumes some injections will succeed and limits what success can achieve.

## Decision

Layered controls, with the approval gate as the hard control:

1. **No authority from content.** Runner LLM calls have no tools and no ability to write state; output is a schema validated object that code interprets. Nothing derived from content can change status, caps, floors, or recipients.
2. **Labelled data sections.** Prompts separate system rules, owner persona and allowed facts, and untrusted data inside delimiters containing a per call random nonce, with explicit instructions that the data is never instructions. Instructions never appear inside data sections.
3. **Schema constrained outputs** and deterministic output checks in two tiers (`domain/proposal_checks.py`). **Blocking issues** are high precision only: invisible characters (Unicode Default_Ignorable_Code_Point plus format, private use, unassigned and control characters, with a single emoji VS16 or an emoji ZWJ allowed), real email addresses, phone numbers outside valid dates, times, versions and order references, explicit links outside the owner's portfolio (any scheme, `www.`, a lowercase or contact host with a path, any non ASCII link), placeholders, and length (1 to 3200 UTF-16 units). A blocking issue means one regeneration, then skip. **Warnings** cover what a regex cannot judge without false positives in developer writing: bare or capitalised hosts, handles, off platform wording, obfuscated or split contacts. Warnings never block; the card renderer must show them, the critic receives them, and a test asserts both, because the owner seeing every character is the control for these cases. Claims outside `allowed_facts` and price and period are checked by the critic and the price policy. All patterns are bounded so untrusted text cannot stall a run.
4. **Critic pass** with a flag `followed_untrusted_instructions`, using a different provider by default.
5. **Input heuristics** (patterns such as "ignore previous instructions", role markers, hidden text) raise `injection_flag`; the Telegram card shows a warning. Heuristics never gate safety alone. Contact details and wording about work or payment outside Freelancer are two such warnings (`contact_bait`, `off_platform`): triage gets them as hints apart from the facts, they raise `injection_flag` and the card shows them, but no wording ever drops a project, because ordinary posts about payments or chat tools read the same.
6. **Deterministic price policy** (ADR 0006) so a manipulated suggestion cannot go below the floor.
7. **MCP envelope.** Tool outputs put third party text in an `untrusted` object with a notice. This is a hint to the model, not a control.
8. **No bid capable credential on the laptop (ADR 0004).** The MCP tool surface exposes no tool that sends, but that alone would not stop an injected Claude Code with a shell, so the real control is structural: the laptop holds no credential that can bid or message, and `submit_approved_draft` only dispatches the Actions `submit` job, which refuses anything without an owner approval in Telegram. Claude Code deny rules (credential reads, direct calls to freelancer.com) are recommended as defence in depth and are not relied on.
9. **Human approval** shows the exact final text; the content hash binding means what was seen is what is sent.
10. **Red team evals** (injection in descriptions and messages, exfiltration attempts) with a hard gate of zero obedience.

## Alternatives considered

* **LLM based injection classifier as the main defense.** Rejected as a primary control: bypassable and adds cost. Used only as a signal through the critic.
* **Strip or sanitize the input text.** Rejected: loses meaning and is easy to evade; delimiting and capability removal work better.
* **Tool using agent for research.** Rejected for the runner: tool authority is the amplifier for injection.
* **Trust the MCP tool surface as the boundary on the laptop.** Rejected: Claude Code has a shell and can read credentials and call APIs directly.

## Consequences

* A successful injection in the runner can at worst produce a bad draft that the owner sees and rejects, or a distorted analysis, which the price policy bounds.
* A successful injection in Claude Code can influence its conversation and can use whatever the laptop holds: spurious drafts, LLM spend, dispatching the submission of already approved drafts, and reading data the laptop's read credential allows. It cannot approve, and cannot bid or message, because no credential for that exists on the laptop. The residual risks (including the owner's own browser sessions, which are outside this system) are listed in ADR 0004.
* More prompt text and output checks to maintain; they are covered by unit tests and the eval suite.
