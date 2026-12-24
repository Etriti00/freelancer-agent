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

Three workflows in GitHub Actions find, draft and submit. A small Worker at Cloudflare (`worker/`) passes on what you tap in Telegram, and a server on your computer (`mcp_server`) gives Claude Code its tools. The [runbook](docs/runbook.md#what-runs-where) lists each part and the secrets it holds.

## What keeps it safe

* The [three switches](docs/runbook.md#switches) are safe unless set. Without `AGENT_ENABLED` no run finds or drafts anything; what you decide in Telegram is still recorded. A bid is sent only when all three are live.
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

Commands run with `uv run python -m freelancer_agent.runner <command>`:

| Command | What it does |
|---|---|
| `hourly` | Finds, rates and drafts once per hour within the active hours |
| `failed` | Tells you in Telegram that a job was killed or could not report itself (`FAILED_COMMAND` names which) |
| `telegram_event` | Records what you tapped or typed in Telegram and starts the submit of an approved bid |
| `submit` | Places the bid of one approved draft |
| `send_cards` | Sends the cards that are missing |

Other commands:

| Command | What it does |
|---|---|
| `uv run python -m freelancer_agent.store.migrate upgrade` | Runs database migrations as the owner of the database, see the [runbook](docs/runbook.md#0-accounts-and-values) |
| `uv run python -m freelancer_agent.store.login <group> <name> -- <command>` | Creates a database login and gives its address to a command that keeps it |
| `uv run python -m freelancer_agent.mcp_server` | Starts the MCP server for Claude Code |

What the switches do is in the [runbook](docs/runbook.md#switches).

## Checks

```sh
uv run ruff format --check .
uv run ruff check .
uv run pyright
uv run pytest
```

Checks of the Worker, inside `worker/`:

```sh
pnpm install --frozen-lockfile --ignore-scripts
pnpm run format
pnpm run typecheck
pnpm run lint
pnpm run test
pnpm run build
```

The end to end tests need a running Docker, since they start PostgreSQL in containers.

## Further reading

* [Runbook](docs/runbook.md): setup, switches, checks and rotating secrets
* [Architecture decision records](docs/adr/)
* [Design spec](docs/superpowers/specs/2026-11-09-freelancer-agent-design.md)
