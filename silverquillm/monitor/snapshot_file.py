"""The Monitor Snapshot: an open dashboard keeps the ``top --json`` document in a file, so a
reader elsewhere sees this host without running anything on it (RUN-MONITORING.md, Command
and scope)."""

from __future__ import annotations

import contextlib
import os
import secrets
import stat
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
        """Why the last attempt failed, the reason then the path; None once one succeeds."""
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
            self.error = f"{reason}: {self.path}"
        else:
            self.error = None
        return self.error


def _replace(path: Path, text: str) -> None:
    """A reader sees the old file or the new one, never part of one. A new file gets 0644
    less the umask; a replaced one keeps the mode it had, so an operator's chmod survives."""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        kept_mode = stat.S_IMODE(path.stat().st_mode)
    except FileNotFoundError:
        kept_mode = None
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
    # The temporary file is never looser than the mode it ends with: a kept mode starts from
    # 0o000 and is set before any content, and a new file takes 0o644 less the umask from the
    # kernel, which is its final mode.
    creation_mode = 0o644 if kept_mode is None else 0o000
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, creation_mode)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            if kept_mode is not None:
                os.fchmod(handle.fileno(), kept_mode)
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temporary)
        raise
