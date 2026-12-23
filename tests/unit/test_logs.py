"""JSON line logs: one safe line per event, and nothing personal or secret in it."""

from __future__ import annotations

import json
import logging
import warnings
from collections.abc import Iterator
from io import StringIO
from typing import Any

import pytest

from freelancer_agent.runner.logs import configure_logging, log
from tests.fixtures.logs import logging_restored

LOGGER = logging.getLogger("tests.logs")
PRIVATE_URL = "https://api.telegram.org/bot123:PRIVATE/sendMessage"


@pytest.fixture
def out() -> Iterator[StringIO]:
    stream = StringIO()
    with logging_restored():
        configure_logging(stream)
        yield stream


def lines(out: StringIO) -> list[dict[str, Any]]:
    return [json.loads(line) for line in out.getvalue().splitlines()]


def test_an_event_is_one_json_line_with_the_fixed_keys_first(out: StringIO) -> None:
    log(LOGGER, "draft_created", draft_id="abc", count=2, retried=True, reason=None)
    (line,) = lines(out)
    assert list(line) == [
        "timestamp",
        "level",
        "component",
        "event",
        "draft_id",
        "count",
        "retried",
        "reason",
    ]
    del line["timestamp"]
    assert line == {
        "level": "info",
        "component": "tests.logs",
        "event": "draft_created",
        "draft_id": "abc",
        "count": 2,
        "retried": True,
        "reason": None,
    }


def test_the_time_is_utc_with_milliseconds(out: StringIO) -> None:
    record = LOGGER.makeRecord("x", logging.INFO, "", 0, "started", (), None)
    record.created = 1_767_225_600.25  # 2026-01-01T00:00:00.250Z
    LOGGER.handle(record)
    assert lines(out)[0]["timestamp"] == "2026-01-01T00:00:00.250Z"


@pytest.mark.parametrize(
    "value",
    [
        1.5,
        object(),
        ["text"],
        {"a": 1},
        ValueError(PRIVATE_URL),
        "Please call me",
        "one\ntwo",
        "one\u2028two",
        PRIVATE_URL,
        "",
        "a" * 129,
    ],
)
def test_only_codes_and_numbers_are_written(out: StringIO, value: object) -> None:
    log(LOGGER, "event", value=value)
    assert lines(out)[0]["value"] == "unloggable"
    assert out.getvalue().count("\n") == 1


def test_a_failure_code_and_an_id_are_written(out: StringIO) -> None:
    log(LOGGER, "event", code="draft:ValueError:hourly:33", id="0b9e-41ac")
    assert (lines(out)[0]["code"], lines(out)[0]["id"]) == (
        "draft:ValueError:hourly:33",
        "0b9e-41ac",
    )


def test_an_exception_shows_as_its_class_name_only(out: StringIO) -> None:
    LOGGER.error("failed", exc_info=ValueError(PRIVATE_URL))
    (line,) = lines(out)
    assert (line["event"], line["level"], line["error"]) == ("failed", "error", "ValueError")
    assert "PRIVATE" not in out.getvalue()
    assert "Traceback" not in out.getvalue()


def test_the_free_text_of_a_library_is_not_written(out: StringIO) -> None:
    logging.getLogger("some.library").warning("POST %s failed", PRIVATE_URL)
    (line,) = lines(out)
    assert (line["component"], line["event"]) == ("some.library", "unstructured")
    assert "PRIVATE" not in out.getvalue()


@pytest.mark.parametrize(
    ("text", "arguments"),
    [("%s", ("private",)), ("sent %d", (PRIVATE_URL,)), ("sent", (PRIVATE_URL,))],
)
def test_the_arguments_of_a_library_are_not_written(
    out: StringIO, capsys: pytest.CaptureFixture[str], text: str, arguments: tuple[str, ...]
) -> None:
    logging.getLogger("some.library").warning(text, *arguments)
    assert [line["event"] for line in lines(out)] == ["unstructured"]
    assert capsys.readouterr() == ("", "")


def test_a_log_that_cannot_be_written_prints_nothing_instead(
    out: StringIO, capsys: pytest.CaptureFixture[str]
) -> None:
    out.close()
    logging.getLogger("some.library").warning("POST %s failed", PRIVATE_URL)
    assert capsys.readouterr() == ("", "")


def test_a_warning_is_a_log_line_without_its_text(
    out: StringIO, capsys: pytest.CaptureFixture[str]
) -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("always")
        logging.captureWarnings(False)
        configure_logging(out)  # Again, since pytest replaces what shows warnings.
        warnings.warn(PRIVATE_URL, stacklevel=1)
    (line,) = lines(out)
    assert (line["component"], line["event"]) == ("py.warnings", "unstructured")
    assert "PRIVATE" not in out.getvalue()
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize("name", ["httpx2", "httpcore2", "urllib3"])
def test_request_logs_of_the_http_libraries_are_off(out: StringIO, name: str) -> None:
    logging.getLogger(name).info("request")
    assert out.getvalue() == ""


def test_configuring_twice_writes_each_line_once(out: StringIO) -> None:
    configure_logging(out)
    log(LOGGER, "event")
    assert len(lines(out)) == 1


@pytest.mark.parametrize("event", ["", "a-b", "Event", "a" * 65, "two words", "event\n"])
def test_an_event_must_be_a_short_code(out: StringIO, event: str) -> None:
    with pytest.raises(ValueError, match="short code"):
        log(LOGGER, event)
    assert out.getvalue() == ""


@pytest.mark.parametrize("name", ["timestamp", "level", "component"])
def test_a_field_cannot_replace_a_fixed_one(out: StringIO, name: str) -> None:
    with pytest.raises(ValueError, match="fixed"):
        log(LOGGER, "event", **{name: "x"})
    assert out.getvalue() == ""
