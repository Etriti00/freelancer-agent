# 0001: Approval relay on a Cloudflare Worker, logic in GitHub Actions

Date: 2026-11-09
Status: Accepted

## Context

Every draft needs the owner's explicit approval in Telegram before anything is sent to Freelancer. The hourly runner lives in GitHub Actions, whose jobs are ephemeral. Telegram callbacks arrive at any time and need a receiver, and early bids win, so approve to bid latency matters. The owner locked GitHub Actions cron as the scheduler.

## Decision

Point the Telegram webhook (with `secret_token`) at a stateless Cloudflare Worker. The Worker checks the secret header, the owner's user id, and the chat type, dispatches `telegram-event.yml` through `workflow_dispatch` with only the minimal event fields, and only after the dispatch succeeds answers the webhook with an `answerCallbackQuery` reply. A webhook reply is the HTTP response, so the Worker returns either 200 with the ack, or 500 with no ack so that Telegram retries delivery. All decisions and the submission run in Python inside that workflow, in two jobs: `decide` (approver credentials) and `submit` (runner credentials). The hourly run also reconciles any approved but unsubmitted drafts as a fallback.

The Worker holds no Freelancer, LLM, Telegram bot, or database credentials. It holds a webhook secret, the owner id, and a fine grained GitHub token limited to Actions write on one repository.

## Alternatives considered

* **Worker submits directly to Freelancer.** Lowest latency, but places the Freelancer token and database access in a third runtime and duplicates submit logic in TypeScript. Rejected for exposure.
* **Poll `getUpdates` at the start of each hourly run.** Simplest, but up to 60 minutes between approval and bid. Rejected. Kept only as a reconcile style fallback for approved drafts.
* **Always on process (VPS, Fly.io, Raspberry Pi).** Best latency and one codebase, but contradicts the scheduler decision and adds a server to patch and monitor. Documented as the upgrade path.
* **Vercel function instead of a Worker.** Equivalent design; Cloudflare chosen for the free tier and simple deploy. Open question for the owner.

## Consequences

* Approve to bid latency is roughly 30 to 90 seconds, dominated by Actions startup. The callback spinner on the owner's phone lasts as long as the dispatch call (normally under a second).
* A second language (TypeScript) for about 80 lines, covered by its own tests.
* The Worker is a single point for approvals: if it is down, Telegram retries and the owner can retry; nothing is lost or sent wrongly.
* Actions minutes are consumed per approval event; the Worker's owner filter prevents strangers from spending minutes. The minute budget is worked out in the spec, section 11.1.
* The workflow YAML cannot be executed in unit style tests, so it stays tiny and is covered by `actionlint`, `zizmor`, and a sandbox smoke run.
