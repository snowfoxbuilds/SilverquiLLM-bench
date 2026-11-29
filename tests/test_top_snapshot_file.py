"""The Monitor Snapshot: an open dashboard keeps the ``top --json`` document in a file
(RUN-MONITORING.md, Command and scope)."""

from __future__ import annotations

import io
import os

import pytest

from silverquillm.host_config import HostConfigError, load_host_config
from silverquillm.monitor import snapshot_file
from silverquillm.monitor.headless import snapshot_text
from silverquillm.monitor.snapshot_file import SnapshotWriter
from silverquillm.top import print_snapshot
from silverquillm.top.app import build_app
from silverquillm.top.theme import theme_named

from .test_top import _settle, synchronous
from .top_fixtures import NOW, FakeMonitor


class Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


def test_the_file_holds_exactly_what_top_json_prints(tmp_path, monkeypatch):
    snapshot = FakeMonitor().snapshot()
    target = tmp_path / "status" / "top.json"
    assert SnapshotWriter(target).offer(snapshot) is None

    class Once(FakeMonitor):
        def __init__(self, **kwargs):
            super().__init__()

        def close(self):
            pass

    monkeypatch.setattr("silverquillm.monitor.Monitor", Once)
    printed = io.StringIO()
    assert print_snapshot({}, stdout=printed) == 0
    assert target.read_text(encoding="utf-8") == printed.getvalue() == snapshot_text(snapshot)
    assert oct(target.stat().st_mode & 0o777) == "0o644"


def test_a_second_write_within_the_interval_is_skipped_and_the_next_one_lands(tmp_path):
    clock = Clock()
    target = tmp_path / "top.json"
    writer = SnapshotWriter(target, clock=clock)
    first = FakeMonitor().snapshot()
    writer.offer(first)
    written = target.read_text(encoding="utf-8")

    monitor = FakeMonitor()
    monitor.host_label = "lab-2"
    second = monitor.snapshot()
    clock.now += 9.9
    writer.offer(second)
    assert target.read_text(encoding="utf-8") == written

    clock.now += 0.1
    writer.offer(second)
    assert '"host_label": "lab-2"' in target.read_text(encoding="utf-8")


def test_a_reader_never_sees_a_partial_file(tmp_path, monkeypatch):
    target = tmp_path / "top.json"
    target.write_text("old\n", encoding="utf-8")
    seen: list[str] = []
    real_fsync = os.fsync

    def fsync_then_look(descriptor):
        # Mid-write, the target still holds the whole old document and nothing else.
        seen.append(target.read_text(encoding="utf-8"))
        real_fsync(descriptor)

    monkeypatch.setattr(snapshot_file.os, "fsync", fsync_then_look)
    SnapshotWriter(target).offer(FakeMonitor().snapshot())
    assert seen == ["old\n"]
    assert target.read_text(encoding="utf-8") == snapshot_text(FakeMonitor().snapshot())
    assert [path.name for path in tmp_path.iterdir()] == ["top.json"]


def test_a_failed_write_is_reported_leaves_no_temporary_file_and_clears_on_success(
    tmp_path, monkeypatch
):
    clock = Clock()
    target = tmp_path / "top.json"
    writer = SnapshotWriter(target, clock=clock)

    def full(*args, **kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(snapshot_file.os, "replace", full)
    error = writer.offer(FakeMonitor().snapshot())
    assert error == f"snapshot not written to {target}: No space left on device"
    assert list(tmp_path.iterdir()) == []

    clock.now += 5
    assert writer.offer(FakeMonitor().snapshot()) == error  # throttled: still the same report

    monkeypatch.undo()
    clock.now += 5
    assert writer.offer(FakeMonitor().snapshot()) is None
    assert target.exists()


def test_a_missing_parent_directory_is_created(tmp_path):
    target = tmp_path / "a" / "b" / "top.json"
    assert SnapshotWriter(target).offer(FakeMonitor().snapshot()) is None
    assert target.is_file()


def test_the_key_resolves_like_a_location_and_is_unset_by_default(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    path = tmp_path / "config.toml"
    path.write_text('monitor_snapshot = "status/top.json"\n', encoding="utf-8")
    assert load_host_config(path).monitor_snapshot == tmp_path / "status/top.json"
    path.write_text('monitor_snapshot = "~/status/top.json"\n', encoding="utf-8")
    assert load_host_config(path).monitor_snapshot == tmp_path / "home/status/top.json"
    path.write_text('host_label = "lab-1"\n', encoding="utf-8")
    assert load_host_config(path).monitor_snapshot is None
    path.write_text('monitor_snapshot = ""\n', encoding="utf-8")
    with pytest.raises(HostConfigError, match="monitor_snapshot must be a non-empty path string"):
        load_host_config(path)


def _app(writer):
    look, _ = theme_named(None, no_flair=True)
    return build_app(FakeMonitor(), look, interval=60, clock=lambda: NOW, snapshot_writer=writer)


@synchronous
async def test_the_open_dashboard_writes_its_poll_and_shows_a_failure_in_its_top_bar(tmp_path):
    target = tmp_path / "top.json"
    app = _app(SnapshotWriter(target))
    async with app.run_test(size=(160, 44)) as pilot:
        await _settle(app, pilot)
        assert target.read_text(encoding="utf-8") == snapshot_text(app.snapshot)
        assert app.snapshot_error is None

    blocked = tmp_path / "file"
    blocked.write_text("", encoding="utf-8")
    app = _app(SnapshotWriter(blocked / "top.json"))
    async with app.run_test(size=(160, 44)) as pilot:
        await _settle(app, pilot)
        assert app.snapshot_error.startswith(f"snapshot not written to {blocked / 'top.json'}")
        assert "snapshot not written" in str(app.query_one("#topbar").render())
        app.action_refresh()
        await _settle(app, pilot)
        assert app.snapshot is not None  # polling carries on


@synchronous
async def test_without_the_key_nothing_is_written(tmp_path):
    app = _app(None)
    async with app.run_test(size=(160, 44)) as pilot:
        await _settle(app, pilot)
        assert app.snapshot_error is None
    assert list(tmp_path.iterdir()) == []
