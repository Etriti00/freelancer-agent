"""Shared pytest fixtures."""

from tests.fixtures.freelancer_stub import freelancer_stub
from tests.fixtures.postgres import db, migrated_database

__all__ = ["db", "freelancer_stub", "migrated_database"]
