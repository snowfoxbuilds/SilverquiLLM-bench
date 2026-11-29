"""The Monitor Snapshot: an open dashboard keeps the ``top --json`` document in a file, so a
reader elsewhere sees this host without running anything on it (RUN-MONITORING.md, Command
and scope)."""

from __future__ import annotations

import contextlib
import os
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

from .headless import snapshot_text
from .snapshot import MonitorSnapshot

WRITE_INTERVAL_SECONDS = 10.0


class SnapshotWriter:
    """Writes at most one snapshot per interval, each as a whole file or not at all."""

    def __init__(
        self,
        path: Path,
        *,
        interval: float = WRITE_INTERVAL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.path = Path(path)
        self.interval = interval
        self.clock = clock
        self.error: str | None = None
        """Why the last attempt failed; None once one succeeds."""
        self._last_attempt: float | None = None

    def offer(self, snapshot: MonitorSnapshot) -> str | None:
        """Write *snapshot* unless the last attempt was under an interval ago; returns
        ``error``. A failure is reported, never raised, so polling carries on."""
        now = self.clock()
        if self._last_attempt is not None and now - self._last_attempt < self.interval:
            return self.error
        self._last_attempt = now
        try:
            _replace(self.path, snapshot_text(snapshot))
        except Exception as error:  # noqa: BLE001 - a failed write must never cost the poll
            reason = error.strerror if isinstance(error, OSError) and error.strerror else error
            self.error = f"snapshot not written to {self.path}: {reason}"
        else:
            self.error = None
        return self.error


def _replace(path: Path, text: str) -> None:
    """A reader sees the old file or the new one, never part of one."""
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            # mkstemp makes the file private; a snapshot holds no secret and is meant to be read.
            os.fchmod(handle.fileno(), 0o644)
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temporary)
        raise
