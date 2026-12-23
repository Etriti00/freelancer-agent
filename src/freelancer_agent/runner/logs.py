"""JSON line logs for the jobs (spec section 9).

A log line holds codes, ids and counts. Free text from clients or models and the
messages of exceptions can carry personal data or secrets, so they are left out:
an exception shows as its class name only, and a message that has arguments or is no
short code, as libraries write them, shows as ``unstructured`` with its logger and level.
"""

from __future__ import annotations

import json
import logging
import re
import sys
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import TextIO, cast

_FIXED = ("timestamp", "level", "component", "event")
_EVENT = re.compile(r"[a-z0-9_]{1,64}")
# Codes, ids and names of classes; a sentence or an address does not fit.
_CODE = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
# Their request logs include URLs, some of which are secret.
_QUIET_LOGGERS = ("httpx2", "httpcore2", "urllib3")


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        moment = datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds")
        # Never filled in: an argument could be a secret that looks like a code, and one
        # that does not fit would make Python print them all.
        event = "" if record.args else str(record.msg)
        line: dict[str, object] = {
            "timestamp": moment.replace("+00:00", "Z"),
            "level": record.levelname.lower(),
            "component": record.name,
            "event": event if _EVENT.fullmatch(event) else "unstructured",
        }
        for name, value in cast("Mapping[str, object]", getattr(record, "fields", {})).items():
            line[name] = value if _loggable(value) else "unloggable"
        if record.exc_info and record.exc_info[0] is not None:
            line["error"] = record.exc_info[0].__name__
        return json.dumps(line, separators=(",", ":"))


def _loggable(value: object) -> bool:
    if isinstance(value, str):
        return _CODE.fullmatch(value) is not None
    return value is None or isinstance(value, int)


def configure_logging(stream: TextIO | None = None, *, level: int = logging.INFO) -> None:
    """Send every log line of the process to ``stream`` (stderr) as JSON, once."""
    handler = logging.StreamHandler(sys.stderr if stream is None else stream)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(level)
    logging.raiseExceptions = False  # Else a failed write prints the message as it is.
    logging.captureWarnings(True)  # Else they go to stderr as free text.
    for name in _QUIET_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)


def log(logger: logging.Logger, event: str, **fields: object) -> None:
    if not _EVENT.fullmatch(event):
        raise ValueError("an event is a short code")
    if not fields.keys().isdisjoint(_FIXED):
        raise ValueError("a field must not replace a fixed one")
    logger.info(event, extra={"fields": fields})
