"""``silverquillm top``: the read-only terminal monitor (RUN-MONITORING.md).

Textual is the optional ``monitor`` extra, so nothing here imports it until the app starts.
"""

from __future__ import annotations

import importlib.util
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import TextIO

INSTALL_HINT = "silverquillm top needs the monitor extra: pip install 'silverquillm-bench[monitor]'"
NO_TERMINAL = (
    "silverquillm top needs a terminal; for one machine-readable snapshot use"
    " `silverquillm top --json`"
)


def textual_available() -> bool:
    return importlib.util.find_spec("textual") is not None


def _driver():
    """Cell-coordinate mouse reporting on POSIX terminals (see ``terminal``)."""
    if sys.platform == "win32":
        return None
    from .terminal import CellMouseDriver

    return CellMouseDriver


def launch(
    given: Mapping[str, Path | None],
    *,
    interval: float = 2.0,
    no_flair: bool = False,
    mouse: bool = True,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    """Run the monitor until the operator quits; returns the process exit status."""
    stdin, stdout, stderr = stdin or sys.stdin, stdout or sys.stdout, stderr or sys.stderr
    if not (stdin.isatty() and stdout.isatty()):
        print(NO_TERMINAL, file=stderr)
        return 1
    if not textual_available():
        print(INSTALL_HINT, file=stderr)
        return 1
    from silverquillm.monitor import Monitor
    from silverquillm.monitor.snapshot_file import SnapshotWriter

    from .app import build_app
    from .theme import theme_named

    # Opening the dashboard rebuilds the Monitor Cache, so no stale entry outlives a restart.
    monitor = Monitor(
        given={key: value for key, value in given.items() if value is not None},
        persist_cache=True,
        rebuild_cache=True,
    )
    app = None
    try:
        look, notice = theme_named(monitor.config.theme, no_flair=no_flair)
        target = monitor.config.monitor_snapshot
        app = build_app(
            monitor,
            look,
            interval=interval,
            notice=notice,
            driver_class=_driver(),
            snapshot_writer=SnapshotWriter(target) if target is not None else None,
        )
        app.run(mouse=mouse)
    finally:
        # The app closes the monitor once its last worker is done, never under one.
        if app is None:
            monitor.close()
        else:
            app.release_monitor()
    return 0


def print_snapshot(
    given: Mapping[str, Path | None],
    *,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
    rebuild_cache: bool = False,
    **monitor_options,
) -> int:
    """Write one snapshot of what the monitor shows as JSON; needs no terminal or extra.

    It reads and updates the Monitor Cache; ``rebuild_cache`` starts from nothing and
    replaces the cache's generation instead, and fails (1) when it could not write it."""
    from silverquillm.monitor import Monitor
    from silverquillm.monitor.headless import snapshot_text

    stdout = stdout or sys.stdout
    monitor = Monitor(
        given={key: value for key, value in given.items() if value is not None},
        **{
            "follow_output": False,
            "sample_usage": True,
            "persist_cache": True,
            "rebuild_cache": rebuild_cache,
            "cache_wait": 5.0,
            **monitor_options,
        },
    )
    try:
        text = snapshot_text(monitor.snapshot())
        rebuild_failed = getattr(monitor, "cache_rebuild_pending", False)
        cache_error = getattr(monitor, "cache_error", None)
    finally:
        monitor.close()
    stdout.write(text)
    if rebuild_failed:
        (stderr or sys.stderr).write(f"{cache_error or 'monitor cache rebuild not written'}\n")
        return 1
    return 0
