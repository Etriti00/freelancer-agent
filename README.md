# freelancer-agent

Finds small Freelancer.com projects that fit your skills, rates them with language models,
drafts a price and a proposal text, and sends each draft as a card to you on Telegram.
Only what you approve there is submitted, with exactly the text and the price that were approved.

Status: under construction.

## How it works

1. The hourly run finds small projects on Freelancer.com within the active hours.
2. Each project is rated with a language model.
3. A price and a proposal text are drafted for the ones that pass.
4. The draft is sent to you as a card on Telegram.
5. You approve or decline it on Telegram.
6. Only approved drafts are submitted, with exactly the text and price you approved.
7. An approved bid that had to wait, after a pause for example, is sent by a later run.

## Where it runs

| Part | Runs on | Does |
|---|---|---|
| `hourly.yml` | GitHub Actions | Finds, rates and drafts, once per hour within the active hours |
| `worker/` | Cloudflare | Receives what you tap in Telegram and starts `telegram-event.yml` |
| `mcp-dispatch.yml` | GitHub Actions | Sends missing cards or starts a submit on request |
| `mcp_server` | Your computer | Tools for Claude Code |

## What keeps it safe

* Every switch is off unless set. Without `AGENT_ENABLED=true` no run finds or drafts anything; what you decide in Telegram is still recorded.
* No bid is sent unless `SUBMIT_ENABLED` is `true` and `DRY_RUN` is `false`.
* The MCP server on your computer can read stored projects and store a draft. It has no right to approve one, and no key to Freelancer.
* Approved bids go to Freelancer only with the exact text and price you approved on Telegram.
* The decide job refuses runs started by anyone other than the Telegram relay.
* Secrets are GitHub environment secrets that only the `main` branch can use, or are in Windows Credential Manager on your computer. They are never in the repository.

## Layout

Folders of `src/freelancer_agent`:

| Folder | Purpose |
|---|---|
| `domain` | Pure rules: prices, text checks, hashes |
| `pipeline` | The steps of a run |
| `store` | Database and migrations |
| `freelancer` | API client |
| `llm` | Model providers |
| `telegram` | Cards and prompts |
| `runner` | Commands |
| `mcp_server` | Tools for Claude Code |
| `prompts` | Prompt texts |

## Setup

Requires [uv](https://docs.astral.sh/uv/).

```sh
uv sync
uv run pytest
```

Behaviour lives in [config/config.yaml](config/config.yaml) and is validated at startup.
Secrets come from `FA_*` environment variables (see [.env.example](.env.example)) or,
on your own machine, from Windows Credential Manager under the service `freelancer-agent`.

The full setup, including GitHub environments, the Cloudflare Worker and the webhook,
is in [docs/runbook.md](docs/runbook.md). Do not turn any switch on until the checks there have passed.

## Running it

Commands run with `python -m freelancer_agent.runner <command>`:

| Command | What it does |
|---|---|
| `hourly` | Finds, rates and drafts once per hour within the active hours |
| `failed` | Tells you in Telegram that an hourly run ended badly |
| `telegram_event` | Records what you tapped or typed in Telegram and starts the submit of an approved bid |
| `submit` | Places the bid of one approved draft |
| `send_cards` | Sends the cards that are missing |

Other commands:

| Command | What it does |
|---|---|
| `python -m freelancer_agent.store.migrate upgrade` | Runs database migrations |
| `python -m freelancer_agent.mcp_server` | Starts the MCP server for Claude Code |

Switches (repository variables):

| Switch | Meaning |
|---|---|
| `AGENT_ENABLED` | Off unless `true`: no hourly run, no submit |
| `SUBMIT_ENABLED` | No bid is sent unless `true` |
| `DRY_RUN` | The buttons of the cards do nothing and no bid is sent unless `false` |

See [docs/runbook.md](docs/runbook.md) for the full setup.

## Checks

```sh
uv run ruff format --check .
uv run ruff check .
uv run pyright
uv run pytest
```

Checks of the Worker, inside `worker/`:

```sh
pnpm install --frozen-lockfile
pnpm test
```

The end to end tests need a running Docker, since they start PostgreSQL in containers.

## Further reading

* [Runbook](docs/runbook.md): setup, switches, checks and rotating secrets
* [Architecture decision records](docs/adr/)
* [Design spec](docs/superpowers/specs/2026-11-09-freelancer-agent-design.md)
