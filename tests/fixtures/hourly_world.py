"""A world for the hourly run: stub servers for every service, and the runner's own
login on a real PostgreSQL where every step is committed."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import psycopg
import pytest
from psycopg import sql
from pydantic import SecretStr

from freelancer_agent.config import AppConfig
from freelancer_agent.freelancer.client import FreelancerClient
from freelancer_agent.llm.anthropic_adapter import AnthropicAdapter
from freelancer_agent.llm.gemini_adapter import GeminiAdapter
from freelancer_agent.llm.service import RoleModel
from freelancer_agent.llm.types import Role
from freelancer_agent.pipeline.cards import CardsService
from freelancer_agent.runner.hourly import HourlyParts, note_told, run_hourly
from freelancer_agent.store.connection import connect
from freelancer_agent.store.migrate import upgrade
from freelancer_agent.store.repository import Repository
from freelancer_agent.telegram.alerts import RunReport
from freelancer_agent.telegram.client import TelegramClient
from tests.e2e.test_pipeline_propose import (
    ANALYST,
    CRITIC,
    GENERATOR,
    PROPOSAL,
    TRIAGE,
    client_path,
    path,
    rating,
    review,
    value,
)
from tests.fixtures.config_factory import make_config
from tests.fixtures.freelancer_stub import (
    Reply,
    StubFreelancer,
    client_json,
    project_json,
    self_json,
)
from tests.fixtures.http_stub import StubHttp
from tests.fixtures.llm_service import Sleeps, llm_service, model_config
from tests.fixtures.llm_stub import StubLLM
from tests.fixtures.postgres import DatabaseUrls, start_neon_like
from tests.fixtures.telegram_stub import BOT_TOKEN, OWNER_CHAT_ID, StubTelegram

SEARCH = "projects/0.1/projects/active/"
SELF = "users/0.1/self/"
BIDS = "projects/0.1/bids/"
DOWN = Reply(status=503, body="")


@dataclass(frozen=True, slots=True)
class Finished:
    code: int
    printed: str
    github_output: str


MASK = "::add-mask::"  # GitHub hides what follows in the rest of the log.


def events(printed: str) -> list[dict[str, Any]]:
    """The log lines without what differs from run to run."""
    lines = [json.loads(line) for line in printed.splitlines() if not line.startswith(MASK)]
    dropped = ("timestamp", "level", "component", "github_run_id")
    return [{k: v for k, v in line.items() if k not in dropped} for line in lines]


class Killed(BaseException):
    """The process dies here: nothing may catch it or clean up."""


@pytest.fixture(scope="module")
def server() -> Iterator[DatabaseUrls]:
    container, database = start_neon_like()
    try:
        upgrade(database.owner_url)
        with psycopg.connect(database.superuser_url, autocommit=True) as admin:
            admin.execute("CREATE ROLE runner LOGIN PASSWORD 'throwaway' IN ROLE fa_drafter")
        yield database
    finally:
        container.stop()


@dataclass
class World:
    admin: psycopg.Connection[Any]
    runner_url: SecretStr
    api: StubFreelancer
    claude: StubLLM
    gemini: StubLLM
    telegram: StubTelegram
    http: StubHttp
    submits: list[str] = field(default_factory=list[str])
    submit_code: str | None = None
    # Called before each read of a project; raises to kill the run there.
    before_read: Callable[[int], None] = lambda _: None

    def post(self, *project_ids: int) -> None:
        """Let these projects be the ones the search returns, newest first."""
        now = datetime.now(UTC)
        raws = [
            project_json(
                id=n,
                owner_id=1000 + n,
                time_submitted=int((now - timedelta(minutes=10 + i)).timestamp()),
                jobs=[{"id": 13, "name": "Python"}, {"id": 9, "name": "Data"}],
            )
            for i, n in enumerate(project_ids)
        ]
        self.api.success(SEARCH, {"projects": raws, "total_count": len(raws)})
        for raw in raws:
            self.api.success(path(raw["id"]), raw)
            owner = {"id": raw["owner_id"], "username": f"client{raw['id']}"}
            self.api.success(client_path(raw["id"]), client_json(**owner))

    def run(
        self,
        *,
        budget: int = 10_000_000,
        dry_run: bool = True,
        config: AppConfig | None = None,
        told: bool = True,
        now: datetime | None = None,
    ) -> RunReport:
        """``told`` is whether the owner got the alert."""
        config = config or make_config()
        world, sleeps = self, Sleeps()

        class Reader(FreelancerClient):
            def get_project(self, project_id: int) -> Any:
                world.before_read(project_id)
                return super().get_project(project_id)

        def claude(model: str) -> RoleModel:
            adapter = AnthropicAdapter(
                model_config("anthropic", model), api_key="k", base_url=self.claude.base_url
            )
            return RoleModel(adapter, Decimal("1.00"), Decimal("5.00"))

        gemini = GeminiAdapter(
            model_config("gemini", CRITIC), api_key="k", base_url=self.gemini.base_url
        )
        telegram = TelegramClient(BOT_TOKEN, OWNER_CHAT_ID, base_url=self.telegram.base_url)
        with (
            connect(self.runner_url) as connection,
            Reader(self.api.base_url, SecretStr("t"), sleep=sleeps) as reader,
        ):
            repo = Repository(connection)
            roles = {
                Role.TRIAGE: claude(TRIAGE),
                Role.ANALYST: claude(ANALYST),
                Role.GENERATOR: claude(GENERATOR),
                Role.CRITIC: RoleModel(gemini, Decimal("1.50"), Decimal("7.50")),
            }
            parts = HourlyParts(
                repo=repo,
                reader=reader,
                llm=llm_service(roles, repo, sleeps, budget=budget),
                cards=CardsService(repo, telegram, (), dry_run=dry_run, sleep=sleeps),
                start_submit=self._start_submit,
                config=config,
            )
            now = now or datetime.now(UTC)
            report = run_hourly(parts, now=now, submits_allowed=True)
            if told:
                note_told(repo, report, started=now)
            return report

    def settings(self, config: Path, **changes: str | None) -> dict[str, str]:
        """The environment of a job, with ``changes``; None leaves a variable out.
        ``EVENT`` is the input of the event workflow, which comes in a file."""
        run = {"inputs": {"event": changes.pop("EVENT", None)}}
        event_file = config.with_name("github_event.json")
        event_file.write_text(json.dumps(run), encoding="utf-8")
        urls = {
            "freelancer": self.api.base_url,
            "telegram": self.telegram.base_url,
            "github": self.http.base_url,
            "anthropic": self.claude.base_url,
            "openai": self.claude.base_url,  # Answers 404; nothing may leave this machine.
            "gemini": self.gemini.base_url,
        }
        given: dict[str, str | None] = {
            "AGENT_ENABLED": "true",
            "FA_CONFIG": str(config),
            "FA_OWNER_CHAT_ID": str(OWNER_CHAT_ID),
            "FA_LOCAL_ENDPOINTS": json.dumps(urls),
            "FA_DATABASE_URL": self.runner_url.get_secret_value(),
            "FA_FREELANCER_TOKEN": "secret-freelancer",
            "FA_TELEGRAM_BOT_TOKEN": BOT_TOKEN,
            "FA_ANTHROPIC_API_KEY": "secret-anthropic",
            "FA_OPENAI_API_KEY": "secret-openai",
            "FA_GEMINI_API_KEY": "secret-gemini",
            "FA_GITHUB_TOKEN": "secret-github",
            "FA_HEARTBEAT_URL": f"{self.http.base_url}/ping/secret-heartbeat",
            "GITHUB_REPOSITORY": "owner/repo",
            "GITHUB_RUN_ID": "77",
            "GITHUB_EVENT_PATH": str(event_file),
            "GITHUB_OUTPUT": str(config.with_name("github_output")),
            # The credential store of this computer must not fill a gap in a test.
            "PYTHON_KEYRING_BACKEND": "keyring.backends.null.Keyring",
            **changes,
        }
        return {name: value for name, value in given.items() if value is not None}

    def start(self, name: str, config: Path, **changes: str | None) -> subprocess.Popen[str]:
        """``python -m freelancer_agent.runner <name>`` as the workflow starts it."""
        config.with_name("github_output").write_text("", encoding="utf-8")
        base = {k: v for k, v in os.environ.items() if not k.startswith(("FA_", "GITHUB_"))}
        return subprocess.Popen(  # noqa: S603
            [sys.executable, "-m", "freelancer_agent.runner", name],
            env=base | self.settings(config, **changes),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )

    def command(self, name: str, config: Path, **changes: str | None) -> Finished:
        """The same, waited for."""
        process = self.start(name, config, **changes)
        try:
            printed, _ = process.communicate(timeout=100)
        finally:
            process.kill()
        assert "secret-" not in printed
        assert BOT_TOKEN not in printed
        assert "throwaway" not in printed
        output = config.with_name("github_output").read_text(encoding="utf-8")
        return Finished(process.returncode, printed, output)

    def rows(self, query: Any) -> list[tuple[Any, ...]]:
        return self.admin.execute(query).fetchall()

    def projects(self) -> dict[int, str]:
        return dict(self.rows("SELECT id, disposition FROM projects ORDER BY id"))

    def drafts(self) -> list[tuple[int, str]]:
        return self.rows("SELECT project_id, status FROM drafts ORDER BY project_id")  # pyright: ignore[reportReturnType]

    def last_run(self) -> tuple[Any, ...]:
        return self.rows(
            "SELECT outcome, error, projects_seen, projects_triaged, drafts_created,"
            " finished_at IS NOT NULL FROM runs ORDER BY started_at DESC LIMIT 1"
        )[0]

    def costs_match(self) -> bool:
        """The run row and the calls it paid for agree, and it did pay."""
        ((run, calls),) = self.rows(
            "SELECT (SELECT llm_cost_usd_micros FROM runs),"
            " (SELECT sum(cost_usd_micros) FROM llm_calls)"
        )
        return run == calls and run > 0

    def cards(self) -> list[dict[str, Any]]:
        return [call.body for call in self.telegram.calls if call.method == "sendMessage"]

    def edits(self) -> list[dict[str, Any]]:
        return [call.body for call in self.telegram.calls if call.method == "editMessageText"]

    def _start_submit(self, draft_id: str) -> str | None:
        self.submits.append(draft_id)
        return self.submit_code

    def cut_connection(self) -> None:
        self.admin.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename = 'runner'"
        )

    def nothing_was_submitted(self) -> bool:
        reads_only = all(request.method == "GET" for request in self.api.requests)
        return reads_only and not self.submits


@pytest.fixture
def world(  # noqa: PLR0913, PLR0917
    request: pytest.FixtureRequest,
    server: DatabaseUrls,
    freelancer_stub: StubFreelancer,
    anthropic_stub: StubLLM,
    gemini_stub: StubLLM,
    telegram_stub: StubTelegram,
    http_stub: StubHttp,
) -> Iterator[World]:
    parts = urlsplit(server.superuser_url)
    name = f"copy_{abs(hash(request.node.name))}"
    with psycopg.connect(server.superuser_url, autocommit=True) as setup:
        template = sql.Identifier(parts.path[1:])
        setup.execute("SELECT 1")
        with psycopg.connect(
            parts._replace(path="/postgres").geturl(), autocommit=True
        ) as maintenance:
            setup.close()
            maintenance.execute(
                sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(sql.Identifier(name), template)
            )
    freelancer_stub.success(SELF, self_json())
    freelancer_stub.success(BIDS, {"bids": []})
    anthropic_stub.text(TRIAGE, rating())
    anthropic_stub.text(ANALYST, value())
    anthropic_stub.text(GENERATOR, json.dumps({"text": PROPOSAL}))
    gemini_stub.reply(CRITIC, review())
    runner = f"postgresql://runner:throwaway@{parts.hostname}:{parts.port}/{name}"
    with psycopg.connect(parts._replace(path=f"/{name}").geturl(), autocommit=True) as admin:
        yield World(
            admin,
            SecretStr(runner),
            freelancer_stub,
            anthropic_stub,
            gemini_stub,
            telegram_stub,
            http_stub,
        )
