"""The command that creates a login of the database and hands its address on."""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from pydantic import SecretStr

from freelancer_agent.store.reading import laptop_reader
from tests.fixtures.postgres import OWNER, OWNER_PASSWORD, DatabaseUrls

# Stands for ``gh secret set``: keeps its input, and says whether it could see the owner's.
KEEP = (
    "import os, pathlib, sys; pathlib.Path(sys.argv[1]).write_text("
    "sys.stdin.read() + ' owner' * ('FA_DATABASE_OWNER_URL' in os.environ))"
)
FAIL = "import sys; sys.stdin.read(); sys.exit(3)"
# Fails too, after a statement as the owner.
FAIL_AFTER = (
    "import sys, psycopg; sys.stdin.read();"
    " psycopg.connect(sys.argv[1], autocommit=True).execute(sys.argv[2]); sys.exit(3)"
)
END_OTHERS = (
    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename = current_user"
    " AND datname = current_database() AND pid <> pg_backend_pid()"
)


def create(
    owner_url: str | None, *arguments: str, keep: Sequence[str] = ("--", sys.executable)
) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("FA_")}
    env["PYTHON_KEYRING_BACKEND"] = "keyring.backends.null.Keyring"
    if owner_url is not None:
        env["FA_DATABASE_OWNER_URL"] = owner_url
    command = [sys.executable, "-m", "freelancer_agent.store.login", *arguments, *keep]
    return subprocess.run(  # noqa: S603
        command, env=env, capture_output=True, text=True, timeout=60, check=False
    )


def keeping(folder: Path) -> tuple[str, ...]:
    return ("--", sys.executable, "-c", KEEP, str(folder / "kept"))


def exists(database: DatabaseUrls, name: str) -> bool:
    with psycopg.connect(database.owner_url) as owner:
        found = owner.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (name,)).fetchone()
    return found is not None


def test_a_login_is_in_its_group_and_no_other(
    migrated_database: DatabaseUrls, tmp_path: Path
) -> None:
    made = create(migrated_database.owner_url, "fa_drafter", "first_runner", keep=keeping(tmp_path))
    assert (made.returncode, made.stdout) == (0, "")
    address = (tmp_path / "kept").read_text()
    password = conninfo_to_dict(address)["password"]
    assert str(password) not in made.stderr
    with psycopg.connect(address) as connection:
        assert connection.execute(
            "SELECT r.rolname, r.rolcreaterole OR r.rolcreatedb OR r.rolsuper,"
            " array(SELECT g.rolname::text FROM pg_auth_members m JOIN pg_roles g"
            "   ON g.oid = m.roleid WHERE m.member = r.oid),"
            " pg_has_role(r.oid, 'fa_drafter', 'MEMBER WITH ADMIN OPTION')"
            " FROM pg_roles r WHERE r.rolname = session_user"
        ).fetchone() == ("first_runner", False, ["fa_drafter"], False)
        connection.execute("SELECT count(*) FROM drafts")


def test_the_login_of_the_laptop_is_the_one_its_tools_accept(
    migrated_database: DatabaseUrls, tmp_path: Path
) -> None:
    made = create(migrated_database.owner_url, "fa_mcp", "first_laptop", keep=keeping(tmp_path))
    assert made.returncode == 0, made.stderr
    with laptop_reader(SecretStr((tmp_path / "kept").read_text())) as reader:
        assert reader.project(1) is None


def test_a_name_is_used_once_and_the_first_login_goes_on(
    migrated_database: DatabaseUrls, tmp_path: Path
) -> None:
    given = (migrated_database.owner_url, "fa_approver", "one_approver")
    assert create(*given, keep=keeping(tmp_path)).returncode == 0
    again = create(*given, keep=("--", sys.executable, "-c", FAIL))
    assert (again.returncode, "create login" in again.stderr) == (1, True)
    assert "PASSWORD" not in again.stderr
    psycopg.connect((tmp_path / "kept").read_text()).close()


@pytest.mark.parametrize(
    ("command", "why"),
    [
        ((sys.executable, "-c", FAIL), "ended with 3. The login was removed. If its address was"),
        (("no-such-program-here",), "no program no-such-program-here. No login was made."),
    ],
)
def test_a_login_nobody_keeps_is_removed(
    migrated_database: DatabaseUrls, command: tuple[str, ...], why: str
) -> None:
    made = create(migrated_database.owner_url, "fa_drafter", "not_kept", keep=("--", *command))
    assert (made.returncode, why in made.stderr) == (1, True), made.stderr
    assert not exists(migrated_database, "not_kept")


def test_a_login_is_removed_even_if_the_connection_was_lost_meanwhile(
    migrated_database: DatabaseUrls,
) -> None:
    owner = migrated_database.owner_url
    keep = ("--", sys.executable, "-c", FAIL_AFTER, owner, END_OTHERS)
    made = create(owner, "fa_drafter", "lost_line", keep=keep)
    assert (made.returncode, "The login was removed" in made.stderr) == (1, True), made.stderr
    assert not exists(migrated_database, "lost_line")


def test_a_login_that_cannot_be_removed_is_named(migrated_database: DatabaseUrls) -> None:
    owner = migrated_database.owner_url
    keep = ("--", sys.executable, "-c", FAIL_AFTER, owner, "GRANT SELECT ON drafts TO held_fast")
    made = create(owner, "fa_drafter", "held_fast", keep=keep)
    try:
        assert exists(migrated_database, "held_fast")
        assert made.returncode == 1
        assert "The login held_fast is still there. Remove it with DROP ROLE" in made.stderr
        assert "was removed" not in made.stderr
    finally:
        with psycopg.connect(owner, autocommit=True) as connection:
            connection.execute("REVOKE SELECT ON drafts FROM held_fast")
            connection.execute("DROP ROLE held_fast")


def test_the_address_says_what_the_owner_took_from_the_environment(
    migrated_database: DatabaseUrls, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Where the address is used later, ``PGDATABASE`` and ``PGPORT`` say something else."""
    full = conninfo_to_dict(migrated_database.owner_url)
    monkeypatch.setenv("PGDATABASE", str(full["dbname"]))
    monkeypatch.setenv("PGPORT", str(full["port"]))
    short = make_conninfo("", **{k: v for k, v in full.items() if k not in {"dbname", "port"}})
    made = create(short, "fa_drafter", "from_short", keep=keeping(tmp_path))
    assert made.returncode == 0, made.stderr
    kept = conninfo_to_dict((tmp_path / "kept").read_text())
    assert (kept.get("dbname"), kept.get("port")) == (full["dbname"], full["port"])


def test_a_login_that_cannot_connect_is_removed_and_not_handed_on(
    migrated_database: DatabaseUrls, tmp_path: Path
) -> None:
    with psycopg.connect(migrated_database.owner_url, autocommit=True) as owner:
        name = sql.Identifier(owner.info.dbname)
        owner.execute(sql.SQL("REVOKE CONNECT ON DATABASE {} FROM PUBLIC").format(name))
        try:
            made = create(
                migrated_database.owner_url, "fa_drafter", "shut_out", keep=keeping(tmp_path)
            )
        finally:
            owner.execute(sql.SQL("GRANT CONNECT ON DATABASE {} TO PUBLIC").format(name))
    assert (made.returncode, (tmp_path / "kept").exists()) == (1, False)
    assert not exists(migrated_database, "shut_out")


def test_nothing_of_the_owner_is_handed_on(migrated_database: DatabaseUrls, tmp_path: Path) -> None:
    """Parameters after the question mark count more than the user in front of the host."""
    twice = f"{migrated_database.owner_url}?user={OWNER}&password={OWNER_PASSWORD}"
    made = create(twice, "fa_drafter", "not_the_owner", keep=keeping(tmp_path))
    assert made.returncode == 0, made.stderr
    address = (tmp_path / "kept").read_text()
    assert OWNER_PASSWORD not in address
    with psycopg.connect(address) as connection:
        assert connection.execute("SELECT session_user::text").fetchone() == ("not_the_owner",)


@pytest.mark.parametrize(
    "arguments",
    [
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


def test_without_a_command_nothing_is_created() -> None:
    """There is nobody to give the address to, and it is never shown."""
    given = ("postgresql://nobody:x@127.0.0.1:1/none", "fa_drafter", "some_name")
    assert [create(*given, keep=keep).returncode for keep in ((), ("--",))] == [2, 2]


def test_a_missing_owner_address_is_named() -> None:
    made = create(None, "fa_drafter", "some_name")
    assert (made.returncode, "database_owner_url" in made.stderr) == (1, True)
