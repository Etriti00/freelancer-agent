"""Keep what ``configure_logging`` changes for the whole process inside one test."""

from __future__ import annotations

import logging
from collections.abc import Generator
from contextlib import contextmanager


@contextmanager
def logging_restored() -> Generator[None]:
    root = logging.getLogger()
    before = (root.handlers, root.level, logging.raiseExceptions)
    try:
        yield
    finally:
        root.handlers, root.level, logging.raiseExceptions = before
        logging.captureWarnings(False)
