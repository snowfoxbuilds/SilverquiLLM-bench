"""The Monitor Cache (#259): a cold monitor reuses what an earlier one derived, and only that.

Every entry stays keyed by its files' state, the cache by the code that wrote it, and
nothing the moment decides, such as a weekly percentage, is ever kept.
"""

from __future__ import annotations

import json
import os
import pickle
import threading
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


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"not a pickle",
        pickle.dumps({"version": "x"}),
        # A file naming a class outside the cache's own values is refused unread.
        pickle.dumps({"version": None, "payload": threading.Lock}),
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
        assert "poll failed: record read failed" in str(app.query_one("#topbar").render())
        assert app.snapshot is not None, "the last good snapshot stays on screen"
        app.poll()
        await _settle(app, pilot)
        assert app.poll_error is None
        assert "poll failed" not in str(app.query_one("#topbar").render())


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
