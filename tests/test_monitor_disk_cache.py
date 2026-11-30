"""The Monitor Cache (#259): a cold monitor reuses what an earlier one derived, and only that.

Every entry stays keyed by its files' state, the cache by the code that wrote it, and
nothing the moment decides, such as a weekly percentage, is ever kept.
"""

from __future__ import annotations

import errno
import fcntl
import functools
import html
import json
import os
import re
import time
from datetime import timedelta
from pathlib import Path

import pytest

from silverquillm.monitor import Monitor, disk_cache, history, live
from silverquillm.monitor.disk_cache import CACHE_FILE, CORRUPT, LOCK_FILE, MonitorCache
from silverquillm.net_card_score import SCORING_FILES

from .test_monitor import make_run, publish, retain
from .test_monitor_records import Host, at, claude_usage
from .top_fixtures import FakeMonitor


def synchronous(test):
    """The pilot tests of ``test_top``, run only where the monitor extra is installed, so
    the headless cases here collect with the dev extra alone."""

    @functools.wraps(test)
    def run(*args, **kwargs):
        pytest.importorskip("textual")
        from .test_top import synchronous as pilot_test

        return pilot_test(test)(*args, **kwargs)

    return run


async def _settle(app, pilot):
    from .test_top import _settle as settle

    await settle(app, pilot)


def _app(monitor=None):
    pytest.importorskip("textual")
    from .test_top import _app as app

    return app(monitor)


def _screen(app) -> str:
    """The text actually composited on the terminal, as a screenshot shows it."""
    svg = app.export_screenshot()
    return html.unescape(re.sub(r"<[^>]+>", "", svg)).replace("\xa0", " ")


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
        for name in ("read_json", "read_json_settled"):
            original = getattr(module, name, None)
            if original is None:
                continue

            def counting(path, *args, _original=original, **kwargs):
                seen.append(Path(path))
                return _original(path, *args, **kwargs)

            monkeypatch.setattr(module, name, counting)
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
    monkeypatch.setattr(
        history,
        "benchmark_scoring_targets",
        lambda root, benchmark: (root / "benchmarks" / benchmark, ()),
    )
    monkeypatch.setattr(history, "load_scoring_data", lambda root, targets: object())
    monkeypatch.setattr(history, "record_grade", lambda manifest, scores: {})
    monkeypatch.setattr(
        history,
        "derive",
        lambda grade, data: derived.append(data) or {"available": False, "reason": "test"},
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
async def test_the_cache_building_status_is_on_screen_at_80_columns_until_the_first_snapshot():
    monitor = Failing()
    monitor.failures = 1
    app = _app(monitor)
    async with app.run_test(size=(80, 30)) as pilot:
        await _settle(app, pilot)
        assert app.snapshot is None
        screen = _screen(app)
        assert "building the monitor cache" in screen, "visible beside the first poll's failure"
        assert "poll failed:" in screen and "record read failed" in screen
        app.poll()
        await _settle(app, pilot)
        assert "building the monitor cache" not in _screen(app)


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


def test_the_code_version_covers_package_data_and_survives_unreadable_files(tmp_path):
    from silverquillm import _code_version

    package = tmp_path / "package"
    package.mkdir()
    (package / "module.py").write_text("x = 1\n")
    (package / "definition-v5.schema.json").write_text("{}")
    before = _code_version.package_digest(package)
    (package / "definition-v5.schema.json").write_text('{"type": "object"}')
    after = _code_version.package_digest(package)
    assert after != before, "a schema the validation reads is part of the version"
    (package / ".#module.py").symlink_to(package / "absent")  # an editor's lock file
    (package / "unreadable.py").write_text("y = 2\n")
    (package / "unreadable.py").chmod(0)
    assert _code_version.package_digest(package) not in (before, after)


def test_the_code_digest_is_taken_when_the_package_is_first_imported():
    """Before any other module runs, so none of its results can carry a later digest."""
    import subprocess
    import sys

    probe = (
        "import sys; import silverquillm.monitor.disk_cache; "
        "print([name for name in sys.modules if name.startswith('silverquillm.')][0])"
    )
    result = subprocess.run(
        [sys.executable, "-c", probe], capture_output=True, text=True, check=True
    )
    assert result.stdout.strip() == "silverquillm._code_version"


def test_a_process_whose_code_changed_on_disk_writes_no_cache(tmp_path, monkeypatch):
    host, cache = Host(tmp_path), tmp_path / "cache"
    publish(host.repo, "r1")
    monkeypatch.setattr(disk_cache, "code_changed", lambda: True)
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


# What a crafted or corrupt cache entry may not do: crash anything once decoded.


def _edit_cache(cache: Path, edit) -> None:
    header, _, payload = (cache / CACHE_FILE).read_bytes().partition(b"\n")
    document = json.loads(payload)
    edit(document)
    (cache / CACHE_FILE).write_bytes(header + b"\n" + json.dumps(document).encode())


def _history_summaries(document: dict) -> list[dict]:
    return [entry[3] for entry in document["history"] if entry[3] is not None]


def _usage_summaries(document: dict) -> list[dict]:
    return [summary for summary in _history_summaries(document) if summary["usage_reading"]]


NAIVE = "2026-10-06T10:00:00"


@pytest.mark.parametrize(
    "edit",
    [
        pytest.param(lambda s: s.__setitem__("run_date", NAIVE), id="naive run_date"),
        pytest.param(lambda s: s.__setitem__("started_at", NAIVE), id="naive started_at"),
        pytest.param(lambda s: s.__setitem__("stopped_at", NAIVE), id="naive stopped_at"),
        pytest.param(
            lambda s: s.__setitem__("run_date", "9999-12-31T23:59:59-23:59"), id="run_date overflow"
        ),
        pytest.param(
            lambda s: s["usage_reading"].__setitem__("observed_at", NAIVE), id="naive observed_at"
        ),
        pytest.param(lambda s: s["usage_reading"].__setitem__("bound", NAIVE), id="naive bound"),
        pytest.param(lambda s: s.__setitem__("net_card", {"available": True}), id="net_card bare"),
        pytest.param(
            lambda s: s.__setitem__("net_card", {"available": True, "score": "x"}),
            id="net_card text score",
        ),
        pytest.param(
            lambda s: s.__setitem__("net_card", {"available": True, "score": float("nan")}),
            id="net_card nan score",
        ),
        pytest.param(lambda s: s.__setitem__("cost", "-1E999"), id="negative cost"),
        pytest.param(lambda s: s.__setitem__("total_tokens", -5), id="negative count"),
        pytest.param(lambda s: s.__setitem__("path", "/etc"), id="path of another file"),
        pytest.param(lambda s: s.__setitem__("cost_source", "invented"), id="unknown source"),
    ],
)
def test_a_cached_summary_the_record_path_cannot_produce_is_derived_again(tmp_path, edit):
    host, cache = Host(tmp_path), tmp_path / "cache"
    publish(host.repo, "r1", usage=claude_usage(30.0), requests=[at(5, "2")])
    _, before = _snapshot(host, cache)
    _edit_cache(cache, lambda document: [edit(s) for s in _usage_summaries(document)])
    loaded = MonitorCache(cache).load()
    assert loaded is not None
    kept = [entry for entry in loaded.payload["history"].values() if entry[2] is not None]
    assert kept == [], "the crafted summary is left out"
    monitor, after = _snapshot(host, cache)
    assert after.counts == before.counts
    assert after.profiles == before.profiles
    [run] = monitor.history()
    assert run.run_date is not None and run.run_date.tzinfo is not None


@synchronous
async def test_the_dashboard_survives_a_crafted_cache_through_every_view(tmp_path):
    host, cache = Host(tmp_path), tmp_path / "cache"
    publish(host.repo, "r1", usage=claude_usage(30.0), requests=[at(5, "2")])
    _snapshot(host, cache)

    def craft(document):
        for summary in _usage_summaries(document):
            summary["started_at"] = NAIVE
            summary["usage_reading"]["observed_at"] = NAIVE
            summary["net_card"] = {"available": True}

    _edit_cache(cache, craft)
    monitor = _monitor(host, cache)
    app = _app(monitor)
    async with app.run_test(size=(160, 44)) as pilot:
        await _settle(app, pilot)
        for key in ("2", "s", "S", "b", "enter", "l", "enter", "]", "]", "4", "1"):
            await pilot.press(key)
            await _settle(app, pilot)
        assert app.is_running
    monitor.close()


def _fail_once(monkeypatch, target: Path) -> list[Path]:
    """The next read of ``target`` fails as a read does when the process runs out of
    descriptors; every other read, and every later one, goes through."""
    from silverquillm.karn.definition import KarnError
    from silverquillm.monitor import _read

    failed: list[Path] = []
    original = _read.read_regular

    def flaky(path, *args, **kwargs):
        if Path(path) == target and not failed:
            failed.append(Path(path))
            raise KarnError("artifact_file_unavailable")  # as read_regular wraps EMFILE
        return original(path, *args, **kwargs)

    monkeypatch.setattr(_read, "read_regular", flaky)
    return failed


def test_a_published_record_that_failed_to_read_is_read_again_by_the_next_process(
    tmp_path, monkeypatch
):
    host, cache = Host(tmp_path), tmp_path / "cache"
    publish(host.repo, "r1")
    second = publish(host.repo, "r2")
    failed = _fail_once(monkeypatch, second / "manifest.json")
    _, during = _snapshot(host, cache)
    assert failed and during.counts.finished_total == 1
    _, after = _snapshot(host, cache)
    assert after.counts.finished_total == 2


def test_a_retained_record_that_failed_to_read_is_judged_again_by_the_next_process(
    tmp_path, monkeypatch
):
    host, cache = Host(tmp_path), tmp_path / "cache"
    path = retain(make_run(host.runs, "r1") / "run-record.json", "r1")
    _, clean = _snapshot(host, tmp_path / "no-cache-baseline")
    [expected] = [view.run.reasons for view in clean.running]
    assert expected == ("unpublished",)
    failed = _fail_once(monkeypatch, path)
    _, during = _snapshot(host, cache)
    assert failed
    assert [view.run.reasons for view in during.running] == [("unreadable_record",)]
    _, after = _snapshot(host, cache)
    assert [view.run.reasons for view in after.running] == [expected]


def test_a_net_card_score_derived_while_scoring_data_failed_is_derived_again(tmp_path, monkeypatch):
    host, cache = Host(tmp_path), tmp_path / "cache"
    publish(host.repo, "r1")
    bench = tmp_path / "bench"
    scoring = bench / "benchmarks" / "hob-medium"
    scoring.mkdir(parents=True)
    for name in (*SCORING_FILES, "config.json"):
        (scoring / name).parent.mkdir(parents=True, exist_ok=True)
        (scoring / name).write_text("{}")
    failing = [True]

    def scoring_data(root, targets):
        if failing[0]:
            raise OSError("EIO")
        return object()

    monkeypatch.setattr(
        history,
        "benchmark_scoring_targets",
        lambda root, benchmark: (root / "benchmarks" / benchmark, ()),
    )
    monkeypatch.setattr(history, "load_scoring_data", scoring_data)
    monkeypatch.setattr(history, "record_grade", lambda manifest, scores: {})
    monkeypatch.setattr(
        history, "derive", lambda grade, data: {"available": False, "reason": "derived"}
    )

    def net_cards():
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
            return [run.net_card for run in monitor.history()]
        finally:
            monitor.close()

    assert net_cards() == [None]
    failing[0] = False
    assert net_cards() == [{"available": False, "reason": "derived"}]


def test_a_record_seen_with_another_link_is_read_again_once_the_link_is_gone(tmp_path):
    host, cache = Host(tmp_path), tmp_path / "cache"
    publish(host.repo, "r1")
    linked = publish(host.repo, "r2")
    extra = tmp_path / "backup-manifest.json"
    os.link(linked / "manifest.json", extra)
    _, during = _snapshot(host, cache)
    assert during.counts.finished_total == 1, "a file with two links is refused"
    extra.unlink()
    _, after = _snapshot(host, cache)
    assert after.counts.finished_total == 2


def test_a_cache_larger_than_the_cap_is_not_written_and_says_so(tmp_path, monkeypatch):
    host, cache = Host(tmp_path), tmp_path / "cache"
    publish(host.repo, "r1")
    monkeypatch.setattr(disk_cache, "MAX_CACHE_BYTES", 64)
    monitor, _ = _snapshot(host, cache)
    assert not (cache / CACHE_FILE).exists()
    assert "exceeds the 0 MiB cap" in monitor.cache_error


def test_adopting_another_generation_clears_an_earlier_error(tmp_path):
    host, cache = Host(tmp_path), tmp_path / "cache"
    publish(host.repo, "r1")
    _snapshot(host, cache)
    long_lived = _monitor(host, cache)
    long_lived.snapshot()
    publish(host.repo, "r2")
    descriptor = os.open(cache / LOCK_FILE, os.O_RDWR)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        long_lived.history(refresh=True)
        long_lived.snapshot()
        assert "is held by another writer" in long_lived.cache_error
    finally:
        os.close(descriptor)
    _snapshot(host, cache, rebuild_cache=True)
    publish(host.repo, "r3")
    long_lived.history(refresh=True)
    long_lived.snapshot()
    assert long_lived.cache_error is None
    long_lived.close()


@pytest.mark.parametrize(
    "content, reason",
    [
        (b"not json", "corrupt header"),
        (_header("x") + b"\n{}", "written by other code"),
        (_header() + b"\n[]", "corrupt payload"),
    ],
)
def test_an_unusable_cache_file_says_why_until_it_is_replaced(tmp_path, content, reason):
    cache = tmp_path / "cache"
    cache.mkdir()
    (cache / CACHE_FILE).write_bytes(content)
    disk = MonitorCache(cache)
    assert disk.load() is None
    assert disk.error == f"monitor cache unreadable ({reason}), rebuilding"
    assert MonitorCache(tmp_path / "absent").load() is None
    host = Host(tmp_path)
    publish(host.repo, "r1")
    monitor = _monitor(host, cache)
    assert reason in monitor.cache_error
    monitor.snapshot()
    assert monitor.cache_error is None
    monitor.close()


def test_a_missing_state_root_is_never_created(tmp_path):
    host = Host(tmp_path)
    publish(host.repo, "r1")
    missing = tmp_path / "not-mounted" / "state"
    monitor = Monitor(
        given={"runs_dir": host.runs, "results_repo": host.repo, "state_root": missing},
        environ=host.environ,
        docker=lambda: ([], None),
        proc_locks=host.locks,
        clock=lambda: host.now,
        follow_output=False,
        persist_cache=True,
    )
    try:
        snapshot = monitor.snapshot()
        assert snapshot.counts.finished_total == 1
        assert (
            monitor.cache_error == f"monitor cache not written: state_root {missing} does not exist"
        )
    finally:
        monitor.close()
    assert not (tmp_path / "not-mounted").exists()


def test_the_cache_directory_is_made_owner_only_under_the_state_root(tmp_path):
    host = Host(tmp_path)
    publish(host.repo, "r1")
    monitor = Monitor(
        given={"runs_dir": host.runs, "results_repo": host.repo, "state_root": host.state},
        environ=host.environ,
        docker=lambda: ([], None),
        proc_locks=host.locks,
        clock=lambda: host.now,
        follow_output=False,
        persist_cache=True,
    )
    try:
        monitor.snapshot()
    finally:
        monitor.close()
    for directory in (host.state / "cache", host.state / "cache" / "monitor"):
        assert directory.stat().st_mode & 0o077 == 0
    assert (host.state / "cache" / "monitor" / CACHE_FILE).is_file()


# Second review of #312: each case below once let a warm cache disagree with a fresh one.


def test_a_record_that_gains_a_hard_link_is_not_served_from_the_cache(tmp_path):
    host, cache = Host(tmp_path), tmp_path / "cache"
    published = publish(host.repo, "r1")
    retained = retain(make_run(host.runs, "r2") / "run-record.json", "r2")
    _snapshot(host, cache)
    os.link(published / "manifest.json", tmp_path / "backup-manifest.json")
    os.link(retained, tmp_path / "backup-run-record.json")
    _, warm = _snapshot(host, cache)
    _, fresh = _snapshot(host, tmp_path / "fresh-cache")
    assert warm.counts.finished_total == fresh.counts.finished_total == 0
    assert [v.run.reasons for v in warm.running] == [v.run.reasons for v in fresh.running]
    assert [v.run.reasons for v in warm.running] == [("unreadable_record",)]


def _published_entry(cache: Path) -> tuple[dict, dict, list]:
    header, payload = _cached_document(cache)
    [entry] = [e for e in payload["history"] if e[3] is not None]
    path, key, _state, summary = entry
    return header, payload, [path, key, summary]


def test_a_published_verdict_must_carry_its_directorys_identity(tmp_path):
    host, cache = Host(tmp_path), tmp_path / "cache"
    publish(host.repo, "r1")
    _snapshot(host, cache)
    header, payload, entry = _published_entry(cache)
    payload["records"]["published"] = [entry]
    _write_document(cache, header, payload)
    assert list(MonitorCache(cache).load().payload["records"]["published"]) == [Path(entry[0])]
    for field, value in (("run_id", "r2"), ("candidate_hash", "f" * 64)):
        crafted = [entry[0], entry[1], {**entry[2], field: value}]
        payload["records"]["published"] = [crafted]
        _write_document(cache, header, payload)
        assert MonitorCache(cache).load().payload["records"]["published"] == {}, field


@pytest.mark.parametrize(
    ("field", "value"),
    [("run_id", "../escape"), ("candidate_hash", "not-a-hash"), ("recovery_of", "a/b")],
)
def test_a_retained_verdict_with_identifiers_no_record_holds_is_dropped(tmp_path, field, value):
    host, cache = Host(tmp_path), tmp_path / "cache"
    retain(make_run(host.runs, "r1") / "run-record.json", "r1")
    _snapshot(host, cache)
    header, payload = _cached_document(cache)
    [entry] = payload["records"]["retained"]
    assert MonitorCache(cache).load().payload["records"]["retained"]
    entry[2][field] = value
    _write_document(cache, header, payload)
    assert MonitorCache(cache).load().payload["records"]["retained"] == {}


def test_a_relative_results_repo_reuses_the_cache(tmp_path, reads, monkeypatch):
    host = Host(tmp_path)
    publish(host.repo, "r1")
    monkeypatch.chdir(tmp_path)

    def snapshot():
        monitor = Monitor(
            given={
                "runs_dir": "runs",
                "results_repo": "repo",
                "state_root": host.state,
                "bench_root": Path(__file__).resolve().parents[1],
            },
            environ=host.environ,
            docker=lambda: ([], None),
            proc_locks=host.locks,
            clock=lambda: host.now,
            follow_output=False,
            persist_cache=True,
            cache_dir=Path("cache"),
        )
        try:
            return monitor.snapshot()
        finally:
            monitor.close()

    first = snapshot()
    reads.clear()
    second = snapshot()
    assert _record_reads(reads) == [], "the second call reads no record file again"
    assert second.counts == first.counts and first.counts.finished_total == 1


def test_a_newer_generation_that_fails_to_read_is_never_overwritten(tmp_path, monkeypatch):
    host, cache = Host(tmp_path), tmp_path / "cache"
    publish(host.repo, "r1")
    _snapshot(host, cache)
    long_lived = _monitor(host, cache)
    long_lived.snapshot()
    _snapshot(host, cache, rebuild_cache=True)
    rebuilt = MonitorCache(cache).current_generation()
    publish(host.repo, "r2")
    original, failed = disk_cache._inspect_at, []

    def flaky(directory, name, *, header_only):
        # Both whole reads of the newer generation in this poll fail: the one an open
        # dashboard makes to follow it, and the one its save makes to adopt it.
        if not header_only and len(failed) < 2:
            failed.append(name)
            raise OSError(errno.EIO, "Input/output error")
        return original(directory, name, header_only=header_only)

    monkeypatch.setattr(disk_cache, "_inspect_at", flaky)
    long_lived.history(refresh=True)
    long_lived.snapshot()
    assert len(failed) == 2, "the adoption reads failed"
    assert MonitorCache(cache).current_generation() == rebuilt, "the rebuild stays on disk"
    assert "could not be read" in long_lived.cache_error
    long_lived.history(refresh=True)
    long_lived.snapshot()
    long_lived.close()
    assert MonitorCache(cache).current_generation() == rebuilt
    assert long_lived.cache_error is None


def _scoring_monitor(host: Host, bench: Path, cache: Path, **options) -> Monitor:
    return Monitor(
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
        **options,
    )


def _scoring_checkout(tmp_path: Path) -> Path:
    bench = tmp_path / "bench"
    scoring = bench / "benchmarks" / "hob-medium"
    scoring.mkdir(parents=True)
    for name in (*SCORING_FILES, "config.json"):
        (scoring / name).parent.mkdir(parents=True, exist_ok=True)
        (scoring / name).write_text("{}")
    return bench


def test_a_net_card_score_follows_its_targets_and_its_benchmarks_availability(
    tmp_path, monkeypatch
):
    host, cache = Host(tmp_path), tmp_path / "cache"
    publish(host.repo, "r1")
    bench = _scoring_checkout(tmp_path)
    targets, available, derived = ["fdn_142"], [True], []

    def scoring_targets(root, benchmark):
        if not available[0]:
            raise FileNotFoundError("workspace")
        return bench / "benchmarks" / benchmark, tuple(targets)

    monkeypatch.setattr(history, "benchmark_scoring_targets", scoring_targets)
    monkeypatch.setattr(history, "load_scoring_data", lambda root, resolved: resolved)
    monkeypatch.setattr(history, "record_grade", lambda manifest, scores: {})
    monkeypatch.setattr(
        history,
        "derive",
        lambda grade, data: derived.append(data) or {"available": False, "reason": data[0]},
    )

    def net_cards():
        monitor = _scoring_monitor(host, bench, cache)
        try:
            monitor.snapshot()
            return [run.net_card for run in monitor.history()]
        finally:
            monitor.close()

    assert net_cards() == [{"available": False, "reason": "fdn_142"}]
    assert net_cards() == [{"available": False, "reason": "fdn_142"}] and len(derived) == 1
    targets[0] = "fdn_0142"  # an audited card directory appeared, renaming the target
    assert net_cards() == [{"available": False, "reason": "fdn_0142"}]
    available[0] = False  # the checkout lost its workspace: a fresh store shows no score
    assert net_cards() == [None]


def test_a_score_is_kept_only_under_the_targets_it_was_derived_from(tmp_path, monkeypatch):
    # The padded audited directory is there only while the score is being derived: the one
    # resolution must key the state and load the data alike, or a warm cache keeps a score
    # for targets the checkout no longer gives.
    host, cache = Host(tmp_path), tmp_path / "cache"
    publish(host.repo, "r1")
    bench = _scoring_checkout(tmp_path)
    padded = [True]  # only while the first derivation runs

    def scoring_targets(root, benchmark):
        return bench / "benchmarks" / benchmark, ("fdn_142",)

    def a_second_lookup(root, benchmark):
        return ("fdn_0142",) if padded[0] else ("fdn_142",)

    monkeypatch.setattr(history, "benchmark_scoring_targets", scoring_targets)
    monkeypatch.setattr(history, "benchmark_scoring_data", a_second_lookup, raising=False)
    monkeypatch.setattr(history, "load_scoring_data", lambda root, resolved: resolved)
    monkeypatch.setattr(history, "record_grade", lambda manifest, scores: {})
    derivations: list = []

    def derive(grade, data):
        derivations.append(data)
        return {"available": False, "reason": data[0]}

    monkeypatch.setattr(history, "derive", derive)

    def net_cards(directory: Path):
        monitor = _scoring_monitor(host, bench, directory)
        try:
            monitor.snapshot()
            return [run.net_card for run in monitor.history()]
        finally:
            monitor.close()

    derived = net_cards(cache)
    padded[0] = False
    derivations.clear()
    adopted = net_cards(cache)
    assert derivations == [], "the warm cache serves the score it keyed"
    fresh = net_cards(tmp_path / "fresh-cache")  # no cache at all: the score is derived anew
    assert derivations == [("fdn_142",)], "the fresh comparison really derives a score"
    assert derived == adopted == fresh == [{"available": False, "reason": "fdn_142"}]


def test_the_cache_never_follows_a_link_out_of_the_state_root(tmp_path):
    host = Host(tmp_path)
    publish(host.repo, "r1")
    outside = tmp_path / "outside"
    (outside / "monitor").mkdir(parents=True)
    stale = outside / "monitor" / f"{disk_cache.TEMP_PREFIX}old.tmp"
    stale.write_text("kept")
    os.utime(stale, (time.time() - 7200, time.time() - 7200))
    (outside / "monitor" / CACHE_FILE).write_text("not ours")
    (host.state / "cache").symlink_to(outside)
    before = sorted((p.name, p.read_bytes()) for p in (outside / "monitor").iterdir())
    monitor = Monitor(
        given={"runs_dir": host.runs, "results_repo": host.repo, "state_root": host.state},
        environ=host.environ,
        docker=lambda: ([], None),
        proc_locks=host.locks,
        clock=lambda: host.now,
        follow_output=False,
        persist_cache=True,
    )
    try:
        monitor.snapshot()
        assert "link" in monitor.cache_error
    finally:
        monitor.close()
    after = sorted((p.name, p.read_bytes()) for p in (outside / "monitor").iterdir())
    assert after == before, "nothing outside the state root is written, replaced or removed"


def test_the_payload_is_encoded_only_by_the_writer_that_will_write_it(tmp_path, monkeypatch):
    host, cache = Host(tmp_path), tmp_path / "cache"
    publish(host.repo, "r1")
    _snapshot(host, cache)
    encoded = []
    original = disk_cache._encode_payload
    monkeypatch.setattr(
        disk_cache, "_encode_payload", lambda payload: encoded.append(1) or original(payload)
    )
    publish(host.repo, "r2")
    descriptor = os.open(cache / LOCK_FILE, os.O_RDWR)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        monitor, _ = _snapshot(host, cache)
        assert "is held by another writer" in monitor.cache_error
        assert encoded == [], "a writer that cannot take the lock encodes nothing"
    finally:
        os.close(descriptor)
    _snapshot(host, cache)
    assert encoded == [1]


def test_a_location_through_a_link_and_dotdot_is_the_one_the_filesystem_names(
    tmp_path, monkeypatch
):
    host = Host(tmp_path)
    publish(host.repo, "r1")
    (tmp_path / "other" / "child").mkdir(parents=True)
    (tmp_path / "other" / "state").mkdir()
    (tmp_path / "pointer").symlink_to(tmp_path / "other" / "child")
    monkeypatch.chdir(tmp_path)
    monitor = Monitor(
        given={"runs_dir": host.runs, "results_repo": host.repo, "state_root": "pointer/../state"},
        environ=host.environ,
        docker=lambda: ([], None),
        proc_locks=host.locks,
        clock=lambda: host.now,
        follow_output=False,
        persist_cache=True,
    )
    try:
        snapshot = monitor.snapshot()
    finally:
        monitor.close()
    target = tmp_path / "other" / "state"
    given = tmp_path / "pointer" / ".." / "state"
    assert str(monitor.path("state_root")) == str(given), "used as given, never canonicalised"
    assert snapshot.locations["state_root"].path == monitor.path("state_root")
    assert (target / "cache" / "monitor" / CACHE_FILE).is_file(), "the kernel resolves the link"
    assert not (host.state / "cache").exists(), "the lexical reading's directory is untouched"


def test_a_location_with_a_missing_component_before_dotdot_names_nothing(tmp_path, monkeypatch):
    host = Host(tmp_path)
    publish(host.repo, "r1")
    monkeypatch.chdir(tmp_path)
    monitor = Monitor(
        given={"runs_dir": host.runs, "results_repo": host.repo, "state_root": "missing/../state"},
        environ=host.environ,
        docker=lambda: ([], None),
        proc_locks=host.locks,
        clock=lambda: host.now,
        follow_output=False,
        persist_cache=True,
    )
    try:
        snapshot = monitor.snapshot()
    finally:
        monitor.close()
    assert snapshot.profiles == [], "the sibling state's enrolled profile is not this location's"
    assert not (host.state / "cache").exists(), "nothing is written into the sibling"
    assert monitor.path("state_root") == tmp_path / "missing" / ".." / "state"
    assert snapshot.locations["state_root"].path == monitor.path("state_root")
    assert "does not exist" in monitor.cache_error


def test_a_header_that_fails_to_read_is_never_overwritten(tmp_path, monkeypatch):
    cache = MonitorCache(tmp_path / "cache")
    assert cache.save({}, "first", expected=None, force=True) == "written"
    real_read, failed = os.read, []

    def flaky(descriptor, size):
        if not failed:
            failed.append(descriptor)
            raise OSError(errno.EIO, "Input/output error")
        return real_read(descriptor, size)

    monkeypatch.setattr(os, "read", flaky)
    outcome = cache.save({}, "older", expected="stale", force=False)
    monkeypatch.setattr(os, "read", real_read)
    assert failed, "the header read under the lock failed once"
    assert outcome == "busy" and "could not be read" in cache.error
    assert MonitorCache(tmp_path / "cache").current_generation() == "first"


def test_a_corrupt_file_replaced_by_a_rebuild_meanwhile_is_not_overwritten(tmp_path, monkeypatch):
    host, cache = Host(tmp_path), tmp_path / "cache"
    publish(host.repo, "r1")
    writer = _monitor(host, cache)
    writer.snapshot()
    header, _payload = _cached_document(cache)
    (cache / CACHE_FILE).write_bytes(
        json.dumps({**header, "generation": "corrupt"}).encode() + b"\n{not json"
    )
    publish(host.repo, "r2")
    original, rebuilt = MonitorCache.load, []

    def load_then_rebuild(self):
        loaded = original(self)
        if loaded is None and self.load_failure == disk_cache.CORRUPT and not rebuilt:
            _snapshot(host, cache, rebuild_cache=True)  # a third caller repairs it meanwhile
            rebuilt.append(MonitorCache(cache).current_generation())
        return loaded

    monkeypatch.setattr(MonitorCache, "load", load_then_rebuild)
    writer.history(refresh=True)
    writer.snapshot()
    writer.close()
    assert rebuilt and rebuilt[0] not in (None, "corrupt")
    assert MonitorCache(cache).current_generation() == rebuilt[0], "the rebuild stays"


def test_an_idle_dashboard_adopts_a_generation_another_caller_wrote(tmp_path):
    host, cache = Host(tmp_path), tmp_path / "cache"
    publish(host.repo, "r1")
    dashboard = _monitor(host, cache)
    dashboard.snapshot()
    assert [run.host_label for run in dashboard.history()] == ["host-a"]
    header, payload = _cached_document(cache)
    [entry] = [e for e in payload["history"] if e[3] is not None]
    entry[3]["host_label"] = "host-z"
    _write_document(cache, {**header, "generation": "repaired"}, payload)
    dashboard.snapshot()  # nothing of its own to save
    labels = [run.host_label for run in dashboard.history()]
    dashboard.close()
    assert labels == ["host-z"], "the open dashboard follows the newer generation"


def test_a_record_that_becomes_unreadable_is_not_served_from_the_cache(tmp_path):
    if os.geteuid() == 0:
        pytest.skip("root reads a file whatever its mode")
    host, cache = Host(tmp_path), tmp_path / "cache"
    published = publish(host.repo, "r1")
    retained = retain(make_run(host.runs, "r2") / "run-record.json", "r2")
    _snapshot(host, cache)
    for path in (published / "manifest.json", retained):
        path.chmod(0)
    try:
        _, warm = _snapshot(host, cache)
        _, fresh = _snapshot(host, tmp_path / "fresh-cache")
    finally:
        for path in (published / "manifest.json", retained):
            path.chmod(0o644)
    assert warm.counts.finished_total == fresh.counts.finished_total == 0
    assert [v.run.reasons for v in warm.running] == [v.run.reasons for v in fresh.running]
    assert [v.run.reasons for v in warm.running] == [("unreadable_record",)]


def test_an_adopted_score_is_cleared_while_its_scoring_data_fails(tmp_path, monkeypatch):
    host, cache = Host(tmp_path), tmp_path / "cache"
    publish(host.repo, "r1")
    bench = _scoring_checkout(tmp_path)
    failing = [False]

    def scoring_data(root, targets):
        if failing[0]:
            raise OSError(errno.EIO, "Input/output error")
        return object()

    monkeypatch.setattr(
        history,
        "benchmark_scoring_targets",
        lambda root, benchmark: (root / "benchmarks" / benchmark, ()),
    )
    monkeypatch.setattr(history, "load_scoring_data", scoring_data)
    monkeypatch.setattr(history, "record_grade", lambda manifest, scores: {})
    monkeypatch.setattr(
        history, "derive", lambda grade, data: {"available": False, "reason": "derived"}
    )

    def net_cards():
        monitor = _scoring_monitor(host, bench, cache)
        try:
            monitor.snapshot()
            return [run.net_card for run in monitor.history()]
        finally:
            monitor.close()

    assert net_cards() == [{"available": False, "reason": "derived"}]
    failing[0] = True
    assert net_cards() == [None], "as a fresh store reading it now shows it"
    _, payload = _cached_document(cache)
    kept = [e[3]["net_card"] for e in payload["history"] if e[3] is not None]
    assert {"available": False, "reason": "derived"} not in kept, "the old score is not kept"
    failing[0] = False
    assert net_cards() == [{"available": False, "reason": "derived"}]


@pytest.mark.parametrize("benchmark", ["hob\u0000medium", "/etc", "../escape"])
def test_a_benchmark_that_is_no_directory_name_never_stops_the_poll(
    tmp_path, monkeypatch, benchmark
):
    host, cache = Host(tmp_path), tmp_path / "cache"
    run_dir = publish(host.repo, "r1")
    bench = _scoring_checkout(tmp_path)
    monkeypatch.setattr(
        history,
        "benchmark_scoring_targets",
        lambda root, benchmark: (root / "benchmarks" / benchmark, ()),
    )
    monkeypatch.setattr(history, "load_scoring_data", lambda root, targets: object())
    monkeypatch.setattr(history, "record_grade", lambda manifest, scores: {})
    monkeypatch.setattr(
        history, "derive", lambda grade, data: {"available": False, "reason": "derived"}
    )
    monitor = _scoring_monitor(host, bench, cache)
    monitor.snapshot()
    monitor.close()
    header, payload = _cached_document(cache)
    crafted = [entry for entry in payload["history"] if entry[3] is not None]
    assert crafted, "a scored entry was kept"
    for entry in crafted:
        entry[3]["benchmark"] = benchmark
    _write_document(cache, header, payload)
    assert MonitorCache(cache).load().payload["history"] == {}, "the crafted entry is dropped"
    manifest = run_dir / "manifest.json"
    manifest.write_text(manifest.read_text().replace('"hob-medium"', json.dumps(benchmark)))
    fresh = _scoring_monitor(host, bench, tmp_path / "fresh-cache")
    try:
        fresh.snapshot()
        assert [run.net_card for run in fresh.history()] in ([], [None]), "no score for it"
    finally:
        fresh.close()


def test_a_cache_directory_another_caller_creates_meanwhile_is_opened(tmp_path, monkeypatch):
    root = tmp_path / "state"
    root.mkdir()
    cache = MonitorCache(root / "cache" / "monitor", root=root)
    real_mkdir = os.mkdir

    def interleaved(path, mode=0o777, *, dir_fd=None):
        real_mkdir(path, mode, dir_fd=dir_fd)  # the other caller wins the race
        raise FileExistsError(errno.EEXIST, "File exists", path)

    monkeypatch.setattr(os, "mkdir", interleaved)
    assert cache.save({}, "first", expected=None, force=True, wait=5) == "written"
    monkeypatch.setattr(os, "mkdir", real_mkdir)
    assert cache.current_generation() == "first"


def test_a_hard_linked_cache_is_refused_and_replaced_by_a_single_link_file(tmp_path):
    host, cache = Host(tmp_path), tmp_path / "cache"
    publish(host.repo, "r1")
    _snapshot(host, cache)
    backup = tmp_path / "backup.json"
    os.link(cache / CACHE_FILE, backup)
    assert MonitorCache(cache).current_generation() is None, "the header read refuses it too"
    _snapshot(host, cache)
    assert os.stat(cache / CACHE_FILE).st_nlink == 1, "the next writer broke the link"
    assert backup.exists(), "the backup is left as it was"
    loaded = MonitorCache(cache).load()
    assert loaded is not None
    monitor, _ = _snapshot(host, cache)
    assert monitor.cache_error is None


def test_an_oversized_cache_with_a_valid_header_is_refused_by_the_header_read(
    tmp_path, monkeypatch
):
    host, cache = Host(tmp_path), tmp_path / "cache"
    publish(host.repo, "r1")
    _snapshot(host, cache)
    size = (cache / CACHE_FILE).stat().st_size
    monkeypatch.setattr(disk_cache, "MAX_CACHE_BYTES", size - 1)
    disk = MonitorCache(cache)
    assert disk.probe()[0] == "unusable"
    assert disk.current_generation() is None
    assert disk.load() is None and disk.load_failure == disk_cache.CORRUPT


def test_a_repair_written_after_a_diagnosis_is_never_overwritten(tmp_path):
    cache = tmp_path / "cache"
    first = MonitorCache(cache)
    assert first.save({}, "B", expected=None, force=True) == "written"
    header, _ = _cached_document(cache)
    (cache / CACHE_FILE).write_bytes(json.dumps(header).encode() + b"\n{not json")
    diagnosing = MonitorCache(cache)
    assert diagnosing.load() is None and diagnosing.load_failure == disk_cache.CORRUPT
    # Another writer that also holds generation B repairs the file meanwhile.
    assert MonitorCache(cache).save({}, "B", expected="B", force=False) == "written"
    outcome = diagnosing.save({}, "A", expected=None, force=False, replace=diagnosing.diagnosed)
    assert outcome == "adopt", "the repaired file is not the one diagnosed"
    loaded = MonitorCache(cache).load()
    assert loaded is not None and loaded.generation == "B"


@pytest.mark.parametrize("force", [False, True])
def test_a_writer_whose_code_changed_before_it_took_the_lock_writes_nothing(
    tmp_path, monkeypatch, force
):
    cache = tmp_path / "cache"
    assert MonitorCache(cache).save({}, "kept", expected=None, force=True) == "written"
    checks = iter([False, True])
    monkeypatch.setattr(disk_cache, "code_changed", lambda: next(checks, True))
    outcome = MonitorCache(cache).save({}, "older", expected="kept", force=force)
    assert outcome == "stale_code"
    assert MonitorCache(cache).current_generation() == "kept"


def test_an_idle_dashboard_reports_a_header_it_cannot_read(tmp_path, monkeypatch):
    host, cache = Host(tmp_path), tmp_path / "cache"
    publish(host.repo, "r1")
    dashboard = _monitor(host, cache)
    try:
        dashboard.snapshot()
        assert dashboard.cache_error is None
        monkeypatch.setattr(
            MonitorCache, "probe", lambda self, directory=None: ("unreadable", None, None)
        )
        dashboard.snapshot()
        assert "unreadable" in dashboard.cache_error
    finally:
        dashboard.close()


def test_an_idle_dashboard_clears_a_load_error_once_it_adopts(tmp_path, monkeypatch):
    host, cache = Host(tmp_path), tmp_path / "cache"
    publish(host.repo, "r1")
    dashboard = _monitor(host, cache)
    try:
        dashboard.snapshot()
        _snapshot(host, cache, rebuild_cache=True)
        rebuilt = MonitorCache(cache).current_generation()
        original, failed = disk_cache._inspect_at, []

        def flaky(directory, name, *, header_only):
            if not header_only and not failed:
                failed.append(name)
                raise OSError(errno.EIO, "Input/output error")
            return original(directory, name, header_only=header_only)

        monkeypatch.setattr(disk_cache, "_inspect_at", flaky)
        dashboard.snapshot()
        assert failed and dashboard.cache_error is not None
        dashboard.snapshot()
        assert dashboard._generation == rebuilt
        assert dashboard.cache_error is None
        dashboard.snapshot()
        assert dashboard.cache_error is None
    finally:
        dashboard.close()


def test_a_long_benchmark_name_the_loader_accepts_is_accepted_by_the_monitor():
    from silverquillm.karn.benchmark import is_benchmark_id

    name = "b" * 129
    assert is_benchmark_id(name), "the loader and the Run Record validator accept it"
    assert history._benchmark_id(name)
    assert disk_cache._benchmark(name) == name
    for bad in ("", "../escape", "/etc", "a\x00b", ".hidden"):
        assert not is_benchmark_id(bad) and not history._benchmark_id(bad)


def test_an_unsearchable_component_before_dotdot_names_nothing(tmp_path, monkeypatch):
    # `locked/../state` with no search permission on `locked`: the kernel refuses every open
    # through it, so the monitor reads no sibling's slots and writes no cache there.
    host = Host(tmp_path)
    publish(host.repo, "r1")
    (tmp_path / "locked").mkdir()
    (tmp_path / "locked").chmod(0)
    monkeypatch.chdir(tmp_path)
    try:
        monitor = Monitor(
            given={
                "runs_dir": host.runs,
                "results_repo": host.repo,
                "state_root": "locked/../state",
            },
            environ=host.environ,
            docker=lambda: ([], None),
            proc_locks=host.locks,
            clock=lambda: host.now,
            follow_output=False,
            persist_cache=True,
        )
        try:
            snapshot = monitor.snapshot()
        finally:
            monitor.close()
        assert snapshot.profiles == [], "the sibling state's enrolled slot is not this location's"
        assert not (host.state / "cache").exists(), "nothing is written into the sibling"
        given = tmp_path / "locked" / ".." / "state"
        assert str(snapshot.locations["state_root"].path) == str(given), "reported as given"
        assert monitor.cache_error is not None
    finally:
        (tmp_path / "locked").chmod(0o700)


def test_a_missing_component_before_dotdot_hides_the_siblings_slots(tmp_path, monkeypatch):
    host = Host(tmp_path)
    publish(host.repo, "r1")
    monkeypatch.chdir(tmp_path)
    monitor = Monitor(
        given={"runs_dir": host.runs, "results_repo": host.repo, "state_root": "missing/../state"},
        environ=host.environ,
        docker=lambda: ([], None),
        proc_locks=host.locks,
        clock=lambda: host.now,
        follow_output=False,
        persist_cache=True,
    )
    try:
        snapshot = monitor.snapshot()
    finally:
        monitor.close()
    assert snapshot.profiles == []
    assert not (host.state / "cache").exists()


def _link_cache(tmp_path: Path) -> tuple[Path, Path]:
    cache = tmp_path / "cache"
    cache.mkdir()
    target = tmp_path / "elsewhere.json"
    target.write_bytes(b"not the cache")
    (cache / CACHE_FILE).symlink_to(target)
    return cache, target


def test_a_rebuild_renamed_over_a_link_between_open_and_stat_is_read(tmp_path, monkeypatch):
    cache, target = _link_cache(tmp_path)
    rebuilt = tmp_path / "rebuilt"
    assert MonitorCache(rebuilt).save({}, "rebuilt", expected=None, force=True) == "written"
    real_open, swapped = os.open, []

    def racing_open(path, flags, *args, **kwargs):
        if path == CACHE_FILE and not swapped and flags & os.O_NOFOLLOW:
            swapped.append(True)
            os.replace(rebuilt / CACHE_FILE, cache / CACHE_FILE)  # another writer wins now
            raise OSError(errno.ELOOP, "Too many levels of symbolic links")
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", racing_open)
    disk = MonitorCache(cache)
    loaded = disk.load()
    assert swapped and loaded is not None and loaded.generation == "rebuilt"
    assert disk.load_failure is None and disk.diagnosed is None
    monkeypatch.setattr(os, "open", real_open)
    # The rebuild stays: a writer that diagnosed nothing adopts it instead of repairing.
    assert disk.save({}, "older", expected="stale", force=False) == "adopt"
    assert MonitorCache(cache).current_generation() == "rebuilt"
    assert target.read_bytes() == b"not the cache", "the old link's target is untouched"


def test_a_link_that_stays_is_diagnosed_and_replaced_without_touching_its_target(tmp_path):
    cache, target = _link_cache(tmp_path)
    disk = MonitorCache(cache)
    assert disk.load() is None and disk.load_failure == CORRUPT and disk.diagnosed is not None
    outcome = disk.save({}, "repaired", expected=None, force=False, replace=disk.diagnosed)
    assert outcome == "written"
    assert not (cache / CACHE_FILE).is_symlink()
    assert MonitorCache(cache).current_generation() == "repaired"
    assert target.read_bytes() == b"not the cache"


def test_a_link_that_vanishes_between_open_and_stat_is_absent(tmp_path, monkeypatch):
    cache, target = _link_cache(tmp_path)
    real_open = os.open

    def vanishing_open(path, flags, *args, **kwargs):
        if path == CACHE_FILE and flags & os.O_NOFOLLOW:
            (cache / CACHE_FILE).unlink(missing_ok=True)
            raise OSError(errno.ELOOP, "Too many levels of symbolic links")
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", vanishing_open)
    disk = MonitorCache(cache)
    assert disk.load() is None
    assert disk.load_failure is None and disk.diagnosed is None and disk.error is None
    assert target.read_bytes() == b"not the cache"


def test_one_header_failure_clears_once_the_header_reads_again(tmp_path, monkeypatch):
    host, cache = Host(tmp_path), tmp_path / "cache"
    publish(host.repo, "r1")
    _snapshot(host, cache)
    monitor = _monitor(host, cache)
    try:
        monitor.snapshot()
        real = MonitorCache.probe
        failures = [True]

        def flaky(self, directory=None):
            if failures:
                failures.pop()
                return "unreadable", None, None
            return real(self, directory)

        monkeypatch.setattr(MonitorCache, "probe", flaky)
        monitor.snapshot()
        assert monitor.cache_error == "monitor cache unreadable for a moment; trying again"
        monitor.snapshot()
        assert monitor.cache_error is None, "the first clean header clears it"
        monitor.snapshot()
        assert monitor.cache_error is None
    finally:
        monitor.close()


def test_a_pending_write_error_outlives_a_clean_header(tmp_path):
    host, cache = Host(tmp_path), tmp_path / "cache"
    publish(host.repo, "r1")
    _snapshot(host, cache)
    monitor = _monitor(host, cache)
    try:
        monitor.snapshot()
        descriptor = os.open(cache / LOCK_FILE, os.O_RDWR)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            monitor.history_store.changed = True  # something of its own to save
            monitor._save_cache()
        finally:
            os.close(descriptor)
        assert monitor.cache_error is not None and "held by another writer" in monitor.cache_error
        monitor._follow_rebuild()  # a clean header read of the same generation
        assert monitor.cache_error is not None and "held by another writer" in monitor.cache_error
    finally:
        monitor.close()


def test_a_rebuild_adopted_during_a_save_is_served_by_history_at_once(tmp_path):
    host, cache = Host(tmp_path), tmp_path / "cache"
    publish(host.repo, "r1")
    _snapshot(host, cache)
    monitor = _monitor(host, cache)
    try:
        monitor.snapshot()
        assert [run.run_id for run in monitor.history()] == ["r1"]
        publish(host.repo, "r2")
        _snapshot(host, cache, rebuild_cache=True)  # another caller rebuilds, seeing r2
        monitor.history_store.changed = True  # this monitor has work of its own to save
        monitor._save_cache()  # the save finds the newer generation and adopts it
        assert sorted(run.run_id for run in monitor.history()) == ["r1", "r2"], (
            "history is served through the adopted generation without waiting for a refresh"
        )
    finally:
        monitor.close()


def test_an_unreachable_checkout_spelling_gives_no_score_until_it_is_restored(
    tmp_path, monkeypatch
):
    # The loader resolves the checkout itself; the configured spelling, `missing/../bench`,
    # is one the kernel cannot traverse, so no score may come from it, or be kept.
    host, cache = Host(tmp_path), tmp_path / "cache"
    publish(host.repo, "r1")
    bench = _scoring_checkout(tmp_path)
    configured = tmp_path / "missing" / ".." / "bench"
    derived: list = []
    monkeypatch.setattr(
        history,
        "benchmark_scoring_targets",
        lambda root, benchmark: (bench / "benchmarks" / benchmark, ("fdn_142",)),
    )
    monkeypatch.setattr(history, "load_scoring_data", lambda root, resolved: resolved)
    monkeypatch.setattr(history, "record_grade", lambda manifest, scores: {})
    monkeypatch.setattr(
        history,
        "derive",
        lambda grade, data: derived.append(data) or {"available": False, "reason": data[0]},
    )

    def net_cards():
        monitor = _scoring_monitor(host, configured, cache)
        try:
            monitor.snapshot()
            return [run.net_card for run in monitor.history()]
        finally:
            monitor.close()

    assert net_cards() == [None] and derived == []
    assert net_cards() == [None] and derived == [], "nothing derived was kept to serve"
    (tmp_path / "missing").mkdir()  # the configured spelling is reachable again
    assert net_cards() == [{"available": False, "reason": "fdn_142"}]


def test_a_replaced_or_removed_scoring_file_gives_the_score_a_fresh_store_would(
    tmp_path, monkeypatch
):
    host, cache = Host(tmp_path), tmp_path / "cache"
    publish(host.repo, "r1")
    bench = _scoring_checkout(tmp_path)
    scoring = bench / "benchmarks" / "hob-medium"
    scoring_file = scoring / SCORING_FILES[0]
    scoring_file.write_text('"first"')

    def load(root, targets):
        return (Path(root) / SCORING_FILES[0]).read_text()  # raises once it is removed

    monkeypatch.setattr(
        history,
        "benchmark_scoring_targets",
        lambda root, benchmark: (scoring, ("fdn_142",)),
    )
    monkeypatch.setattr(history, "load_scoring_data", load)
    monkeypatch.setattr(history, "record_grade", lambda manifest, scores: {})
    monkeypatch.setattr(history, "derive", lambda grade, data: {"available": False, "reason": data})

    def net_cards(directory: Path):
        monitor = _scoring_monitor(host, bench, directory)
        try:
            monitor.snapshot()
            return [run.net_card for run in monitor.history()]
        finally:
            monitor.close()

    assert net_cards(cache) == [{"available": False, "reason": '"first"'}]
    scoring_file.write_text('"second, and longer"')  # replaced, targets unchanged
    assert net_cards(cache) == net_cards(tmp_path / "fresh-1")
    assert net_cards(cache) == [{"available": False, "reason": '"second, and longer"'}]
    scoring_file.unlink()  # removed: no score, warm or fresh
    assert net_cards(cache) == net_cards(tmp_path / "fresh-2") == [None]


def test_a_superseded_write_error_clears_when_another_callers_rebuild_is_adopted(tmp_path):
    host, cache = Host(tmp_path), tmp_path / "cache"
    publish(host.repo, "r1")
    _snapshot(host, cache)
    observer = _monitor(host, cache)
    try:
        observer.snapshot()
        publish(host.repo, "r2")  # the observer finds a second record while the lock is held
        descriptor = os.open(cache / LOCK_FILE, os.O_RDWR)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            observer.history(refresh=True)
            observer._save_cache()
        finally:
            os.close(descriptor)
        assert "held by another writer" in observer.cache_error
        _snapshot(host, cache, rebuild_cache=True)  # another caller rebuilds, seeing both
        for _ in range(3):  # adopted with nothing later to write: the warning is gone for good
            observer.snapshot()
            assert observer.cache_error is None
        assert sorted(run.run_id for run in observer.history()) == ["r1", "r2"]
    finally:
        observer.close()


def test_a_corrupt_header_on_a_clean_idle_dashboard_shows_and_is_repaired(tmp_path):
    host, cache = Host(tmp_path), tmp_path / "cache"
    publish(host.repo, "r1")
    _snapshot(host, cache)
    dashboard = _monitor(host, cache)
    try:
        dashboard.snapshot()
        assert dashboard.cache_error is None
        # Damaged behind its back while another writer holds the lock: it cannot repair yet,
        # so the damage shows.
        (cache / CACHE_FILE).write_bytes(b"not a header\n{}")
        descriptor = os.open(cache / LOCK_FILE, os.O_RDWR)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            dashboard.snapshot()
            # The waiting write's error leads, as the order of errors says; the damage itself
            # is recorded and eligible for the identity-checked repair.
            assert dashboard.cache_error is not None, "the dashboard shows an error"
            assert "unreadable" in dashboard._disk.load_error
            assert dashboard._disk.diagnosed is not None
        finally:
            os.close(descriptor)
        dashboard.snapshot()  # the lock is free: the save replaces the very file it found
        assert dashboard.cache_error is None
        assert MonitorCache(cache).load() is not None
        dashboard.snapshot()
        assert dashboard.cache_error is None
        # Damaged with nothing in the way: the same poll that finds it replaces it.
        (cache / CACHE_FILE).write_bytes(b"not a header\n{}")
        dashboard.snapshot()
        assert dashboard.cache_error is None and MonitorCache(cache).load() is not None
    finally:
        dashboard.close()
