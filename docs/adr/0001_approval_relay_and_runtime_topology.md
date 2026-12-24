# 0001: Approval relay on a Cloudflare Worker, logic in GitHub Actions

Date: 2026-11-09
Status: Accepted (relay identity and command tokens added after review round 2)

## Context

Every draft needs the owner's explicit approval in Telegram before anything is sent to Freelancer. The hourly runner lives in GitHub Actions, whose jobs are ephemeral. Telegram callbacks arrive at any time and need a receiver, and early bids win, so approve to bid latency matters. The owner locked GitHub Actions cron as the scheduler.

## Decision

Point the Telegram webhook (with `secret_token`) at a stateless Cloudflare Worker. The Worker checks the secret header, the owner's user id, and the chat type, dispatches `telegram-event.yml` through `workflow_dispatch` with only the minimal event fields, and only after the dispatch succeeds answers the webhook with an `answerCallbackQuery` reply. A webhook reply is the HTTP response, so the Worker returns either 200 with the ack, or 500 with no ack so that Telegram retries delivery. All decisions and the submission run in Python inside that workflow, in two jobs: `decide` (approver credentials) then `submit` (runner credentials). The hourly run also reconciles any approved but unsubmitted drafts as a fallback, by dispatching `mcp-dispatch.yml task=submit` for them rather than submitting inline.

The Worker holds no Freelancer, LLM, Telegram bot, or database credentials. It holds a webhook secret, the owner id, and the private key of a GitHub App whose only permission is Actions write and which is installed on this one repository. For each event it asks GitHub for a token of its own, which ends after an hour. The app is a dedicated identity, not the owner's own account. The first step of the `decide` job checks that `GITHUB_ACTOR` and `GITHUB_TRIGGERING_ACTOR` equal the `RELAY_ACTOR` variable of the `approver` environment and stops otherwise, so a run started, or started again, with any other token, for example the owner's laptop token, is ignored (ADR 0004, item 5). As a second, independent control every state changing command, including `/pause` and `/resume`, needs a single use token tap: the `decide` job answers those commands with a confirmation card, and only the tap changes state.

## Alternatives considered

* **Worker submits directly to Freelancer.** Lowest latency, but places the Freelancer token and database access in a third runtime and duplicates submit logic in TypeScript. Rejected for exposure.
* **Poll `getUpdates` at the start of each hourly run.** Simplest, but up to 60 minutes between approval and bid. Rejected. Kept only as a reconcile style fallback for approved drafts.
* **Always on process (VPS, Fly.io, Raspberry Pi).** Best latency and one codebase, but contradicts the scheduler decision and adds a server to patch and monitor. Documented as the upgrade path.
* **Vercel function instead of a Worker.** Equivalent design; Cloudflare chosen for the free tier and simple deploy. Open question for the owner.
* **A machine user with a fine grained token.** Planned at first, but GitHub does not allow it: such a token cannot reach a repository of another personal account where its owner is only a collaborator. The classic token that would work can also push code. Rejected for that.
* **Worker dispatching with the owner's own token.** Rejected: the same identity as the laptop token, so the actor check could not tell them apart.

## Consequences

* Approve to bid latency is roughly 30 to 90 seconds, dominated by Actions startup. The callback spinner on the owner's phone lasts as long as the dispatch call (normally under a second).
* A second language (TypeScript) for about 80 lines, covered by its own tests.
* The Worker is a single point for approvals: if it is down, Telegram retries and the owner can retry; nothing is lost or sent wrongly.
* A second GitHub identity exists to be created, secured, and rotated.
* `/pause` and `/resume` take two taps; `AGENT_ENABLED=false` remains the immediate kill switch.
* Actions minutes are consumed per event; the Worker's owner filter prevents strangers from spending minutes, and the actor check makes dispatches from other identities cost one short job. The minute budget is worked out in the spec, section 11.1.
* The workflow YAML cannot be executed in unit style tests, so it stays tiny and is covered by `actionlint`, `zizmor`, and a sandbox smoke run, which includes checking that a dispatch with the owner's own token is rejected.
