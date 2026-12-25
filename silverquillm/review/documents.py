"""Strict reading, checking and writing of the code review benchmark's JSON files.

A refusal names the field that broke the format, so a file edited by hand can be repaired
from the message alone. Quoted values are bounded and escaped: some come from a reviewer.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import tempfile
from collections.abc import Callable, Collection
from pathlib import Path, PurePosixPath
from typing import Any

from silverquillm.karn.definition import DIGEST, KarnError, canonical, read_regular, strict_json
from silverquillm.queue_state import _write_atomically

FORMAT_VERSION = 1
MAX_TEXT = 8000
MAX_FILE_BYTES = 16 * 1024 * 1024
RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
CANDIDATE_HASH = re.compile(r"[0-9a-f]{64}")


class ReviewFormatError(KarnError):
    """A review file that breaks its format; the message says where."""


def refuse(where: str, problem: str):
    raise ReviewFormatError(f"{where}: {problem}" if where else problem)


def quoted(value: object) -> str:
    return ascii(value if len(str(value)) <= 60 else str(value)[:60] + "...")


def fields(
    value: object, where: str, required: Collection[str], optional: Collection[str] = ()
) -> dict:
    """*value* as an object holding every required key and no unknown one."""
    if not isinstance(value, dict):
        refuse(where, "must be an object")
    missing = sorted(set(required) - value.keys())
    if missing:
        refuse(where, "missing " + ", ".join(missing))
    unknown = sorted(value.keys() - set(required) - set(optional))
    if unknown:
        refuse(where, "unknown key " + quoted(unknown[0]))
    return value


def text(value: object, where: str, *, limit: int = MAX_TEXT) -> str:
    if not isinstance(value, str) or not value.strip():
        refuse(where, "must be non-empty text")
    if len(value) > limit:
        refuse(where, f"longer than {limit} characters")
    try:
        value.encode()
    except UnicodeEncodeError:
        refuse(where, "is not encodable text")
    return value


def matching(value: object, where: str, pattern: re.Pattern[str]) -> str:
    if not isinstance(value, str) or pattern.fullmatch(value) is None:
        refuse(where, "invalid value " + quoted(value))
    return value


def sha256(value: object, where: str) -> str:
    return matching(value, where, DIGEST)


def one_of(value: object, where: str, allowed: Collection[str]) -> str:
    if not isinstance(value, str) or value not in allowed:
        refuse(where, "must be one of " + ", ".join(sorted(allowed)))
    return value


def boolean(value: object, where: str) -> bool:
    if type(value) is not bool:
        refuse(where, "must be true or false")
    return value


def integer(value: object, where: str, *, minimum: int = 0, maximum: int = 10**9) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        refuse(where, f"must be an integer from {minimum} to {maximum}")
    return value


def rows(
    value: object,
    where: str,
    check: Callable[[Any, str], Any],
    *,
    minimum: int = 0,
    maximum: int | None = None,
) -> list:
    """*value* as a list whose every row *check* returns, each named by its index."""
    if not isinstance(value, list):
        refuse(where, "must be a list")
    if len(value) < minimum:
        refuse(where, f"needs at least {minimum}")
    if maximum is not None and len(value) > maximum:
        refuse(where, f"has more than {maximum}")
    return [check(row, f"{where}[{index}]") for index, row in enumerate(value)]


def sorted_unique(value: list, where: str) -> list:
    if value != sorted(set(value)):
        refuse(where, "must be sorted without repeats")
    return value


def relative_path(value: object, where: str) -> str:
    text(value, where, limit=1024)
    path = PurePosixPath(value)
    if (
        path.is_absolute()
        or "\\" in value
        or any(ord(character) < 32 for character in value)
        or any(part in ("", ".", "..") for part in value.split("/"))
    ):
        refuse(where, "must be a plain relative path")
    return value


def read_document(path: Path, required: Collection[str], optional: Collection[str] = ()) -> dict:
    """The object in *path*, with *required* and ``format_version`` as its keys, and no others
    but the *optional* ones."""
    try:
        value = strict_json(read_regular(path, limit=MAX_FILE_BYTES))
    except KarnError as error:
        raise ReviewFormatError(str(error)) from None
    document = fields(value, "", {"format_version", *required}, optional)
    if type(document["format_version"]) is not int or document["format_version"] != FORMAT_VERSION:
        refuse("format_version", f"must be {FORMAT_VERSION}")
    return document


def write_document(path: Path, document: dict) -> None:
    """Write *document* atomically, one value a line, so a change to it reads as a diff.

    The file stays readable by its owner alone: these are the benchmark's hidden answers.
    """
    _write_atomically(path, _payload(path, document), prefix=".review-")


def write_new_document(path: Path, document: dict) -> None:
    """Write *document* as ``write_document`` does, but never over an existing file, even one
    another writer publishes meanwhile: that is a ``FileExistsError``."""
    payload = _payload(path, document)
    descriptor, temporary = tempfile.mkstemp(prefix=".review-", suffix=".json", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(payload)
        os.link(temporary, path)
    finally:
        with contextlib.suppress(OSError):
            os.unlink(temporary)


def _payload(path: Path, document: dict) -> str:
    """The text of *document*, refused when its own reader would refuse it as too large."""
    canonical(document)
    payload = json.dumps(document, sort_keys=True, indent=2, ensure_ascii=False, allow_nan=False)
    payload += "\n"
    if len(payload.encode()) > MAX_FILE_BYTES:
        refuse("", f"would be larger than {MAX_FILE_BYTES} bytes")
    path.parent.mkdir(parents=True, exist_ok=True)
    return payload
