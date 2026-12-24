# 0002: Durable state in managed Postgres

Date: 2026-11-09
Status: Accepted (grants clarified after review round 2)

## Context

Runners are ephemeral and run from three places: Actions cron, Actions event runs, and the owner's laptop (MCP). State to keep: drafts and immutable revisions, single use approval tokens, approvals, dedupe, caps, runs, an append only audit log. Correctness matters most: no double submit, no approval of changed content. Freelancer remains the source of truth for whether the owner already bid.

## Decision

Use a managed PostgreSQL database (default proposal: Neon free tier; Supabase is equivalent) accessed with psycopg 3 and Alembic migrations. Constraints, triggers, and roles enforce the invariants: partial unique index for one live bid per project, status transition trigger, immutable revisions, approval rows insertable only by a dedicated role, audit table without UPDATE or DELETE grants.

Four application roles with separate grants:

* `fa_drafter`: runner jobs (discover, draft, mint tokens and send cards, reconcile, submit). May INSERT into `approval_tokens`.
* `fa_approver`: the `decide` job only; the only role that can INSERT into `approvals`. May also INSERT into `approval_tokens` (edit cards and `/pause` and `/resume` confirmation cards).
* `fa_mcp`: the owner's laptop. Narrowest role: reads, and inserts drafts, revisions, and analyses. It has no UPDATE on `drafts`, so it can neither change nor lock a committed draft, its own included: any way to cancel one would be a way to hold its row lock. The owner rejects a laptop draft on its card. It cannot claim or submit. It may read `llm_calls` and add rows, without setting their time (it is when the transaction began), so that its model calls count in the daily budget (migration 0005). Its drafts last at least 2 hours, at most 5 of its drafts may wait and at most 20 may be created in 24 hours (migration 0004). It has **no privileges at all on `approval_tokens`** (no INSERT, no SELECT), so an MCP created draft has no tokens until Actions mints them when the card is sent.
* `fa_maintenance`: the retention and deletion CLI, the only role allowed to DELETE `draft_revisions` and the rows that depend on them.

Further guards: once a draft has left `awaiting_approval`, triggers forbid inserting revisions and changing `current_rev`. Revisions carry the price policy snapshot (floor, ceiling, exchange rate, clamped hours, ADR 0006) as typed columns and are immutable.

The connection URLs are secrets in GitHub environments and, for `fa_mcp` only, Windows Credential Manager. ADR 0004 explains why even that is treated as readable by anything running as the owner. The runner and `decide` will connect through `store/connection.py`, which takes only the direct (not pooled) host over TLS with channel binding, and bounds every lock wait (5 seconds), statement (30 seconds) and idle transaction (60 seconds). It gives up on a server that went silent after about a minute, and refuses URL keys or environment variables that could redirect it.

**Deployment (2026-11-09).** Neon project in AWS us-east-1 on PostgreSQL 18 (owner decision: kept over Frankfurt; Neon offers a data processing agreement). Migrations run as the database owner, a non superuser with CREATEROLE, from the `database_owner_url` secret; the four roles are NOLOGIN groups with column level grants, and login users are created in SQL as the owner (`CREATE ROLE x LOGIN IN ROLE fa_y`), each in exactly one fa_ group (the audit trigger refuses an ambiguous writer), never through the Neon console or API, whose roles join `neon_superuser`.

## Alternatives considered

* **Git committed state file.** Races between overlapping jobs, no transactions, permanent history of client data and proposals. Rejected.
* **Cloudflare D1 or KV.** Reachable from Python only through a REST API, weaker constraints, KV is eventually consistent so unsafe for single use tokens. Rejected.
* **SQLite in Actions cache or artifacts.** Not durable, not shared with the laptop. Rejected.
* **Freelancer API as the only state.** Cannot store drafts, approvals, or audit. Used only for the "already bid" check and the live bid allowance.

## Consequences

* One external dependency with free tier limits (inactivity pause, storage, connection counts) to confirm; hourly use should keep it active.
* Short lived connections from Actions: one per job over the direct endpoint, since a transaction pooler would lose the session's time limits; keep transactions short; never call external APIs inside a transaction.
* Tests run against real Postgres in containers, no mocks, including a test that `fa_mcp` cannot touch `approval_tokens`.
* Backups and a restore test are part of the runbook; the audit log is the long term record.
* GDPR deletion and retention are possible despite immutable revisions because only `fa_maintenance` may delete them, and `audit_log` holds no foreign keys to purged rows. The retention job nulls `projects.client_id` on purge and deletes a `clients` row only when no unpurged project references it.
