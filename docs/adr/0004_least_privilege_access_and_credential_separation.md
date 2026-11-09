# 0004: Least privilege Freelancer access and credential separation

Date: 2026-11-09
Status: Accepted (revised after review of PR 1: the laptop is not a trust boundary)

## Context

The system holds a token for the owner's Freelancer account and feeds untrusted text to LLMs. The token must not be able to move money, and the component that records approvals must not be reachable by components that read untrusted content or run LLM driven code. Freelancer scope granularity is unverified, so scopes alone cannot be trusted as the control.

The first version of this ADR claimed that stolen laptop credentials, and Claude Code running there, "cannot approve or send". That held only for the MCP tool surface. Claude Code has a shell, and any process running as the owner can read Windows Credential Manager (one `keyring.get_password` call) and call Freelancer directly, bypassing the approval gate, the endpoint allowlist, and the price floor. Prompt injection arriving through `read_thread` or `get_project` output is exactly the attacker ADR 0005 names. So the laptop must be treated as fully readable by the attacker, and the design must not depend on anything stored there being secret from Claude Code.

## Decision

1. **The laptop holds no bid capable or message capable Freelancer credential.** Nothing on it can place a bid or send a message to Freelancer, with or without the MCP server. The only code that calls a write endpoint of Freelancer runs in the GitHub Actions `submit` job (and the reconcile step), under the `runner` environment.
2. **Laptop read access, decided by what Freelancer scopes allow** (setting `mcp.freelancer_read_credential`, default `none`):
   * `scoped`: a token limited to read scopes (search, project read, bids read, messages read, profile read). Allowed only if verification in the official docs (spec section 12, item 1) shows a read only scope that cannot bid or message. It is a separate token from the runner's, so the laptop can be revoked independently and does not consume the runner's rate limit.
   * `accepted_risk`: if scopes are coarse (a token that can read can also bid), the laptop must not hold it. The owner may still choose this mode, in writing in the ADR follow up, accepting that anything running as the owner can then bid directly. This is not recommended, and the default does not allow it.
   * `none` (default until verification is done): the MCP read tools serve data from Postgres only (projects and analyses stored by the runner, drafts, approvals status). Live search, live thread reading, and live bid reading are unavailable on the laptop.
3. **Writes go through Actions.** `submit_approved_draft` and reply submission never call Freelancer from the laptop. They call `workflow_dispatch` on `mcp-dispatch.yml` with `task=submit` and a `draft_id`. The `submit` job enforces approval (status `approved`, an `approvals` row for the same revision and hash, floor, kill switch, preflight, fenced POST). A dispatch can therefore only cause the submission of something the owner already approved in Telegram. MCP drafted cards are likewise sent by `task=send_cards`, so the laptop needs no Telegram bot token.
4. **Laptop credentials after this change:** `fa_mcp` database URL, LLM keys, a fine grained GitHub token (Actions write on the one repository, nothing else, with expiry), and optionally the scoped Freelancer read token. All of these are assumed readable by an attacker on the laptop. Impact if used by an attacker: create spurious drafts (the owner sees and rejects them in Telegram), spend LLM budget (capped by provider side limits), trigger runs (minutes), read Freelancer data the read token allows, and re dispatch the submission of drafts the owner already approved. None of these can create an approval or send content the owner did not see.
5. **GitHub environments restricted to `main`.** Both `approver` and `runner` (and `evals`) have deployment branch rules allowing only the protected `main` branch. Without this, a branch pushed with a workflow declaring `environment: runner` could read those secrets. Rules: no repository level secrets (only environment secrets); `main` requires pull request review so a pushed change cannot land unreviewed; the dispatch token cannot push (no contents permission); `workflow_dispatch` on a non main ref gets no environment secrets.
6. **Claude Code deny rules as defence in depth, not relied on.** Recommended in the runbook for the project's `.claude/settings.json` or the owner's user settings: deny `Bash`, `PowerShell` and file reads touching the Credential Manager and keyring (for example `keyring`, `cmdkey`, `vaultcmd` invocations) and `.env` files; deny `WebFetch`, `curl`, `Invoke-WebRequest`, and similar to `freelancer.com` while the MCP server is configured; deny reading the MCP server config file. These reduce accidents and some injected behavior. They are checks inside the product that the attacker is steering, so they are never listed as a control in the threat model.
7. **Client allowlist.** `freelancer/client.py` contains a hard coded allowlist of `(method, path pattern)` pairs. Anything else raises before a request is built. Milestones, payments, withdrawals, contests, project creation, and profile or skill writes are absent by design and covered by tests. The MCP composition root builds the client with a GET only profile, so no POST code path is reachable from the laptop package even by accident. (Skills were set once manually with `PUT users/0.1/self/jobs/`; that call is not in the allowlist.)
8. **Scopes:** request the narrowest scopes that cover each credential's job: the runner token covers search, project read, bids read and place, messages read and reply, profile read; the optional laptop token only the read subset. Never request a financial scope. Exact names are verified in the official docs before PR 4.
9. **Credential separation by environment:**
   * `runner` environment (main only): Freelancer token, LLM keys, Telegram bot token, database role `fa_drafter`.
   * `approver` environment (main only): Telegram bot token, database role `fa_approver`. Used only by the `decide` job.
   * Laptop: as in item 4. Never `fa_approver`, never `fa_drafter`, never the Telegram bot token, never a bid capable Freelancer credential.
   * Cloudflare Worker: webhook secret, owner id, a fine grained GitHub token (Actions write, one repository).
10. **Database enforcement:** only `fa_approver` can INSERT into `approvals`; a trigger allows `drafts.status = 'approved'` only when a matching `(draft_id, rev, content_hash)` approval exists; revisions are immutable and frozen once a draft leaves `awaiting_approval`; `audit_log` has no UPDATE or DELETE grants. Roles are created by a migration role; application roles are not owners and are not superusers.
11. **Approval tokens** are opaque random 128 bit values stored hashed, single use, expiring, bound to draft, revision, content hash, and action.

## Residual risks (stated honestly)

* Anything running as the owner on the laptop can use everything stored there (item 4). The design makes that harmless for sending, but not for confidentiality of data the read token or `fa_mcp` role can reach.
* The owner's own logged in browser sessions, saved passwords, or other Freelancer credentials on the laptop are outside this system. A shell can use them to act as the owner on freelancer.com directly. This cannot be prevented by software here; it is why the laptop must not be treated as a boundary, and why criteria are phrased as "through this system's credentials".
* If the owner chooses `accepted_risk`, injection through Claude Code can lead to direct bids. The approval gate then protects only the runner path.
* A stolen `approver` environment secret, or a merge to `main` of a malicious workflow, can still forge approvals. Mitigated by main only environments, PR review, rotation, and the daily check that every approval's `github_run_id` maps to a real `telegram-event.yml` run on `main` (spec section 8.4).

## Alternatives considered

* **Rely on token scopes only.** Rejected: unverified granularity.
* **Keep the Freelancer token on the laptop and trust the MCP tool surface.** Rejected: the shell bypasses the tool surface (the review finding that motivated this revision).
* **Self hosted Actions runner on the laptop.** Rejected: puts the runner environment secrets on the same untrusted machine.
* **A signed submit request from the laptop to a relay.** Needs a key on the laptop, which is readable; dispatching an id that the server side verifies against stored approvals is equivalent and simpler.
* **One shared database role.** Simpler, but then a compromised laptop or runner path could forge approvals. Rejected; the cost of extra roles is a migration and a secret each.
* **HMAC signed callback data instead of stored tokens.** Needs a signing key shared with the Worker or runner and cannot enforce single use without storage anyway. Rejected.
* **A separate approver service.** Over engineered for one user; the `decide` job in a separate GitHub environment gives the separation.

## Consequences

* Adding any Freelancer endpoint requires a code change to the allowlist, visible in a PR diff and reviewed by the security agent.
* Two GitHub environments to maintain plus the `evals` one; each needs a branch rule and rotation notes in the runbook. Verifying the branch rule is a runbook checklist item and a PR 13 acceptance step.
* Reads on the laptop are degraded (Postgres only) until a read only scope is confirmed or the owner accepts the risk.
* MCP submission is asynchronous (a workflow run, 30 to 90 seconds) instead of a direct call.
* Stolen laptop credentials cannot approve, bid, or message. A stolen `approver` environment secret can still forge approvals, which is an accepted, monitored residual risk.
