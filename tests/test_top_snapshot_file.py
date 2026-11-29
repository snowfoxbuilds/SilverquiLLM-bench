"""The Monitor Snapshot: an open dashboard keeps the ``top --json`` document in a file
(RUN-MONITORING.md, Command and scope)."""

from __future__ import annotations

import functools
import io
import os
import stat

import pytest

from silverquillm.host_config import HostConfigError, load_host_config
from silverquillm.monitor import snapshot_file
from silverquillm.monitor.headless import snapshot_text
from silverquillm.monitor.snapshot_file import SnapshotWriter
from silverquillm.top import print_snapshot
from silverquillm.top.theme import theme_named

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


def _mode(path):
    return stat.S_IMODE(path.stat().st_mode)


@pytest.fixture
def umask():
    """Sets the process umask for one test and restores it."""
    previous = os.umask(0o022)
    yield os.umask
    os.umask(previous)


def test_a_new_file_is_0644_under_the_default_umask(tmp_path, umask):
    umask(0o022)
    target = tmp_path / "top.json"
    assert SnapshotWriter(target).offer(FakeMonitor().snapshot()) is None
    assert _mode(target) == 0o644


def test_a_new_file_follows_a_stricter_umask(tmp_path, umask):
    umask(0o077)
    target = tmp_path / "top.json"
    assert SnapshotWriter(target).offer(FakeMonitor().snapshot()) is None
    assert _mode(target) == 0o600


def test_a_refresh_keeps_the_mode_the_operator_gave_the_file(tmp_path, umask):
    umask(0o022)
    clock = Clock()
    target = tmp_path / "top.json"
    writer = SnapshotWriter(target, clock=clock)
    writer.offer(FakeMonitor().snapshot())
    target.chmod(0o600)
    clock.now += 10
    assert writer.offer(FakeMonitor().snapshot()) is None
    assert _mode(target) == 0o600
    target.chmod(0o664)
    clock.now += 10
    assert writer.offer(FakeMonitor().snapshot()) is None
    assert _mode(target) == 0o664


def test_the_temporary_file_is_never_looser_than_the_mode_it_ends_with(
    tmp_path, umask, monkeypatch
):
    umask(0o022)
    target = tmp_path / "top.json"
    target.write_text("old\n", encoding="utf-8")
    target.chmod(0o600)
    created: list[int] = []
    real_open = os.open

    def open_then_look(path, flags, mode=0o777, **kwargs):
        descriptor = real_open(path, flags, mode, **kwargs)
        if flags & os.O_EXCL:
            created.append(stat.S_IMODE(os.fstat(descriptor).st_mode))
        return descriptor

    real_fsync = os.fsync
    written: list[int] = []

    def fsync_then_look(descriptor):
        written.append(stat.S_IMODE(os.fstat(descriptor).st_mode))
        real_fsync(descriptor)

    monkeypatch.setattr(snapshot_file.os, "open", open_then_look)
    monkeypatch.setattr(snapshot_file.os, "fsync", fsync_then_look)
    assert SnapshotWriter(target).offer(FakeMonitor().snapshot()) is None
    assert created == [0o000]
    assert written == [0o600]
    assert _mode(target) == 0o600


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
    assert error == f"No space left on device: {target}"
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


def synchronous(test):
    """The pilot tests of ``test_top``, run only where the monitor extra is installed."""

    @functools.wraps(test)
    def run(*args, **kwargs):
        pytest.importorskip("textual")
        from .test_top import synchronous as pilot_test

        return pilot_test(test)(*args, **kwargs)

    return run


async def _settle(app, pilot):
    from .test_top import _settle as settle

    await settle(app, pilot)


def _app(writer):
    pytest.importorskip("textual")  # the monitor extra
    from silverquillm.top.app import build_app

    look, _ = theme_named(None, no_flair=True)
    return build_app(FakeMonitor(), look, interval=60, clock=lambda: NOW, snapshot_writer=writer)


@synchronous
async def test_the_open_dashboard_writes_its_poll_and_shows_no_error_row(tmp_path):
    target = tmp_path / "top.json"
    app = _app(SnapshotWriter(target))
    async with app.run_test(size=(80, 30)) as pilot:
        await _settle(app, pilot)
        assert target.read_text(encoding="utf-8") == snapshot_text(app.snapshot)
        assert app.snapshot_error is None
        assert not app.query_one("#snapshot-error").display


@synchronous
async def test_a_failed_write_shows_in_its_own_row_below_the_top_bar_until_one_succeeds(tmp_path):
    blocked = tmp_path / "file"
    blocked.write_text("", encoding="utf-8")
    target = blocked / "top.json"
    clock = Clock()
    app = _app(SnapshotWriter(target, interval=0, clock=clock))
    async with app.run_test(size=(80, 30)) as pilot:
        await _settle(app, pilot)
        assert app.snapshot_error.endswith(f": {target}")
        row = app.query_one("#snapshot-error")
        topbar = app.query_one("#topbar")
        assert row.display
        assert row.region.y == topbar.region.y + topbar.region.height
        assert row.region.width == 80 and row.region.height >= 1
        shown = str(row.render())
        assert shown.startswith("snapshot write failed: ")
        assert app.snapshot_error in shown
        assert "snapshot write failed" not in str(topbar.render())
        app.action_refresh()
        await _settle(app, pilot)
        assert app.snapshot is not None  # polling carries on

        blocked.unlink()
        app.action_refresh()
        await _settle(app, pilot)
        assert app.snapshot_error is None
        assert not row.display
        assert target.is_file()


@synchronous
async def test_without_the_key_nothing_is_written(tmp_path):
    app = _app(None)
    async with app.run_test(size=(160, 44)) as pilot:
        await _settle(app, pilot)
        assert app.snapshot_error is None
    assert list(tmp_path.iterdir()) == []
