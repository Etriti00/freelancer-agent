"""Shared pytest fixtures."""

from tests.fixtures.freelancer_stub import freelancer_stub
from tests.fixtures.llm_service import repo, sleeps
from tests.fixtures.llm_stub import anthropic_stub, gemini_stub, openai_stub
from tests.fixtures.postgres import db, migrated_database
from tests.fixtures.telegram_stub import telegram_stub

__all__ = [
    "anthropic_stub",
    "db",
    "freelancer_stub",
    "gemini_stub",
    "migrated_database",
    "openai_stub",
    "repo",
    "sleeps",
    "telegram_stub",
]
