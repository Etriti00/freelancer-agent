# 0004: Least privilege Freelancer access and credential separation

Date: 2026-11-09
Status: Proposed

## Context

The system holds a token for the owner's Freelancer account and feeds untrusted text to LLMs. The token must not be able to move money, and the component that records approvals must not be reachable by components that read untrusted content or run LLM driven code. Freelancer scope granularity is unverified, so scopes alone cannot be trusted as the control.

## Decision

1. **Scopes:** request the narrowest scopes that cover search, project read, bids read and place, messages read and reply, and profile read. Never request a financial scope. Exact names are verified in the official docs before PR 4.
2. **Client allowlist:** `freelancer/client.py` contains a hard coded allowlist of `(method, path pattern)` pairs. Anything else raises before a request is built. Milestones, payments, withdrawals, contests, and project creation are absent by design and covered by tests.
3. **Credential separation by environment:**
   * `runner` environment: Freelancer token, LLM keys, Telegram bot token, database role `fa_drafter`.
   * `approver` environment: Telegram bot token, database role `fa_approver`. Used only by the `decide` job.
   * Laptop (Windows Credential Manager through `keyring`): Freelancer token, LLM keys, `fa_drafter` URL. Never `fa_approver`.
   * Cloudflare Worker: webhook secret, owner id, a fine grained GitHub token (Actions write, one repository).
4. **Database enforcement:** only `fa_approver` can INSERT into `approvals`; a trigger allows `drafts.status = 'approved'` only when a matching `(draft_id, rev, content_hash)` approval exists; revisions are immutable; `audit_log` has no UPDATE or DELETE grants. Roles are created by a migration role; application roles are not owners and are not superusers.
5. **Approval tokens** are opaque random 128 bit values stored hashed, single use, expiring, bound to draft, revision, content hash, and action.

## Alternatives considered

* **Rely on token scopes only.** Rejected: unverified granularity.
* **One shared database role.** Simpler, but then a compromised laptop or runner path could forge approvals. Rejected; the cost of a second role is one migration and one secret.
* **HMAC signed callback data instead of stored tokens.** Needs a signing key shared with the Worker or runner and cannot enforce single use without storage anyway. Rejected.
* **A separate approver service.** Over engineered for one user; the `decide` job in a separate GitHub environment gives the separation.

## Consequences

* Adding any Freelancer endpoint requires a code change to the allowlist, visible in a PR diff and reviewed by the security agent.
* Two GitHub environments to maintain; both need rotation notes in the runbook.
* Stolen laptop credentials cannot approve or move money; a stolen `approver` environment secret can still forge approvals, which is an accepted, monitored residual risk.
