"""The Monitor Cache: what the poll derived from files, kept between invocations (#259).

A cold ``top --json`` otherwise parses, validates and grades every record again. The cache
is one file per state root, replaced whole: a reader keeps the generation it opened, and a
rebuild swaps a new one in (RUN-MONITORING.md, Command and scope).

Entries stay keyed by their files' state, exactly as in memory, so a loaded entry is used
only where its file is unchanged. The whole file is keyed by the code that derived it: every
file of the ``silverquillm`` package, the versions of the libraries the derivations use, and
the Python version, taken when this module is imported.

The file is plain JSON, decoded field by field into the cache's own types: it can name no
code, and a value of the wrong type or shape drops its entry instead of reaching the monitor.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import stat
import sys
import tempfile
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, fields
from datetime import datetime
from decimal import Decimal, InvalidOperation
from importlib import metadata
from pathlib import Path
from typing import Any

from silverquillm.karn.definition import read_regular

from .candidates import CandidateDisplay
from .history import RunSummary, Score, UsageReading

FORMAT = 2
CACHE_FILE = "monitor-cache.json"
LOCK_FILE = "monitor-cache.lock"
TEMP_PREFIX = ".monitor-cache-"
MAX_CACHE_BYTES = 512 * 1024 * 1024
MAX_HEADER_BYTES = 4096
STALE_TEMP_SECONDS = 3600

# The distributions whose code the monitor's derivations run, besides the package itself:
# record validation uses jsonschema and its references.
DEPENDENCIES = (
    "silverquillm-bench",
    "jsonschema",
    "jsonschema-specifications",
    "referencing",
    "rpds-py",
)

PACKAGE_ROOT = Path(__file__).resolve().parent.parent


def _code_version() -> str:
    """Every file of the package (sources, schemas, package data), the dependencies'
    versions, the cache format and the Python version. A file that cannot be read counts by
    its path and the error, so the version is always defined."""
    digest = hashlib.sha256(f"{FORMAT}\0{sys.version}\0".encode())
    for name in DEPENDENCIES:
        try:
            version = metadata.version(name)
        except Exception:  # noqa: BLE001 -- an absent or broken distribution still counts
            version = "absent"
        digest.update(f"{name}={version}\0".encode())
    for directory, subdirectories, names in os.walk(PACKAGE_ROOT, followlinks=False):
        subdirectories[:] = sorted(d for d in subdirectories if d != "__pycache__")
        for name in sorted(names):
            if name.endswith((".pyc", ".pyo")):
                continue
            path = Path(directory) / name
            digest.update(str(path.relative_to(PACKAGE_ROOT)).encode() + b"\0")
            try:
                info = os.lstat(path)
                if stat.S_ISLNK(info.st_mode):
                    content = b"link:" + os.readlink(path).encode()
                elif stat.S_ISREG(info.st_mode):
                    content = path.read_bytes()
                else:
                    content = b"special"
            except OSError as error:
                content = b"unreadable:" + type(error).__name__.encode()
            digest.update(hashlib.sha256(content).digest())
    return digest.hexdigest()


# Taken at import, before this process derives anything, so results derived by this code
# are never stamped with the version a later checkout update gives the files.
CODE_VERSION = _code_version()


def code_version() -> str:
    return CODE_VERSION


@dataclass
class Loaded:
    generation: str
    payload: dict


class MonitorCache:
    """One state root's cache file and its writer lock."""

    def __init__(self, directory: Path):
        self.directory = Path(directory)
        self.error: str | None = None
        """Why the last save failed, None when it did not."""

    @property
    def path(self) -> Path:
        return self.directory / CACHE_FILE

    @property
    def lock_path(self) -> Path:
        return self.directory / LOCK_FILE

    def load(self) -> Loaded | None:
        """The current generation, None when there is none this code can use."""
        # Only a regular file, never followed through a link, opened without blocking: a
        # FIFO, device or link at the path is an empty cache, never a hang.
        try:
            data = read_regular(self.path, limit=MAX_CACHE_BYTES)
        except Exception:  # noqa: BLE001 -- missing, special, oversized or unreadable
            return None
        try:
            first, _, rest = data.partition(b"\n")
            header = _header(_loads(first))
            if header["version"] != code_version():
                return None
            return Loaded(header["generation"], _decode_payload(_loads(rest)))
        except Exception:  # noqa: BLE001 -- a corrupt or foreign file is an empty cache
            return None

    def current_generation(self) -> str | None:
        """The generation on disk, from the file's header line alone."""
        try:
            descriptor = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError:
            return None
        try:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                return None
            line = os.read(descriptor, MAX_HEADER_BYTES).split(b"\n", 1)[0]
        except OSError:
            return None
        finally:
            os.close(descriptor)
        try:
            header = _header(_loads(line))
        except Exception:  # noqa: BLE001
            return None
        return header["generation"] if header["version"] == code_version() else None

    def save(
        self,
        payload: dict,
        generation: str,
        *,
        expected: str | None,
        force: bool,
        wait: float = 0.0,
    ) -> str:
        """Write ``payload`` as ``generation`` unless another process holds the lock past
        ``wait`` seconds.

        Without ``force``, a generation other than ``expected`` already on disk wins: the
        caller adopts it instead (``adopt``). Returns ``written``, ``busy``, ``adopt``, or
        ``stale_code`` when the package's files no longer match the code this process runs.
        """
        if _code_version() != code_version():
            self.error = "monitor cache not written: the bench's code changed since this started"
            return "stale_code"
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            lock = os.open(self.lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        except OSError as error:
            self.error = f"monitor cache not written: {error}"
            return "busy"
        try:
            if not _lock(lock, wait):
                self.error = (
                    f"monitor cache not written: {self.lock_path} is held by another writer"
                )
                return "busy"
            if not force and self.current_generation() not in (None, expected):
                return "adopt"
            self._remove_stale_temporaries()
            header = {"format": FORMAT, "version": code_version(), "generation": generation}
            self._replace(_dumps(header) + b"\n" + _dumps(_encode_payload(payload)))
            self.error = None
            return "written"
        except (OSError, ValueError) as error:
            self.error = f"monitor cache not written: {error}"
            return "busy"
        finally:
            os.close(lock)

    def _replace(self, data: bytes) -> None:
        fd, temporary = tempfile.mkstemp(prefix=TEMP_PREFIX, dir=self.directory)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
        except BaseException:
            try:
                os.unlink(temporary)
            except OSError:
                pass
            raise

    def _remove_stale_temporaries(self) -> None:
        """Temporary files a killed writer left behind; called holding the lock."""
        cutoff = time.time() - STALE_TEMP_SECONDS
        try:
            entries = list(os.scandir(self.directory))
        except OSError:
            return
        for entry in entries:
            if not entry.name.startswith(TEMP_PREFIX):
                continue
            try:
                info = entry.stat(follow_symlinks=False)
                if stat.S_ISREG(info.st_mode) and info.st_mtime < cutoff:
                    os.unlink(entry.path)
            except OSError:
                continue


def _lock(fd: int, wait: float) -> bool:
    deadline = time.monotonic() + wait
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.05)


def new_generation() -> str:
    return uuid.uuid4().hex


# The file: a header line, then the payload, each one JSON document.


class Invalid(ValueError):
    """A value of the wrong type or shape; its entry is left out."""


# Bounded so a long digit string cannot make decoding slow.
_MAX_DIGITS = 24


def _parse_int(text: str) -> int:
    if len(text) > _MAX_DIGITS:
        raise Invalid("integer too long")
    return int(text)


def _parse_float(text: str) -> float:
    if len(text) > 2 * _MAX_DIGITS:
        raise Invalid("number too long")
    return float(text)


def _loads(data: bytes) -> Any:
    return json.loads(data, parse_int=_parse_int, parse_float=_parse_float)


def _dumps(value: Any) -> bytes:
    return json.dumps(value, separators=(",", ":")).encode()


def _header(value: Any) -> dict:
    if (
        not isinstance(value, dict)
        or value.get("format") != FORMAT
        or not isinstance(value.get("version"), str)
        or not isinstance(value.get("generation"), str)
        or len(value["generation"]) > 64
    ):
        raise Invalid("header")
    return value


def _encode_payload(payload: dict) -> dict:
    records = payload.get("records") or {}
    return {
        "records": {
            kind: [
                [str(path), key, _encode_summary(summary)]
                for path, (key, summary) in (records.get(kind) or {}).items()
            ]
            for kind in ("retained", "published")
        },
        "history": [
            [str(path), key, state, _encode_summary(summary)]
            for path, (key, state, summary) in (payload.get("history") or {}).items()
        ],
    }


def _decode_payload(value: Any) -> dict:
    """The payload's entries that decode; an entry that does not is left out."""
    if not isinstance(value, dict):
        raise Invalid("payload")
    records = value.get("records")
    records = records if isinstance(records, dict) else {}
    decoded: dict = {"records": {}, "history": {}}
    for kind in ("retained", "published"):
        entries = {}
        for item in _list(records.get(kind)):
            try:
                path, key, summary = _sized(item, 3)
                entries[_path(path)] = (_key(key), _optional(_summary)(summary))
            except Invalid:
                continue
        decoded["records"][kind] = entries
    for item in _list(value.get("history")):
        try:
            path, key, state, summary = _sized(item, 4)
            decoded["history"][_path(path)] = (
                _key(key),
                _optional(_key)(state),
                _optional(_summary)(summary),
            )
        except Invalid:
            continue
    return decoded


def _list(value: Any) -> list:
    return value if isinstance(value, list) else []


def _sized(value: Any, size: int) -> list:
    if not isinstance(value, list) or len(value) != size:
        raise Invalid("entry")
    return value


def _key(value: Any, depth: int = 0) -> tuple:
    """A file-state key: nested tuples of integers and None, a few levels deep."""
    if depth > 3 or not isinstance(value, list) or len(value) > 32:
        raise Invalid("key")
    return tuple(
        None if item is None else (_key(item, depth + 1) if isinstance(item, list) else _int(item))
        for item in value
    )


def _optional(decode: Callable[[Any], Any]) -> Callable[[Any], Any]:
    return lambda value: None if value is None else decode(value)


_MAX_TEXT = 1 << 16


def _str(value: Any) -> str:
    if not isinstance(value, str) or len(value) > _MAX_TEXT:
        raise Invalid("text")
    return value


def _int(value: Any) -> int:
    if type(value) is not int or abs(value) >= 1 << 64:
        raise Invalid("integer")
    return value


def _bool(value: Any) -> bool:
    if type(value) is not bool:
        raise Invalid("bool")
    return value


def _number(value: Any) -> float | int:
    if type(value) not in (int, float):
        raise Invalid("number")
    return value


def _path(value: Any) -> Path:
    text = _str(value)
    if not text.startswith("/") or "\0" in text:
        raise Invalid("path")
    return Path(text)


def _datetime(value: Any) -> datetime:
    text = _str(value)
    if len(text) > 40:
        raise Invalid("datetime")
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        raise Invalid("datetime") from None


_DECIMAL = re.compile(r"-?\d{1,40}(\.\d{1,40})?(E[+-]?\d{1,3})?")


def _decimal(value: Any) -> Decimal:
    text = _str(value)
    if not _DECIMAL.fullmatch(text):
        raise Invalid("decimal")
    try:
        return Decimal(text)
    except InvalidOperation:
        raise Invalid("decimal") from None


def _json(value: Any, depth: int = 0) -> Any:
    """A JSON value as the Net Card Score derivation returns it, a few levels deep."""
    if depth > 8:
        raise Invalid("json")
    if isinstance(value, dict):
        return {_str(key): _json(item, depth + 1) for key, item in value.items()}
    if isinstance(value, list):
        return [_json(item, depth + 1) for item in value]
    if value is None or type(value) in (bool, int, float, str):
        return value
    raise Invalid("json")


def _mapping(value: Any) -> dict:
    if not isinstance(value, dict):
        raise Invalid("mapping")
    return _json(value)


def _encode_datetime(value: datetime | None) -> str | None:
    return None if value is None else value.isoformat()


def _score(value: Any) -> Score:
    evaluated, pass_rate, passed, total = _sized(value, 4)
    return Score(
        _bool(evaluated),
        _optional(_number)(pass_rate),
        _optional(_int)(passed),
        _optional(_int)(total),
    )


def _scores(value: Any) -> dict[str, Score]:
    if not isinstance(value, dict) or len(value) > 64:
        raise Invalid("scores")
    return {_str(name): _score(score) for name, score in value.items()}


def _request_costs(value: Any) -> tuple[tuple[int, Decimal], ...]:
    if not isinstance(value, list):
        raise Invalid("request costs")
    costs = []
    for item in value:
        timestamp, usd = _sized(item, 2)
        costs.append((_int(timestamp), _decimal(usd)))
    return tuple(costs)


def _decoded_fields(value: Any, decoders: dict[str, Callable[[Any], Any]]) -> dict:
    if not isinstance(value, dict) or set(value) != set(decoders):
        raise Invalid("fields")
    return {name: decode(value[name]) for name, decode in decoders.items()}


_USAGE_FIELDS: dict[str, Callable[[Any], Any]] = {
    "provider": _str,
    "utilization_percent": _number,
    "window_minutes": _int,
    "resets_at": _datetime,
    "observed_at": _optional(_datetime),
    "bound": _optional(_datetime),
    "window": _str,
}


def _usage(value: Any) -> UsageReading:
    return UsageReading(**_decoded_fields(value, _USAGE_FIELDS))


def _encode_usage(reading: UsageReading | None) -> dict | None:
    if reading is None:
        return None
    return {
        "provider": reading.provider,
        "utilization_percent": reading.utilization_percent,
        "window_minutes": reading.window_minutes,
        "resets_at": _encode_datetime(reading.resets_at),
        "observed_at": _encode_datetime(reading.observed_at),
        "bound": _encode_datetime(reading.bound),
        "window": reading.window,
    }


_CANDIDATE_FIELDS: dict[str, Callable[[Any], Any]] = {
    "name": _str,
    "model": _str,
    "effort": _str,
    "hash8": _optional(_str),
    "recipe_revision": _optional(_str),
}


def _candidate(value: Any) -> CandidateDisplay:
    return CandidateDisplay(**_decoded_fields(value, _CANDIDATE_FIELDS))


_SUMMARY_FIELDS: dict[str, Callable[[Any], Any]] = {
    "run_id": _str,
    "candidate_hash": _str,
    "schema_version": _optional(_int),
    "benchmark": _optional(_str),
    "run_date": _optional(_datetime),
    "status": _optional(_str),
    "started_at": _optional(_datetime),
    "stopped_at": _optional(_datetime),
    "budget_seconds": _optional(_int),
    "scores": _scores,
    "cost": _optional(_decimal),
    "cost_complete": _bool,
    "cost_completeness": _optional(_str),
    "cost_source": _str,
    "unpriced_requests": _int,
    "agent_turns": _optional(_int),
    "total_tokens": _optional(_int),
    "login_profile": _optional(_str),
    "host_label": _optional(_str),
    "candidate": _candidate,
    "request_costs": _request_costs,
    "usage_reading": _optional(_usage),
    "path": _path,
    "workspace_stopped": _optional(_bool),
    "recovery_of": _optional(_str),
    "execution_run_id": _optional(_str),
    "excluded": _optional(_str),
    "net_card": _optional(_mapping),
    "fable_usage_reading": _optional(_usage),
}


def _summary(value: Any) -> RunSummary:
    return RunSummary(**_decoded_fields(value, _SUMMARY_FIELDS))


def _encode_summary(summary: RunSummary | None) -> dict | None:
    if summary is None:
        return None
    candidate = summary.candidate
    return {
        "run_id": summary.run_id,
        "candidate_hash": summary.candidate_hash,
        "schema_version": summary.schema_version,
        "benchmark": summary.benchmark,
        "run_date": _encode_datetime(summary.run_date),
        "status": summary.status,
        "started_at": _encode_datetime(summary.started_at),
        "stopped_at": _encode_datetime(summary.stopped_at),
        "budget_seconds": summary.budget_seconds,
        "scores": {
            name: [score.evaluated, score.pass_rate, score.passed, score.total]
            for name, score in summary.scores.items()
        },
        "cost": None if summary.cost is None else str(summary.cost),
        "cost_complete": summary.cost_complete,
        "cost_completeness": summary.cost_completeness,
        "cost_source": summary.cost_source,
        "unpriced_requests": summary.unpriced_requests,
        "agent_turns": summary.agent_turns,
        "total_tokens": summary.total_tokens,
        "login_profile": summary.login_profile,
        "host_label": summary.host_label,
        "candidate": {
            "name": candidate.name,
            "model": candidate.model,
            "effort": candidate.effort,
            "hash8": candidate.hash8,
            "recipe_revision": candidate.recipe_revision,
        },
        "request_costs": [[timestamp, str(usd)] for timestamp, usd in summary.request_costs],
        "usage_reading": _encode_usage(summary.usage_reading),
        "path": str(summary.path),
        "workspace_stopped": summary.workspace_stopped,
        "recovery_of": summary.recovery_of,
        "execution_run_id": summary.execution_run_id,
        "excluded": summary.excluded,
        "net_card": summary.net_card,
        "fable_usage_reading": _encode_usage(summary.fable_usage_reading),
    }


def _check_coverage() -> None:
    # A field added to a cached type without a decoder would make every entry undecodable.
    for cls, decoders in (
        (RunSummary, _SUMMARY_FIELDS),
        (UsageReading, _USAGE_FIELDS),
        (CandidateDisplay, _CANDIDATE_FIELDS),
    ):
        names = {field.name for field in fields(cls)}
        if names != set(decoders):
            raise AssertionError(f"Monitor Cache misses {cls.__name__} {names ^ set(decoders)}")
    if [field.name for field in fields(Score)] != ["evaluated", "pass_rate", "passed", "total"]:
        raise AssertionError("Monitor Cache misses a Score field")


_check_coverage()
