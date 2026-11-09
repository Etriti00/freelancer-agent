# freelancer-agent

Finds small Freelancer.com projects that fit your skills, estimates what each is worth,
drafts a price and proposal with AI, and sends them to you on Telegram. Nothing is sent
to Freelancer until you approve the exact text and price.

Status: under construction. See the [design spec](docs/superpowers/specs/2026-11-09-freelancer-agent-design.md)
and the [ADRs](docs/adr/) for the plan.

## Setup

Requires [uv](https://docs.astral.sh/uv/).

```sh
uv sync
uv run pytest
```

Behaviour lives in [config/config.yaml](config/config.yaml) and is validated at startup.
Secrets come from `FA_*` environment variables (see [.env.example](.env.example)) or,
on your own machine, from Windows Credential Manager under the service `freelancer-agent`.

## Checks

```sh
uv run ruff format --check .
uv run ruff check .
uv run pyright
uv run pytest
```
