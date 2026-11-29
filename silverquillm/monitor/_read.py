"""Bounded, read-only access to the files the monitor observes; a bad file reads as absent."""

from __future__ import annotations

import json
import math
import os
import stat
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from silverquillm.karn.definition import KarnError, read_regular

MAX_DOCUMENT = 64 * 1024 * 1024
# Far above any real request's price; summing amounts past Decimal's exponent range raises.
MAX_USD = Decimal(10) ** 12
# Far above any real token or turn count; a larger integer cannot become a float safely.
MAX_COUNT = 10**15
# 9999-12-31T23:59:59.999Z, the last instant a datetime can hold.
MAX_TIMESTAMP_MS = 253_402_300_799_999


def file_identity(path: Path) -> tuple[int, int, int, int] | None:
    """A file's inode, modification time, size and link count, never followed through a
    link; None when it cannot be read. A record whose files keep their identity keeps its
    verdict. The link count is part of it because a file with a second link is refused by
    ``read_regular``: a verdict judged while it had one link must not outlive a new link."""
    try:
        info = os.stat(path, follow_symlinks=False)
    except OSError:
        return None
    return (info.st_ino, info.st_mtime_ns, info.st_size, info.st_nlink)


def read_json(path: Path, *, limit: int = MAX_DOCUMENT) -> Any:
    """A JSON document from a regular file never followed through a link, else None."""
    return read_json_settled(path, limit=limit)[0]


def read_json_settled(path: Path, *, limit: int = MAX_DOCUMENT) -> tuple[Any, bool]:
    """``read_json``'s document, and whether that outcome is settled by the file itself.

    A read that failed for a moment (too many open files, an I/O error) or a file refused for
    having another link is not settled: the same file can read differently later, so a
    verdict drawn from it must not outlive this poll. A missing file, a special file, an
    oversized one or bad JSON is settled for as long as the file keeps its identity.
    """
    try:
        data = read_regular(path, limit=limit)
    except KarnError:
        try:
            info = os.stat(path, follow_symlinks=False)
        except FileNotFoundError:
            return None, True
        except OSError:
            return None, False
        regular = stat.S_ISREG(info.st_mode)
        settled = not regular or (info.st_nlink == 1 and info.st_size > limit)
        return None, settled
    try:
        return json.loads(data), True
    except (ValueError, RecursionError):
        return None, True


def instant(value: Any) -> datetime | None:
    """An aware UTC time from an ISO 8601 string, else None (Docker's zero time included)."""
    if not isinstance(value, str) or len(value) > 64:
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    if moment.tzinfo is None or moment.year < 2000:
        return None
    try:
        return moment.astimezone(UTC)
    except OverflowError:  # year 9999 behind UTC
        return None


def number(value: Any) -> float | None:
    """A finite float from a JSON number; an integer too large for a float is None."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        value = float(value)
    except OverflowError:
        return None
    return value if math.isfinite(value) else None


def count(value: Any) -> int | None:
    """A token, turn or request count within ``MAX_COUNT``, else None (unknown)."""
    return value if type(value) is int and 0 <= value <= MAX_COUNT else None


def timestamp_ms(value: Any) -> int | None:
    """A positive epoch-millisecond time a datetime can hold, else None (unknown)."""
    return value if type(value) is int and 0 < value <= MAX_TIMESTAMP_MS else None


def mapping(value: Any) -> dict:
    return value if isinstance(value, dict) else {}
