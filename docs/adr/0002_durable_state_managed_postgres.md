# 0002: Durable state in managed Postgres

Date: 2026-11-09
Status: Accepted

## Context

Runners are ephemeral and run from three places: Actions cron, Actions event runs, and the owner's laptop (MCP). State to keep: drafts and immutable revisions, single use approval tokens, approvals, dedupe, caps, runs, an append only audit log. Correctness matters most: no double submit, no approval of changed content. Freelancer remains the source of truth for whether the owner already bid.

## Decision

Use a managed PostgreSQL database (default proposal: Neon free tier; Supabase is equivalent) accessed with psycopg 3 and Alembic migrations. Constraints, triggers, and roles enforce the invariants: partial unique index for one live bid per project, status transition trigger, immutable revisions, approval rows insertable only by a dedicated role, audit table without UPDATE or DELETE grants.

Four application roles with separate grants:

* `fa_drafter`: runner jobs (discover, draft, reconcile, submit).
* `fa_approver`: the `decide` job only; the only role that can INSERT into `approvals`.
* `fa_mcp`: the owner's laptop. Narrowest role: reads, and inserts drafts, revisions, and analyses. It cannot change a status except cancelling its own `awaiting_approval` drafts, and cannot claim or submit.
* `fa_maintenance`: the retention and deletion CLI, the only role allowed to DELETE `draft_revisions` and the rows that depend on them.

Further guards: once a draft has left `awaiting_approval`, triggers forbid inserting revisions and changing `current_rev`.

The connection URLs are secrets in GitHub environments and, for `fa_mcp` only, Windows Credential Manager. ADR 0004 explains why even that is treated as readable by anything running as the owner.

## Alternatives considered

* **Git committed state file.** Races between overlapping jobs, no transactions, permanent history of client data and proposals. Rejected.
* **Cloudflare D1 or KV.** Reachable from Python only through a REST API, weaker constraints, KV is eventually consistent so unsafe for single use tokens. Rejected.
* **SQLite in Actions cache or artifacts.** Not durable, not shared with the laptop. Rejected.
* **Freelancer API as the only state.** Cannot store drafts, approvals, or audit. Used only for the "already bid" check and the live bid allowance.

## Consequences

* One external dependency with free tier limits (inactivity pause, storage, connection counts) to confirm; hourly use should keep it active.
* Short lived connections from Actions: use the vendor's pooled endpoint and keep transactions short; never call external APIs inside a transaction.
* Tests run against real Postgres in containers, no mocks.
* Backups and a restore test are part of the runbook; the audit log is the long term record.
* GDPR deletion and retention are possible despite immutable revisions because only `fa_maintenance` may delete them, and `audit_log` holds no foreign keys to purged rows.
