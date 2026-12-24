"""The command that creates a login of the database and hands its address on."""

from __future__ import annotations

import os
import subprocess
import sys

import psycopg
import pytest
from pydantic import SecretStr

from freelancer_agent.store import login
from freelancer_agent.store.reading import laptop_reader
from tests.fixtures.postgres import DatabaseUrls


def create(owner_url: str | None, *arguments: str) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("FA_")}
    env["PYTHON_KEYRING_BACKEND"] = "keyring.backends.null.Keyring"
    if owner_url is not None:
        env["FA_DATABASE_OWNER_URL"] = owner_url
    command = [sys.executable, "-m", "freelancer_agent.store.login", *arguments]
    return subprocess.run(  # noqa: S603
        command, env=env, capture_output=True, text=True, timeout=60, check=False
    )


def test_a_login_is_in_its_group_and_no_other(migrated_database: DatabaseUrls) -> None:
    made = create(migrated_database.owner_url, "fa_drafter", "first_runner")
    assert (made.returncode, made.stderr) == (0, "")
    with psycopg.connect(made.stdout) as connection:
        assert connection.execute(
            "SELECT r.rolname, r.rolcreaterole OR r.rolcreatedb OR r.rolsuper,"
            " array(SELECT g.rolname::text FROM pg_auth_members m JOIN pg_roles g"
            "   ON g.oid = m.roleid WHERE m.member = r.oid),"
            " pg_has_role(r.oid, 'fa_drafter', 'MEMBER WITH ADMIN OPTION')"
            " FROM pg_roles r WHERE r.rolname = session_user"
        ).fetchone() == ("first_runner", False, ["fa_drafter"], False)
        connection.execute("SELECT count(*) FROM drafts")


def test_the_login_of_the_laptop_is_the_one_its_tools_accept(
    migrated_database: DatabaseUrls,
) -> None:
    made = create(migrated_database.owner_url, "fa_mcp", "first_laptop")
    assert made.returncode == 0, made.stderr
    with laptop_reader(SecretStr(made.stdout)) as reader:
        assert reader.project(1) is None


def test_a_name_is_used_once_and_the_first_login_goes_on(
    migrated_database: DatabaseUrls,
) -> None:
    first = create(migrated_database.owner_url, "fa_approver", "one_approver")
    again = create(migrated_database.owner_url, "fa_approver", "one_approver")
    assert (again.returncode, again.stdout) == (1, "")
    assert "create login" in again.stderr
    assert "PASSWORD" not in again.stderr
    psycopg.connect(first.stdout).close()


@pytest.mark.parametrize(
    "arguments",
    [
        (),
        ("fa_drafter",),
        ("neon_superuser", "some_name"),
        ("fa_drafter", "fa_other"),
        ("fa_drafter", 'x" SUPERUSER'),
        ("fa_drafter", "pg_name"),
        ("fa_drafter", "some_name", "more"),
    ],
)
def test_wrong_arguments_create_nothing(arguments: tuple[str, ...]) -> None:
    made = create("postgresql://nobody:x@127.0.0.1:1/none", *arguments)
    assert (made.returncode, made.stdout) == (2, "")
    assert "Groups: fa_drafter" in made.stderr


def test_a_missing_owner_address_is_named() -> None:
    made = create(None, "fa_drafter", "some_name")
    assert (made.returncode, made.stdout) == (1, "")
    assert "database_owner_url" in made.stderr


def test_the_address_is_never_shown_in_a_terminal(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """It stops before it even looks for the address of the owner."""
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    assert login.main(["fa_drafter", "some_name"]) == 2
    shown = capsys.readouterr()
    assert (shown.out, "with a pipe" in shown.err) == ("", True)
