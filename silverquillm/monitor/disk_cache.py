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

import errno
import fcntl
import hashlib
import json
import os
import re
import stat
import sys
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, fields
from datetime import datetime
from decimal import Decimal
from importlib import metadata
from pathlib import Path
from typing import Any

from silverquillm import _code_version as _package
from silverquillm.karn.benchmark import is_benchmark_id

from ._read import count, instant, number, timestamp_ms
from .candidates import CandidateDisplay
from .history import FABLE, WEEKLY, RunSummary, Score, UsageReading
from .history import _decimal as record_decimal
from .live import CANDIDATE_HASH, RUN_ID

FORMAT = 4
CACHE_FILE = "monitor-cache.json"
LOCK_FILE = "monitor-cache.lock"
TEMP_PREFIX = ".monitor-cache-"
MAX_CACHE_BYTES = 128 * 1024 * 1024
MAX_HEADER_BYTES = 4096
STALE_TEMP_SECONDS = 3600

# The distributions whose code the monitor's derivations run, besides the package itself:
# record validation uses jsonschema and its references. Their versions only change when the
# environment is reinstalled; a save checks them again with the package's files.
DEPENDENCIES = (
    "silverquillm-bench",
    "jsonschema",
    "jsonschema-specifications",
    "referencing",
    "rpds-py",
)


def _dependencies() -> str:
    versions = []
    for name in DEPENDENCIES:
        try:
            versions.append(f"{name}={metadata.version(name)}")
        except Exception:  # noqa: BLE001 -- an absent or broken distribution still counts
            versions.append(f"{name}=absent")
    return "\0".join(versions)


def _code_version(package: str | None = None) -> str:
    """The cache format, the Python version, the dependencies' versions and the package's
    files: as the package was when first imported, or ``package`` given (as they are now)."""
    package = package or _package.AT_IMPORT
    text = f"{FORMAT}\0{sys.version}\0{_dependencies()}\0{package}"
    return hashlib.sha256(text.encode()).hexdigest()


CODE_VERSION = _code_version()


def code_version() -> str:
    return CODE_VERSION


def code_changed() -> bool:
    """The package's files or dependencies no longer match the code this process runs."""
    return _code_version(_package.package_digest()) != CODE_VERSION


@dataclass
class Loaded:
    generation: str
    payload: dict


TRANSIENT = "transient"
"""A load that failed for a moment (an I/O error on a regular, single-linked file within
the cap): the file may well be good, so it is never replaced on that account."""
CORRUPT = "corrupt"
"""A load that failed on the file itself: special, linked, oversized, foreign or corrupt."""

UNREADABLE = object()
"""``current_generation`` when the file is there but its header could not be read for a
moment: unlike an absent or foreign file, it may hold a generation that must not be lost."""


class MonitorCache:
    """One state root's cache file and its writer lock."""

    def __init__(self, directory: Path, *, root: Path | None = None):
        self.directory = Path(directory)
        self.root = Path(root) if root is not None else None
        """The state root the cache lives under; never created here, so a mistyped or
        unmounted state root is reported instead of made."""
        self.load_error: str | None = None
        """Why the last ``load`` found no generation it could use; None once one loads."""
        self.write_error: str | None = None
        """Why the last save wrote nothing; None once one writes or adopts."""
        self.load_failure: str | None = None
        """Why the last ``load`` found no usable generation: ``TRANSIENT``, ``CORRUPT`` or
        None (there was none, or it loaded)."""
        self.diagnosed: tuple | None = None
        """The identity (device, inode, change time, size) of the file a ``CORRUPT`` load
        found unusable, taken from the descriptor it read: a writer replaces that file only
        while the file there is still that one."""

    @property
    def error(self) -> str | None:
        """The failure an operator should see: a write that did not happen, else a load."""
        return self.write_error or self.load_error

    @property
    def path(self) -> Path:
        return self.directory / CACHE_FILE

    @property
    def lock_path(self) -> Path:
        return self.directory / LOCK_FILE

    def load(self) -> Loaded | None:
        """The current generation, None when there is none this code can use. A file that is
        there but unusable sets ``error`` until the next save replaces it, and
        ``load_failure`` to ``TRANSIENT`` or ``CORRUPT``."""
        self.load_failure = None
        self.diagnosed = None
        try:
            directory = self._open_directory(create=False)
        except _Linked as linked:
            self.load_error = f"monitor cache unreadable ({linked}), not following it"
            self.load_failure = CORRUPT
            return None
        except (FileNotFoundError, _Missing):
            return None
        except OSError as error:
            self.load_error = f"monitor cache unreadable ({error}), rebuilding"
            self.load_failure = TRANSIENT
            return None
        try:
            try:
                identity, data = _inspect_at(directory, CACHE_FILE, header_only=False)
            except FileNotFoundError:
                return None
            except _Refused as refused:
                self.load_error = f"monitor cache unreadable ({refused}), rebuilding"
                self.load_failure, self.diagnosed = CORRUPT, refused.identity
                return None
            except OSError as error:
                self.load_error = f"monitor cache unreadable ({error}), rebuilding"
                self.load_failure = TRANSIENT
                return None
        finally:
            os.close(directory)
        try:
            first, _, rest = data.partition(b"\n")
            header = _header(_loads(first))
        except Exception:  # noqa: BLE001 -- a corrupt or foreign file is an empty cache
            self.load_error = "monitor cache unreadable (corrupt header), rebuilding"
            self.load_failure, self.diagnosed = CORRUPT, identity
            return None
        if header["version"] != code_version():
            self.load_error = "monitor cache unreadable (written by other code), rebuilding"
            self.load_failure, self.diagnosed = CORRUPT, identity
            return None
        try:
            loaded = Loaded(header["generation"], _decode_payload(_loads(rest)))
        except Exception:  # noqa: BLE001
            self.load_error = "monitor cache unreadable (corrupt payload), rebuilding"
            self.load_failure, self.diagnosed = CORRUPT, identity
            return None
        self.load_error = None  # a generation that loads ends any earlier failure to load one
        return loaded

    def current_generation(self, directory: int | None = None) -> str | None:
        """The generation on disk, from the file's header line alone; None when there is no
        file this code can use (absent, special, linked, oversized, foreign or corrupt),
        ``UNREADABLE`` when one is there but could not be read for a moment."""
        kind, _, generation = self.probe(directory)
        if kind == "unreadable":
            return UNREADABLE
        return generation if kind == "usable" else None

    def probe(self, directory: int | None = None) -> tuple[str, tuple | None, str | None]:
        """What is at the cache path, judged by the same checks a load makes, from the header
        line alone: ``(kind, identity, generation)`` with kind ``absent``, ``usable``,
        ``unusable`` (special, linked, oversized, foreign or corrupt) or ``unreadable`` (it
        could not be read for a moment)."""
        owned = directory is None
        try:
            if owned:
                directory = self._open_directory(create=False)
        except (FileNotFoundError, _Missing):
            return "absent", None, None
        except OSError:
            return "unreadable", None, None
        try:
            identity, line = _inspect_at(directory, CACHE_FILE, header_only=True)
        except FileNotFoundError:
            return "absent", None, None
        except _Refused as refused:
            return "unusable", refused.identity, None
        except OSError:
            return "unreadable", None, None
        finally:
            if owned:
                os.close(directory)
        try:
            header = _header(_loads(line))
        except Exception:  # noqa: BLE001
            return "unusable", identity, None
        if header["version"] != code_version():
            return "unusable", identity, None
        return "usable", identity, header["generation"]

    def save(
        self,
        payload: dict,
        generation: str,
        *,
        expected: str | None,
        force: bool,
        wait: float = 0.0,
        replace: tuple | None = None,
    ) -> str:
        """Write ``payload`` as ``generation`` unless another process holds the lock past
        ``wait`` seconds.

        Without ``force``, a generation other than ``expected`` already on disk wins, and so
        does any file other than the one this writer diagnosed (``replace``, its identity):
        the caller looks again instead (``adopt``). An unusable file is replaced only once
        this writer has diagnosed that very file, and the code version is checked again
        under the lock, so a writer whose code was replaced meanwhile writes nothing. Returns ``written``, ``busy``, ``adopt``,
        ``too_large``, or ``stale_code`` when the package's files no longer match the code
        this process runs. The payload is encoded only once this writer holds the lock and
        knows it will write.
        """
        if code_changed():
            self.write_error = (
                "monitor cache not written: the bench's code changed since this started"
            )
            return "stale_code"
        try:
            directory = self._open_directory(create=True)
        except OSError as error:
            self.write_error = f"monitor cache not written: {error}"
            return "busy"
        try:
            try:
                lock = os.open(
                    LOCK_FILE, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600, dir_fd=directory
                )
            except OSError as error:
                self.write_error = f"monitor cache not written: {error}"
                return "busy"
            try:
                if not _lock(lock, wait):
                    self.write_error = (
                        f"monitor cache not written: {self.lock_path} is held by another writer"
                    )
                    return "busy"
                if code_changed():
                    self.write_error = (
                        "monitor cache not written: the bench's code changed since this started"
                    )
                    return "stale_code"
                if not force:
                    kind, identity, current = self.probe(directory)
                    if kind == "unreadable":
                        # Something is there that could not be read for a moment: it may be
                        # another writer's rebuild, so it is kept and tried again later.
                        self.write_error = (
                            "monitor cache not written: its file could not be read; trying again"
                        )
                        return "busy"
                    if replace is not None:
                        # Only the very file this writer found unusable is replaced; any
                        # other, a repair or a rebuild written meanwhile, is looked at again.
                        if identity != replace:
                            self.write_error = None
                            return "adopt"
                    elif kind == "unusable" or (kind == "usable" and current != expected):
                        self.write_error = None
                        return "adopt"
                header = {"format": FORMAT, "version": code_version(), "generation": generation}
                data = _dumps(header) + b"\n" + _dumps(_encode_payload(payload))
                if len(data) > MAX_CACHE_BYTES:
                    # A file over the cap would never load; every later run would be cold unsaid.
                    self.write_error = (
                        f"monitor cache not written: {len(data) // (1024 * 1024)} MiB exceeds "
                        f"the {MAX_CACHE_BYTES // (1024 * 1024)} MiB cap"
                    )
                    return "too_large"
                _remove_stale_temporaries(directory)
                _replace_at(directory, data)
                # What is on disk is now this writer's own usable file: no failure stands.
                self.write_error = self.load_error = None
                return "written"
            except (OSError, ValueError) as error:
                self.write_error = f"monitor cache not written: {error}"
                return "busy"
            finally:
                os.close(lock)
        finally:
            os.close(directory)

    def _open_directory(self, *, create: bool) -> int:
        """A descriptor for the cache directory, reached without following any link below
        the state root, made owner-only when ``create``, and never made above it: a mistyped
        or unmounted state root is reported, and a linked cache directory is refused, so the
        cache never reads, replaces or removes a file outside its own directory."""
        if self.root is not None:
            try:
                relative = self.directory.relative_to(self.root)
            except ValueError:
                raise _Missing(f"{self.directory} is not under state_root {self.root}") from None
            try:
                current = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
            except FileNotFoundError:
                raise _Missing(f"state_root {self.root} does not exist") from None
            parts = relative.parts
        else:
            parent = self.directory.parent
            try:
                current = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
            except FileNotFoundError:
                raise _Missing(f"{parent} does not exist") from None
            parts = (self.directory.name,)
        try:
            for part in parts:
                try:
                    following = os.open(
                        part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=current
                    )
                except FileNotFoundError:
                    if not create:
                        raise
                    try:
                        os.mkdir(part, 0o700, dir_fd=current)
                    except FileExistsError:
                        pass  # another caller made it meanwhile: open it as it is
                    following = os.open(
                        part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=current
                    )
                except OSError as error:
                    if error.errno in (errno.ELOOP, errno.ENOTDIR) and _is_link(current, part):
                        raise _Linked(f"{part} under the state root is a link") from None
                    raise
                os.close(current)
                current = following
            return current
        except BaseException:
            os.close(current)
            raise


class _Missing(OSError):
    """Where the cache would go does not exist or is a link, and is not this cache's to
    make or follow."""


class _Linked(_Missing):
    """A component between the state root and the cache file is a link."""


def _is_link(directory: int, name: str) -> bool:
    try:
        return stat.S_ISLNK(os.stat(name, dir_fd=directory, follow_symlinks=False).st_mode)
    except OSError:
        return False


class _Changing(OSError):
    """The cache file was replaced while it was inspected: read again later, never condemned."""


class _Refused(OSError):
    """The cache file itself is special, linked or over the cap."""

    def __init__(self, message: str, identity: tuple | None = None):
        super().__init__(message)
        self.identity = identity


def _inspect_at(directory: int, name: str, *, header_only: bool) -> tuple[tuple, bytes]:
    """The identity of the file at ``name`` (device, inode, change time, size) and its header
    line or whole content, after the checks every read of the cache makes: a regular,
    single-linked file within the cap, never followed through a link and opened without
    blocking, so a FIFO or device at the path never hangs a read. A file that fails them
    raises ``_Refused`` carrying its identity."""
    for _attempt in range(2):
        try:
            descriptor = os.open(
                name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory
            )
            break
        except OSError as error:
            if error.errno != errno.ELOOP:
                raise
            # The open saw a link, but another writer may have renamed a regular file over it
            # since: only a link the no-follow stat still sees is diagnosed as one, so a
            # rebuild that won meanwhile is read, never condemned. A vanished entry is absent.
            info = os.stat(name, dir_fd=directory, follow_symlinks=False)
            if stat.S_ISLNK(info.st_mode):
                raise _Refused(f"{name} is a link", _identity(info)) from None
    else:
        raise _Changing(f"{name} changed while it was read")
    try:
        info = os.fstat(descriptor)
        identity = _identity(info)
        if not stat.S_ISREG(info.st_mode):
            raise _Refused(f"{name} is not a regular file", identity)
        if info.st_nlink != 1:
            raise _Refused(f"{name} has another link", identity)
        if info.st_size > MAX_CACHE_BYTES:
            raise _Refused(f"{name} exceeds {MAX_CACHE_BYTES // (1024 * 1024)} MiB", identity)
        if header_only:
            return identity, os.read(descriptor, MAX_HEADER_BYTES).split(b"\n", 1)[0]
        chunks, total = [], 0
        while True:
            chunk = os.read(descriptor, 1 << 20)
            if not chunk:
                return identity, b"".join(chunks)
            total += len(chunk)
            if total > MAX_CACHE_BYTES:
                raise _Refused(f"{name} exceeds {MAX_CACHE_BYTES // (1024 * 1024)} MiB", identity)
            chunks.append(chunk)
    finally:
        os.close(descriptor)


def _identity(info: os.stat_result) -> tuple:
    return (info.st_dev, info.st_ino, info.st_ctime_ns, info.st_size)


def _replace_at(directory: int, data: bytes) -> None:
    temporary = f"{TEMP_PREFIX}{uuid.uuid4().hex}.tmp"
    descriptor = os.open(
        temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory
    )
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, CACHE_FILE, src_dir_fd=directory, dst_dir_fd=directory)
    except BaseException:
        try:
            os.unlink(temporary, dir_fd=directory)
        except OSError:
            pass
        raise


def _remove_stale_temporaries(directory: int) -> None:
    """Temporary files a killed writer left behind; called holding the lock."""
    cutoff = time.time() - STALE_TEMP_SECONDS
    try:
        names = [entry.name for entry in os.scandir(directory)]
    except OSError:
        return
    for name in names:
        if not name.startswith(TEMP_PREFIX):
            continue
        try:
            info = os.stat(name, dir_fd=directory, follow_symlinks=False)
            if stat.S_ISREG(info.st_mode) and info.st_mtime < cutoff:
                os.unlink(name, dir_fd=directory)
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
    for kind, verdict in (("retained", _retained_of), ("published", _published_of)):
        entries = {}
        for item in _list(records.get(kind)):
            try:
                path, key, summary = _sized(item, 3)
                path = _path(path)
                entries[path] = (_key(key), verdict(path, summary))
            except Invalid:
                continue
        decoded["records"][kind] = entries
    for item in _list(value.get("history")):
        try:
            path, key, state, summary = _sized(item, 4)
            path = _path(path)
            decoded["history"][path] = (
                _key(key),
                _optional(_key)(state),
                _summary_of(path, summary),
            )
        except Invalid:
            continue
    return decoded


def _summary_of(path: Path, value: Any) -> RunSummary | None:
    """An entry's summary, which must describe the file or directory the entry is keyed by,
    with identifiers a record could hold: they later name files and directories."""
    if value is None:
        return None
    summary = _summary(value)
    if summary.path != path:
        raise Invalid("summary path")
    if not RUN_ID.fullmatch(summary.run_id) or not CANDIDATE_HASH.fullmatch(summary.candidate_hash):
        raise Invalid("identifiers")
    for linked in (summary.recovery_of, summary.execution_run_id):
        if linked is not None and not RUN_ID.fullmatch(linked):
            raise Invalid("identifiers")
    return summary


def _retained_of(path: Path, value: Any) -> RunSummary | None:
    """A retained record's verdict, keyed by its ``run-record.json``."""
    if path.name != "run-record.json":
        raise Invalid("retained path")
    return _summary_of(path, value)


def _published_of(path: Path, value: Any) -> RunSummary | None:
    """A published record's verdict, keyed by its ``results/<candidate-hash>/<run-id>``
    directory: as the publication reader requires, its identity must be that directory's."""
    summary = _summary_of(path, value)
    if summary is not None and (
        summary.run_id != path.name or summary.candidate_hash != path.parent.name
    ):
        raise Invalid("published identity")
    return summary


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
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:  # a lone surrogate, which no record can hold
        raise Invalid("text") from None
    return value


def _one_of(*allowed: str) -> Callable[[Any], str]:
    def decode(value: Any) -> str:
        if value not in allowed:
            raise Invalid("choice")
        return value

    return decode


def _int(value: Any) -> int:
    if type(value) is not int or abs(value) >= 1 << 64:
        raise Invalid("integer")
    return value


def _bool(value: Any) -> bool:
    if type(value) is not bool:
        raise Invalid("bool")
    return value


def _number(value: Any) -> float:
    """A finite number, as the record path's ``number`` gives it."""
    decoded = number(value)
    if decoded is None:
        raise Invalid("number")
    return decoded


def _count(value: Any) -> int:
    """A count within the record path's bound, as its ``count`` gives it."""
    decoded = count(value)
    if decoded is None:
        raise Invalid("count")
    return decoded


def _path(value: Any) -> Path:
    text = _str(value)
    if not text.startswith("/") or "\0" in text:
        raise Invalid("path")
    return Path(text)


def _benchmark(value: Any) -> str:
    """A benchmark id as the benchmark loader accepts it: one directory name, never a path,
    since the scoring reader builds paths from it."""
    text = _str(value)
    if not is_benchmark_id(text):
        raise Invalid("benchmark")
    return text


def _datetime(value: Any) -> datetime:
    """An aware UTC time from year 2000 on, as the record path's ``instant`` gives it."""
    decoded = instant(value)
    if decoded is None:
        raise Invalid("datetime")
    return decoded


_DECIMAL = re.compile(r"\d{1,40}(\.\d{1,40})?(E[+-]?\d{1,3})?")


def _decimal(value: Any) -> Decimal:
    """A dollar amount within the record path's bounds, as its ``_decimal`` gives it."""
    text = _str(value)
    if not _DECIMAL.fullmatch(text):
        raise Invalid("decimal")
    decoded = record_decimal(text)
    if decoded is None:
        raise Invalid("decimal")
    return decoded


def _texts(value: Any) -> list[str]:
    if not isinstance(value, list) or len(value) > 4096:
        raise Invalid("texts")
    return [_str(item) for item in value]


def _failing_tests(value: Any) -> dict[str, dict[str, list[str]]]:
    if not isinstance(value, dict) or len(value) > 4096:
        raise Invalid("failing tests")
    decoded = {}
    for card, kinds in value.items():
        if not isinstance(kinds, dict) or len(kinds) > 8:
            raise Invalid("failing tests")
        decoded[_str(card)] = {_str(kind): _texts(tests) for kind, tests in kinds.items()}
    return decoded


_AVAILABLE_NET_CARD: dict[str, Callable[[Any], Any]] = {
    "available": lambda value: value if value is True else _fail("net card"),
    "score": _number,
    "cards_implemented": _texts,
    "cards_fixed": _texts,
    "cards_broken": _texts,
    "implemented": _count,
    "fixed": _count,
    "broken": _count,
    "denominator": _count,
    "targets": _texts,
    "host_cards": _texts,
    "failing_tests": _failing_tests,
    "dependency_tests_left_out": _texts,
    "scoring_data_digest": _str,
}


def _fail(what: str) -> Any:
    raise Invalid(what)


def _net_card(value: Any) -> dict:
    """A Net Card Score exactly as ``derive`` returns it: available with every count, or
    unavailable with its reason (and the scoring data's digest when it had data)."""
    if not isinstance(value, dict):
        raise Invalid("net card")
    if value.get("available") is True:
        decoded = _decoded_fields(value, _AVAILABLE_NET_CARD)
        if decoded["denominator"] == 0:
            raise Invalid("net card")
        return decoded
    if value.get("available") is not False or not {"available", "reason"} <= set(value):
        raise Invalid("net card")
    if not set(value) <= {"available", "reason", "scoring_data_digest"}:
        raise Invalid("net card")
    return {name: (item if name == "available" else _str(item)) for name, item in value.items()}


def _encode_datetime(value: datetime | None) -> str | None:
    return None if value is None else value.isoformat()


def _score(value: Any) -> Score:
    evaluated, pass_rate, passed, total = _sized(value, 4)
    return Score(
        _bool(evaluated),
        _optional(_number)(pass_rate),
        _optional(_count)(passed),
        _optional(_count)(total),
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
        if timestamp_ms(timestamp) is None:
            raise Invalid("timestamp")
        costs.append((timestamp, _decimal(usd)))
    return tuple(costs)


def _decoded_fields(value: Any, decoders: dict[str, Callable[[Any], Any]]) -> dict:
    if not isinstance(value, dict) or set(value) != set(decoders):
        raise Invalid("fields")
    return {name: decode(value[name]) for name, decode in decoders.items()}


_USAGE_FIELDS: dict[str, Callable[[Any], Any]] = {
    "provider": _one_of("claude", "codex"),
    "utilization_percent": _number,
    "window_minutes": _count,
    "resets_at": _datetime,
    "observed_at": _optional(_datetime),
    "bound": _optional(_datetime),
    "window": _one_of(WEEKLY, FABLE),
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
    "benchmark": _optional(lambda value: _benchmark(value)),
    "run_date": _optional(_datetime),
    "status": _optional(_str),
    "started_at": _optional(_datetime),
    "stopped_at": _optional(_datetime),
    "budget_seconds": _optional(_count),
    "scores": _scores,
    "cost": _optional(_decimal),
    "cost_complete": _bool,
    "cost_completeness": _optional(_str),
    "cost_source": _one_of("reported", "estimated"),
    "unpriced_requests": _count,
    "agent_turns": _optional(_count),
    "total_tokens": _optional(_count),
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
    "net_card": _optional(_net_card),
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
