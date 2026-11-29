"""The Monitor Cache: what the poll derived from files, kept between invocations (#259).

A cold ``top --json`` otherwise parses, validates and grades every record again. The cache
is one file per state root, replaced whole: a reader keeps the generation it opened, and a
rebuild swaps a new one in (RUN-MONITORING.md, Command and scope).

Entries stay keyed by their files' state, exactly as in memory, so a loaded entry is used
only where its file is unchanged. The whole file is keyed by the code that derived it: any
change to the ``silverquillm`` package's sources, or to the Python that pickled it, leaves
an old file unread.
"""

from __future__ import annotations

import datetime as _datetime
import decimal
import fcntl
import hashlib
import io
import os
import pathlib
import pickle
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Any

from .candidates import CandidateDisplay
from .history import RunSummary, Score, UsageReading

FORMAT = 1
CACHE_FILE = "monitor-cache.pickle"
LOCK_FILE = "monitor-cache.lock"
MAX_CACHE_BYTES = 1024 * 1024 * 1024

# The only classes a cache file may name: the summaries' own types and the values they hold.
# Anything else, as in a file written by someone else, makes the file unreadable.
_ALLOWED = {
    (cls.__module__, cls.__qualname__): cls
    for cls in (
        RunSummary,
        Score,
        UsageReading,
        CandidateDisplay,
        decimal.Decimal,
        _datetime.datetime,
        _datetime.timezone,
        _datetime.timedelta,
        type(pathlib.PurePosixPath()),
        type(pathlib.Path()),
    )
}


class _Unpickler(pickle.Unpickler):
    def find_class(self, module: str, name: str) -> Any:
        try:
            return _ALLOWED[(module, name)]
        except KeyError:
            raise pickle.UnpicklingError(f"{module}.{name} is not a cache value") from None


@cache
def code_version() -> str:
    """The bench's code as far as the cache is concerned: every source file of the package,
    the cache format and the Python version."""
    root = Path(__file__).resolve().parent.parent
    digest = hashlib.sha256(f"{FORMAT}\0{sys.version}\0".encode())
    for path in sorted(root.rglob("*.py")):
        digest.update(str(path.relative_to(root)).encode() + b"\0")
        digest.update(path.read_bytes() + b"\0")
    return digest.hexdigest()


@dataclass
class Loaded:
    generation: str
    payload: dict


class MonitorCache:
    """One state root's cache file and its writer lock."""

    def __init__(self, directory: Path):
        self.directory = Path(directory)
        self.error: str | None = None
        """Why the last load or save failed, None when it did not."""

    @property
    def path(self) -> Path:
        return self.directory / CACHE_FILE

    def load(self) -> Loaded | None:
        """The current generation, None when there is none this code can use."""
        try:
            with open(self.path, "rb") as handle:
                data = handle.read(MAX_CACHE_BYTES + 1)
        except FileNotFoundError:
            return None
        except OSError as error:
            self.error = f"monitor cache unreadable: {error}"
            return None
        if len(data) > MAX_CACHE_BYTES:
            return None
        try:
            document = _Unpickler(io.BytesIO(data)).load()
        except Exception:  # noqa: BLE001 -- a corrupt or foreign file is an empty cache
            return None
        if (
            not isinstance(document, dict)
            or document.get("version") != code_version()
            or not isinstance(document.get("generation"), str)
            or not isinstance(document.get("payload"), dict)
        ):
            return None
        return Loaded(document["generation"], document["payload"])

    def current_generation(self) -> str | None:
        loaded = self.load()
        return loaded.generation if loaded is not None else None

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
        caller adopts it instead (``adopt``). Returns ``written``, ``busy`` or ``adopt``.
        """
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            lock = os.open(self.directory / LOCK_FILE, os.O_RDWR | os.O_CREAT, 0o600)
        except OSError as error:
            self.error = f"monitor cache not written: {error}"
            return "busy"
        try:
            if not _lock(lock, wait):
                return "busy"
            if not force and self.current_generation() not in (None, expected):
                return "adopt"
            document = {"version": code_version(), "generation": generation, "payload": payload}
            self._replace(pickle.dumps(document, protocol=pickle.HIGHEST_PROTOCOL))
            self.error = None
            return "written"
        except OSError as error:
            self.error = f"monitor cache not written: {error}"
            return "busy"
        finally:
            os.close(lock)

    def _replace(self, data: bytes) -> None:
        fd, temporary = tempfile.mkstemp(prefix=".monitor-cache-", dir=self.directory)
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
