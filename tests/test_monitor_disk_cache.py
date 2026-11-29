"""The Monitor Cache (#259): a cold monitor reuses what an earlier one derived, and only that.

Every entry stays keyed by its files' state, the cache by the code that wrote it, and
nothing the moment decides, such as a weekly percentage, is ever kept.
"""

from __future__ import annotations

import fcntl
import json
import os
import time
from datetime import timedelta
from pathlib import Path

import pytest

from silverquillm.monitor import Monitor, disk_cache, history, live
from silverquillm.monitor.disk_cache import CACHE_FILE, LOCK_FILE, MonitorCache
from silverquillm.net_card_score import SCORING_FILES

from .test_monitor import publish
from .test_monitor_records import Host, at, claude_usage
from .test_top import _app, _settle, synchronous
from .top_fixtures import FakeMonitor


def _monitor(host: Host, cache: Path, **options) -> Monitor:
    return Monitor(
        given={"runs_dir": host.runs, "results_repo": host.repo, "state_root": host.state},
        environ=host.environ,
        docker=lambda: (list(host.containers), None),
        proc_locks=host.locks,
        clock=lambda: host.now,
        follow_output=False,
        persist_cache=True,
        cache_dir=cache,
        **options,
    )


def _snapshot(host: Host, cache: Path, **options):
    monitor = _monitor(host, cache, **options)
    try:
        return monitor, monitor.snapshot()
    finally:
        monitor.close()


@pytest.fixture
def reads(monkeypatch):
    """Every record document the monitor parses, by path."""
    seen: list[Path] = []
    for module in (history, live):
        original = module.read_json

        def counting(path, *args, _original=original, **kwargs):
            seen.append(Path(path))
            return _original(path, *args, **kwargs)

        monkeypatch.setattr(module, "read_json", counting)
    return seen


def _record_reads(seen: list[Path]) -> list[Path]:
    return [path for path in seen if path.name in ("manifest.json", "scores.json")]


def test_a_cold_monitor_reads_no_unchanged_record_again(tmp_path, reads):
    host, cache = Host(tmp_path), tmp_path / "cache"
    publish(host.repo, "r1", requests=[at(60, "5")])
    publish(host.repo, "r2", requests=[at(90, "7")])
    _, first = _snapshot(host, cache)
    assert _record_reads(reads)
    assert (cache / CACHE_FILE).is_file()
    reads.clear()
    monitor, second = _snapshot(host, cache)
    assert _record_reads(reads) == []
    assert second.counts == first.counts
    assert second.profiles == first.profiles
    assert [run.run_id for run in monitor.history()] == ["r2", "r1"]


def test_a_changed_record_is_read_again_and_the_rest_are_not(tmp_path, reads):
    host, cache = Host(tmp_path), tmp_path / "cache"
    publish(host.repo, "r1")
    changed = publish(host.repo, "r2")
    _snapshot(host, cache)
    reads.clear()
    manifest = changed / "manifest.json"
    stat = manifest.stat()
    os.utime(manifest, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))
    _snapshot(host, cache)
    assert {path.parent.name for path in _record_reads(reads)} == {"r2"}


def test_a_cache_from_other_code_is_never_read(tmp_path, reads, monkeypatch):
    host, cache = Host(tmp_path), tmp_path / "cache"
    publish(host.repo, "r1")
    _snapshot(host, cache)
    monkeypatch.setattr(disk_cache, "code_version", lambda: "other code")
    assert MonitorCache(cache).load() is None
    reads.clear()
    _snapshot(host, cache)
    assert _record_reads(reads)


def _header(version: str | None = None) -> bytes:
    version = disk_cache.code_version() if version is None else version
    return json.dumps({"format": disk_cache.FORMAT, "version": version, "generation": "g"}).encode()


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"not json",
        _header("x") + b"\n{}",
        _header() + b"\n[]",
        # A pickle, as an earlier format wrote, is never unpickled.
        b"\x80\x05\x95\x00\x00\x00\x00\x00\x00\x00\x00}\x94.",
    ],
)
def test_a_corrupt_or_foreign_cache_reads_as_empty(tmp_path, content):
    cache = tmp_path / "cache"
    cache.mkdir()
    (cache / CACHE_FILE).write_bytes(content)
    assert MonitorCache(cache).load() is None
    host = Host(tmp_path)
    publish(host.repo, "r1")
    _, snapshot = _snapshot(host, cache)
    assert snapshot.counts.finished_total == 1
    assert MonitorCache(cache).load() is not None


def test_a_writer_that_cannot_take_the_lock_leaves_the_cache_as_it_is(tmp_path):
    import fcntl

    host, cache = Host(tmp_path), tmp_path / "cache"
    publish(host.repo, "r1")
    _snapshot(host, cache)
    before = (cache / CACHE_FILE).read_bytes()
    publish(host.repo, "r2")
    descriptor = os.open(cache / LOCK_FILE, os.O_RDWR)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        _, snapshot = _snapshot(host, cache)
    finally:
        os.close(descriptor)
    assert snapshot.counts.finished_total == 2
    assert (cache / CACHE_FILE).read_bytes() == before


def test_a_rebuild_replaces_the_generation_and_other_writers_adopt_it(tmp_path, reads):
    host, cache = Host(tmp_path), tmp_path / "cache"
    publish(host.repo, "r1")
    _snapshot(host, cache)
    old = MonitorCache(cache).current_generation()
    long_lived = _monitor(host, cache)
    long_lived.snapshot()
    reads.clear()
    _, rebuilt = _snapshot(host, cache, rebuild_cache=True)
    assert _record_reads(reads), "a rebuild starts from nothing"
    new = MonitorCache(cache).current_generation()
    assert new not in (None, old)
    publish(host.repo, "r2")
    long_lived.snapshot()  # derives r2, then finds the rebuild and takes it instead
    long_lived.close()
    assert MonitorCache(cache).current_generation() == new
    assert rebuilt.counts.finished_total == 1


def test_a_changed_scoring_file_derives_the_net_card_score_again(tmp_path, monkeypatch):
    host, cache = Host(tmp_path), tmp_path / "cache"
    publish(host.repo, "r1")
    bench = tmp_path / "bench"
    scoring = bench / "benchmarks" / "hob-medium"
    scoring.mkdir(parents=True)
    for name in (*SCORING_FILES, "config.json"):
        (scoring / name).parent.mkdir(parents=True, exist_ok=True)
        (scoring / name).write_text("{}")
    derived = []
    monkeypatch.setattr(history, "benchmark_scoring_data", lambda root, benchmark: object())
    monkeypatch.setattr(history, "record_grade", lambda manifest, scores: {})
    monkeypatch.setattr(
        history, "derive", lambda grade, data: derived.append(data) or {"available": False}
    )

    def poll():
        monitor = Monitor(
            given={
                "runs_dir": host.runs,
                "results_repo": host.repo,
                "state_root": host.state,
                "bench_root": bench,
            },
            environ=host.environ,
            docker=lambda: ([], None),
            proc_locks=host.locks,
            clock=lambda: host.now,
            follow_output=False,
            persist_cache=True,
            cache_dir=cache,
        )
        try:
            monitor.snapshot()
        finally:
            monitor.close()

    poll()
    poll()
    assert len(derived) == 1, "unchanged scoring data keeps the cached score"
    (scoring / SCORING_FILES[0]).write_text('{"changed": true}')
    poll()
    assert len(derived) == 2, "changed scoring data derives the score again"


def test_a_weekly_percentage_is_computed_at_each_poll_never_kept(tmp_path):
    """The cache keeps readings and spend; a reset shows with every file unchanged."""
    host, cache = Host(tmp_path), tmp_path / "cache"
    publish(host.repo, "r1", usage=claude_usage(30.0, resets="2026-10-08T00:00:00Z"), requests=[])
    _, before = _snapshot(host, cache)
    [profile] = before.profiles
    assert profile.weekly.percent == pytest.approx(30.0)
    host.now += timedelta(days=1)  # past the reading's reset; no file has changed
    _, after = _snapshot(host, cache)
    [profile] = after.profiles
    assert profile.weekly.percent == pytest.approx(0.0)


def test_top_json_rebuilds_on_request_and_otherwise_reuses(tmp_path, monkeypatch, capsys):
    from silverquillm.top import print_snapshot

    host, cache = Host(tmp_path), tmp_path / "cache"
    publish(host.repo, "r1")
    options = {
        "environ": host.environ,
        "docker": lambda: ([], None),
        "proc_locks": host.locks,
        "clock": lambda: host.now,
        "sample_usage": False,
        "cache_dir": cache,
    }
    given = {"runs_dir": host.runs, "results_repo": host.repo, "state_root": host.state}
    print_snapshot(given, rebuild_cache=True, **options)
    rebuilt = json.loads(capsys.readouterr().out)
    generation = MonitorCache(cache).current_generation()
    print_snapshot(given, **options)
    reused = json.loads(capsys.readouterr().out)
    assert MonitorCache(cache).current_generation() == generation
    assert reused == rebuilt


class Failing(FakeMonitor):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.failures = 0

    def snapshot(self):
        if self.failures:
            self.failures -= 1
            raise OSError("record read failed")
        return super().snapshot()


@synchronous
async def test_a_failed_poll_shows_its_error_and_the_next_success_clears_it():
    monitor = Failing()
    app = _app(monitor)
    async with app.run_test(size=(160, 44)) as pilot:
        await _settle(app, pilot)
        assert app.poll_error is None
        monitor.failures = 1
        app.poll()
        await _settle(app, pilot)
        assert app.poll_error == "record read failed"
        row = app.query_one("#snapshot-error")
        assert row.display and "poll failed: record read failed" in str(row.render())
        assert app.snapshot is not None, "the last good snapshot stays on screen"
        app.poll()
        await _settle(app, pilot)
        assert app.poll_error is None
        assert not app.query_one("#snapshot-error").display


@synchronous
async def test_the_top_bar_says_the_cache_is_building_until_the_first_snapshot():
    monitor = Failing()
    monitor.failures = 1
    app = _app(monitor)
    async with app.run_test(size=(160, 44)) as pilot:
        await _settle(app, pilot)
        assert app.snapshot is None
        assert "building the monitor cache" in str(app.query_one("#topbar").render())
        app.poll()
        await _settle(app, pilot)
        assert "building the monitor cache" not in str(app.query_one("#topbar").render())


def _cached_document(cache: Path) -> tuple[dict, dict]:
    header, _, payload = (cache / CACHE_FILE).read_bytes().partition(b"\n")
    return json.loads(header), json.loads(payload)


def _write_document(cache: Path, header: dict, payload: dict) -> None:
    (cache / CACHE_FILE).write_bytes(
        json.dumps(header).encode() + b"\n" + json.dumps(payload).encode()
    )


def test_a_summary_survives_the_file_unchanged(tmp_path):
    host, cache = Host(tmp_path), tmp_path / "cache"
    publish(host.repo, "r1", usage=claude_usage(30.0), requests=[at(60, "5.25")])
    first, _ = _snapshot(host, cache)
    [kept] = first.history()
    loaded = MonitorCache(cache).load()
    [(_, _, summary)] = loaded.payload["history"].values()
    assert summary == kept


@pytest.mark.parametrize(
    "field, value",
    [
        ("run_date", "not a date"),
        ("cost", "1" * 5000),
        ("cost", "NaN"),
        ("scores", {"target": [1, 0.5, 1, 2]}),
        ("request_costs", [[1, 2]]),
        ("candidate", {"name": "x"}),
        ("path", "relative/path"),
        ("unpriced_requests", True),
    ],
)
def test_a_cached_value_of_the_wrong_type_drops_its_entry(tmp_path, field, value):
    """A wrong value never reaches the monitor: its entry is derived again."""
    host, cache = Host(tmp_path), tmp_path / "cache"
    publish(host.repo, "r1")
    _snapshot(host, cache)
    header, payload = _cached_document(cache)
    for entry in payload["history"]:
        entry[3][field] = value
    _write_document(cache, header, payload)
    loaded = MonitorCache(cache).load()
    assert loaded is not None and loaded.payload["history"] == {}
    _, snapshot = _snapshot(host, cache)
    assert snapshot.counts.finished_total == 1


def test_a_long_number_in_the_file_is_refused_at_once(tmp_path):
    cache = tmp_path / "cache"
    cache.mkdir()
    (cache / CACHE_FILE).write_bytes(_header() + b"\n" + b"[" + b"9" * 4_000_000 + b"]")
    started = time.monotonic()
    assert MonitorCache(cache).load() is None
    assert time.monotonic() - started < 2


@pytest.mark.parametrize("kind", ["fifo", "symlink", "directory"])
def test_anything_but_a_regular_file_at_the_cache_path_reads_as_empty(tmp_path, kind):
    cache = tmp_path / "cache"
    cache.mkdir()
    path = cache / CACHE_FILE
    if kind == "fifo":
        os.mkfifo(path)
    elif kind == "symlink":
        target = tmp_path / "elsewhere"
        target.write_bytes(_header() + b"\n{}")
        path.symlink_to(target)
    else:
        path.mkdir()
    started = time.monotonic()
    assert MonitorCache(cache).load() is None
    assert MonitorCache(cache).current_generation() is None
    assert time.monotonic() - started < 2


def test_the_code_version_covers_package_data_and_survives_unreadable_files(tmp_path, monkeypatch):
    package = tmp_path / "package"
    package.mkdir()
    (package / "module.py").write_text("x = 1\n")
    (package / "definition-v5.schema.json").write_text("{}")
    monkeypatch.setattr(disk_cache, "PACKAGE_ROOT", package)
    before = disk_cache._code_version()
    (package / "definition-v5.schema.json").write_text('{"type": "object"}')
    after = disk_cache._code_version()
    assert after != before, "a schema the validation reads is part of the version"
    (package / ".#module.py").symlink_to(package / "absent")  # an editor's lock file
    (package / "unreadable.py").write_text("y = 2\n")
    (package / "unreadable.py").chmod(0)
    assert disk_cache._code_version() not in (before, after)


def test_a_process_whose_code_changed_on_disk_writes_no_cache(tmp_path, monkeypatch):
    host, cache = Host(tmp_path), tmp_path / "cache"
    publish(host.repo, "r1")
    monkeypatch.setattr(disk_cache, "_code_version", lambda: "the files after a checkout update")
    monitor, _ = _snapshot(host, cache)
    assert not (cache / CACHE_FILE).exists()
    assert "code changed" in monitor.cache_error


def test_the_scoring_key_is_the_files_identity(tmp_path):
    """A scoring file replaced by rename with its time and size restored is a change."""
    path = tmp_path / "attribution.json"
    path.write_text("{}")
    before = live.file_identity(path)
    info = path.stat()
    replacement = tmp_path / "new.json"
    replacement.write_text("[]")
    os.utime(replacement, ns=(info.st_atime_ns, info.st_mtime_ns))
    os.replace(replacement, path)
    assert live.file_identity(path) != before


def test_a_rebuild_that_cannot_take_the_lock_fails_top_json(tmp_path, capsys):
    from silverquillm.top import print_snapshot

    host, cache = Host(tmp_path), tmp_path / "cache"
    publish(host.repo, "r1")
    _snapshot(host, cache)
    generation = MonitorCache(cache).current_generation()
    options = {
        "environ": host.environ,
        "docker": lambda: ([], None),
        "proc_locks": host.locks,
        "clock": lambda: host.now,
        "sample_usage": False,
        "cache_dir": cache,
        "cache_wait": 0.2,
    }
    given = {"runs_dir": host.runs, "results_repo": host.repo, "state_root": host.state}
    descriptor = os.open(cache / LOCK_FILE, os.O_RDWR)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        assert print_snapshot(given, rebuild_cache=True, **options) == 1
    finally:
        os.close(descriptor)
    captured = capsys.readouterr()
    assert json.loads(captured.out)["counts"]["finished_total"] == 1
    assert str(cache / LOCK_FILE) in captured.err
    assert MonitorCache(cache).current_generation() == generation


def test_a_dashboard_rebuild_never_blocks_its_poll_and_says_why_it_waits(tmp_path):
    host, cache = Host(tmp_path), tmp_path / "cache"
    publish(host.repo, "r1")
    cache.mkdir()
    (cache / LOCK_FILE).touch()
    descriptor = os.open(cache / LOCK_FILE, os.O_RDWR)
    monitor = _monitor(host, cache, rebuild_cache=True)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        started = time.monotonic()
        monitor.snapshot()
        assert time.monotonic() - started < 3
        assert monitor.cache_rebuild_pending
        assert str(cache / LOCK_FILE) in monitor.cache_error
        os.close(descriptor)
        descriptor = None
        host.now += timedelta(seconds=30)
        monitor.snapshot()
        assert not monitor.cache_rebuild_pending
        assert monitor.cache_error is None
    finally:
        if descriptor is not None:
            os.close(descriptor)
        monitor.close()


def test_a_killed_writers_old_temporary_file_is_removed_and_a_recent_one_kept(tmp_path):
    host, cache = Host(tmp_path), tmp_path / "cache"
    publish(host.repo, "r1")
    cache.mkdir()
    old, recent = cache / ".monitor-cache-old", cache / ".monitor-cache-recent"
    old.write_bytes(b"x")
    recent.write_bytes(b"x")
    hours_ago = time.time() - 2 * 3600
    os.utime(old, (hours_ago, hours_ago))
    _snapshot(host, cache)
    assert not old.exists() and recent.exists()


def test_a_vanished_run_directory_takes_its_verdicts_out_of_the_cache(tmp_path):
    host, cache = Host(tmp_path), tmp_path / "cache"
    gone = publish(host.repo, "r1")
    publish(host.repo, "r2")
    _snapshot(host, cache)
    assert any(str(gone) in entry[0] for entry in _cached_document(cache)[1]["history"])
    import shutil

    shutil.rmtree(gone)
    _snapshot(host, cache)
    _, payload = _cached_document(cache)
    paths = [entry[0] for entry in payload["history"]] + [
        entry[0] for kind in ("retained", "published") for entry in payload["records"][kind]
    ]
    assert not any(str(gone) in path for path in paths)


@synchronous
async def test_the_error_row_shows_why_the_cache_is_not_written_until_it_is():
    monitor = FakeMonitor()
    monitor.cache_error = (
        "monitor cache rebuild not written yet: /state/cache/monitor/monitor-cache.lock"
    )
    app = _app(monitor)
    async with app.run_test(size=(200, 44)) as pilot:
        await _settle(app, pilot)
        row = app.query_one("#snapshot-error")
        assert row.display and "monitor-cache.lock" in str(row.render())
        monitor.cache_error = None
        app.poll()
        await _settle(app, pilot)
        assert not app.query_one("#snapshot-error").display
