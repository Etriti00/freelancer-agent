"""The connection error text kept on StoreError must never carry server messages.

Pure string filtering, so a unit test; the E2E test covers a real closed connection.
"""

from __future__ import annotations

import pytest

from freelancer_agent.store.repository import DETAIL_LIMIT, connection_detail


@pytest.mark.parametrize(
    "message",
    [
        "the connection is closed",
        "consuming input failed: server closed the connection unexpectedly\n"
        "\tThis probably means the server terminated abnormally",
        "could not receive data from server: Software caused connection abort",
        "flushing failed: SSL SYSCALL error: EOF detected",
        "SSL error: decryption failed or bad record mac",
        "the connection was closed: SSL SYSCALL error: EOF detected",
        "could not send data to server: Broken pipe",
        'lost synchronization with server: got message type "x", length 5',
        'could not translate host name "db.example" to address: Name or service not known',
        'connection to server on socket "/tmp/.s.PGSQL.5432" failed: No such file or'
        " directory\n\tIs the server running locally and accepting connections?",
        'connection to server at "db.example" (10.0.0.5), port 5432 failed: Connection refused',
    ],
)
def test_libpq_wording_is_kept(message: str) -> None:
    assert connection_detail(message) == message


@pytest.mark.parametrize(
    "message",
    [
        # A server error and a connection drop collected in the same query cycle.
        'consuming input failed: ERROR:  new row for relation "clients" violates check'
        " constraint\nDETAIL:  Failing row contains (77, client secret)\n"
        "server closed the connection unexpectedly",
        "FATAL:  terminating connection due to administrator command",
        "server closed the connection unexpectedly\nDETAIL:  Key (id)=(5) already exists.",
        "lost: HINT:  something",
        "x\n  CONTEXT:  SQL statement",
        # Servers with lc_messages in another language translate the labels.
        "consuming input failed: ERREUR:  y\nDÉTAIL : La ligne en échec contient (77)",
        "server closed the connection unexpectedly\r\nDETALLE:  (5)",
        # Scripts without letter case, and the full width colon.
        "consuming input failed: 错误:  违反检查约束\n详细信息:  失败, 行包含(77, 客户)",
        "server closed the connection unexpectedly\n오류:  x\n상세정보:  (77)",
        f"consuming input failed: エラー:  x\n詳細{chr(0xFF1A)}  (77, 顧客)",
        # Cyrillic labels are the input under test, not look alike Latin letters.
        "Russian: ОШИБКА:  x\nПОДРОБНОСТИ:  (77)",  # noqa: RUF001
        "short: IO: 77",
        # Georgian letters are lower case in Unicode; any non ASCII text is dropped.
        "consuming input failed: შეცდომა:  x\nდეტალი:  (77)",
        "consuming input failed: ÖLÜMCÜL (FATAL):  x",
        "consuming input failed: NOM DE SCHÉMA :  public",
        # ASCII labels that are not one upper case word.
        "server closed the connection unexpectedly\nLINE 1: SELECT 'client secret'",
        "lost: SCHEMA NAME:  public",
        "lost: ERROR (FATAL):  x",
    ],
)
def test_anything_that_looks_like_a_server_message_is_dropped(message: str) -> None:
    assert connection_detail(message) is None


def test_non_ascii_libpq_text_is_dropped_too() -> None:
    # A host name outside ASCII costs the diagnostic; dropping never leaks a row.
    assert connection_detail('could not translate host name "bücher.example"') is None


def test_the_kept_text_is_bounded() -> None:
    assert connection_detail("x" * 1000) == "x" * DETAIL_LIMIT
