# 0002: Durable state in managed Postgres

Date: 2026-11-09
Status: Proposed

## Context

Runners are ephemeral and run from three places: Actions cron, Actions event runs, and the owner's laptop (MCP). State to keep: drafts and immutable revisions, single use approval tokens, approvals, dedupe, caps, runs, an append only audit log. Correctness matters most: no double submit, no approval of changed content. Freelancer remains the source of truth for whether the owner already bid.

## Decision

Use a managed PostgreSQL database (default proposal: Neon free tier; Supabase is equivalent) accessed with psycopg 3 and Alembic migrations. Constraints, triggers, and roles enforce the invariants: partial unique index for one live bid per project, status transition trigger, immutable revisions, approval rows insertable only by a dedicated role, audit table without UPDATE or DELETE grants. The connection URL is a secret in GitHub environments and Windows Credential Manager.

## Alternatives considered

* **Git committed state file.** Races between overlapping jobs, no transactions, permanent history of client data and proposals. Rejected.
* **Cloudflare D1 or KV.** Reachable from Python only through a REST API, weaker constraints, KV is eventually consistent so unsafe for single use tokens. Rejected.
* **SQLite in Actions cache or artifacts.** Not durable, not shared with the laptop. Rejected.
* **Freelancer API as the only state.** Cannot store drafts, approvals, or audit. Used only for the "already bid" check.

## Consequences

* One external dependency with free tier limits (inactivity pause, storage, connection counts) to confirm; hourly use should keep it active.
* Short lived connections from Actions: use the vendor's pooled endpoint and keep transactions short; never call external APIs inside a transaction.
* Tests run against real Postgres in containers, no mocks.
* Backups and a restore test are part of the runbook; the audit log is the long term record.
