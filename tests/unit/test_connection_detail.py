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
    ],
)
def test_anything_that_looks_like_a_server_message_is_dropped(message: str) -> None:
    assert connection_detail(message) is None


def test_the_kept_text_is_bounded() -> None:
    assert connection_detail("x" * 1000) == "x" * DETAIL_LIMIT
