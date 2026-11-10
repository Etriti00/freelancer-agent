"""The connection error text kept on StoreError is built only from fixed phrases.

Pure string handling, so a unit test; the E2E test covers a real closed connection.
"""

from __future__ import annotations

import itertools

import pytest

from freelancer_agent.store.repository import CONNECTION_PHRASES, connection_detail

ROW_TEXT = "client secret 77"


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("the connection is closed", "the connection is closed"),
        (
            "consuming input failed: server closed the connection unexpectedly\n"
            "\tThis probably means the server terminated abnormally",
            "server closed the connection unexpectedly",
        ),
        (
            "could not receive data from server: Software caused connection abort",
            "could not receive data from server; Software caused connection abort",
        ),
        (
            "flushing failed: SSL SYSCALL error: EOF detected",
            "SSL SYSCALL error; EOF detected",
        ),
        (
            "could not send data to server: Broken pipe",
            "could not send data to server; Broken pipe",
        ),
        (
            'connection to server at "db.example" (10.0.0.5), port 5432 failed: Connection refused',
            "Connection refused",
        ),
        # OpenSSL 3 wording for a connection closed abruptly, for example by a proxy.
        ("SSL error: unexpected eof while reading", "unexpected eof while reading"),
    ],
)
def test_known_phrases_are_kept_and_nothing_else(message: str, expected: str) -> None:
    assert connection_detail(message) == expected


CLOSED = "server closed the connection unexpectedly"


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        # A server error and a connection drop collected in the same query cycle,
        # in any language or label shape.
        (
            f'consuming input failed: invalid input syntax for type integer: "{ROW_TEXT}"\n'
            f"{CLOSED}",
            CLOSED,
        ),
        (
            f"consuming input failed: ERROR:  x\nDETAIL:  Failing row contains ({ROW_TEXT})\n"
            f"{CLOSED}",
            CLOSED,
        ),
        (f"consuming input failed: შეცდომა:  {ROW_TEXT}\n{CLOSED}", CLOSED),
        (f"consuming input failed: ÖLÜMCÜL (FATAL):  {ROW_TEXT}\nBroken pipe", "Broken pipe"),
        (f"lost:\tERROR:  {ROW_TEXT}; Connection reset by peer", "Connection reset by peer"),
        (f"错误:  {ROW_TEXT}\nthe connection is lost", "the connection is lost"),
        (
            f"SSL error: unexpected eof while reading\nERROR:  {ROW_TEXT}",
            "unexpected eof while reading",
        ),
    ],
)
def test_server_text_never_survives(message: str, expected: str) -> None:
    detail = connection_detail(message)
    assert detail == expected
    assert ROW_TEXT not in (detail or "")
    assert set((detail or "").split("; ")) <= set(CONNECTION_PHRASES)


@pytest.mark.parametrize(
    "message",
    ["", f"ERROR:  {ROW_TEXT}", "unexpected result from command", "x" * 1000],
)
def test_a_message_without_known_phrases_keeps_nothing(message: str) -> None:
    assert connection_detail(message) is None


def test_each_phrase_appears_once_in_a_fixed_order() -> None:
    # Each phrase appears at most once, in a fixed order, whatever the message.
    message = " ".join(CONNECTION_PHRASES) * 3
    detail = connection_detail(message)
    assert detail == "; ".join(CONNECTION_PHRASES)


def test_phrases_are_plain_constants() -> None:
    for left, right in itertools.combinations(CONNECTION_PHRASES, 2):
        assert left != right
    assert all(phrase.isascii() and phrase.strip() == phrase for phrase in CONNECTION_PHRASES)
