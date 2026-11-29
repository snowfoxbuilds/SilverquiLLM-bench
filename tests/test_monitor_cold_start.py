"""A cold monitor judges each record once (#259): caches that must not change any verdict."""

from __future__ import annotations

import copy
import json
import os

import pytest

from silverquillm.karn import records
from silverquillm.karn.definition import (
    MAX_CACHED_INPUT,
    MAX_DOCUMENT,
    KarnError,
    _cached_payload_schema_valid,
    _definition_validator,
    _payload_schema_valid,
    canonical,
    decode_definition,
)
from silverquillm.karn.records import InvalidRunRecordError, KarnRunRecord
from silverquillm.monitor import Stage, live
from silverquillm.monitor.history import HistoryStore
from silverquillm.monitor.live import UNREADABLE, RecordCache

from .test_monitor import DEFINITION, container, make_run, publish, valid_record
from .test_monitor_records import Host


def test_a_definition_schema_is_compiled_once_and_each_decode_is_its_own_document():
    _definition_validator.cache_clear()
    raw = canonical(DEFINITION)
    first = decode_definition(raw)
    first["runtime"]["environment"]["CHANGED"] = "1"
    second = decode_definition(raw)
    assert second == DEFINITION
    assert _definition_validator.cache_info().misses == 1


def _with_payload(schema):
    definition = copy.deepcopy(DEFINITION)
    definition["runtime"]["mounts"] = [
        {
            "name": "input",
            "target": "/input",
            "source": {"kind": "runtime", "value": "input"},
            "persistent": False,
            "access": "read_only",
            "purpose": "input",
        }
    ]
    definition["runtime"]["files"] = [
        {
            "name": "prompt",
            "mount": "input",
            "path": "prompt.md",
            "direction": "input",
            "schema": schema,
        }
    ]
    return canonical(definition)


def test_a_payload_schema_keeps_its_verdict_each_time_it_is_checked():
    assert decode_definition(_with_payload({"type": "object"}))["runtime"]["files"]
    for _ in range(2):
        with pytest.raises(KarnError, match="invalid_payload_schema"):
            decode_definition(_with_payload({"type": 12}))
        assert decode_definition(_with_payload({"type": "object"}))


def test_records_of_one_candidate_decode_their_definition_once():
    records._recorded_definition.cache_clear()
    for run_id in ("r1", "r2", "r3"):
        record = valid_record(run_id)
        KarnRunRecord(record.manifest, record.scores).validate()
    assert records._recorded_definition.cache_info().misses == 1


def test_a_cached_definition_still_refuses_a_record_whose_identity_differs():
    record = valid_record("r1")
    KarnRunRecord(record.manifest, record.scores).validate()
    tampered = json.loads(json.dumps(record.manifest))
    tampered["run_metadata"]["candidate_definition"]["image"] = "sha256:" + "0" * 64
    with pytest.raises(InvalidRunRecordError):
        KarnRunRecord(tampered, record.scores).validate()


def _padded(size):
    definition = copy.deepcopy(DEFINITION)
    definition["runtime"]["environment"]["PADDING"] = "x" * size
    return canonical(definition)


def test_an_oversized_definition_is_refused_without_a_cache_entry():
    records._recorded_definition.cache_clear()
    oversized = b"{" + b" " * MAX_DOCUMENT + b"}"
    assert records._judged_definition(oversized) is None
    assert records._recorded_definition.cache_info().currsize == 0


def test_a_definition_too_large_to_key_on_is_judged_without_admission():
    records._recorded_definition.cache_clear()
    valid = _padded(MAX_CACHED_INPUT)
    assert MAX_CACHED_INPUT < len(valid) < MAX_DOCUMENT
    assert records._judged_definition(valid) is not None
    assert records._judged_definition(valid) is not None
    invalid = b"[" + b"0," * MAX_CACHED_INPUT + b"0]"
    assert MAX_CACHED_INPUT < len(invalid) < MAX_DOCUMENT
    assert records._judged_definition(invalid) is None
    assert records._recorded_definition.cache_info().currsize == 0


def test_small_definitions_keep_their_verdicts_valid_or_not():
    records._recorded_definition.cache_clear()
    valid, invalid = canonical(DEFINITION), b"[]"
    for raw, expected in ((valid, True), (invalid, False)):
        assert [records._judged_definition(raw) is not None for _ in range(3)] == [expected] * 3
    info = records._recorded_definition.cache_info()
    assert (info.misses, info.hits, info.currsize) == (2, 4, 2)


def test_a_large_payload_schema_is_checked_without_admission_and_a_small_one_is_kept():
    _cached_payload_schema_valid.cache_clear()
    padding = "x" * MAX_CACHED_INPUT
    for schema, expected in (
        ({"type": "object", "description": padding}, True),
        ({"type": 12, "description": padding}, False),
    ):
        for _ in range(2):
            raw = canonical(schema)
            assert len(raw) > MAX_CACHED_INPUT
            assert _payload_schema_valid(raw) is expected
    assert _cached_payload_schema_valid.cache_info().currsize == 0
    for schema, expected in (({"type": "object"}, True), ({"type": 12}, False)):
        for _ in range(2):
            assert _payload_schema_valid(canonical(schema)) is expected
    info = _cached_payload_schema_valid.cache_info()
    assert (info.misses, info.hits, info.currsize) == (2, 2, 2)


def test_a_large_valid_definition_still_has_its_identity_compared_per_record():
    record = valid_record("r1")
    large = copy.deepcopy(record.manifest)
    large["run_metadata"]["candidate_definition"]["runtime"]["environment"]["PADDING"] = (
        "x" * MAX_CACHED_INPUT
    )
    with pytest.raises(InvalidRunRecordError, match="does not match"):
        KarnRunRecord(large, record.scores).validate()


def _identities(directory):
    return (
        live.file_identity(directory / "manifest.json"),
        live.file_identity(directory / "scores.json"),
    )


def _documents(directory):
    return (
        json.loads((directory / "manifest.json").read_text()),
        json.loads((directory / "scores.json").read_text()),
    )


def test_a_primed_verdict_is_the_one_reading_the_files_gives(tmp_path):
    directory = publish(tmp_path / "repo", "r1")
    misplaced = tmp_path / "repo" / "results" / ("f" * 64) / "r1"
    misplaced.mkdir(parents=True)
    for name in ("manifest.json", "scores.json"):
        (misplaced / name).write_bytes((directory / name).read_bytes())
    for path in (directory, misplaced):
        primed = RecordCache()
        primed.prime_published(path, _identities(path), *_documents(path))
        assert primed.published(path) == RecordCache().published(path)
    assert RecordCache().published(misplaced) == UNREADABLE


def test_a_record_changed_since_it_was_primed_is_read_again(tmp_path):
    directory = publish(tmp_path / "repo", "r1")
    cache = RecordCache()
    cache.prime_published(directory, ("stale", "stale"), {"not": "a record"}, None)
    assert cache.published(directory) == RecordCache().published(directory) != UNREADABLE


def test_the_history_read_judges_this_hosts_records_so_spend_reads_no_file_again(
    tmp_path, monkeypatch
):
    host = Host(tmp_path)
    publish(host.repo, "mine")
    publish(host.repo, "theirs", host="host-b")
    reads = []
    for name in ("read_json", "read_json_settled"):
        original = getattr(live, name)

        def counted(path, _original=original, **kwargs):
            reads.append(path)
            return _original(path, **kwargs)

        monkeypatch.setattr(live, name, counted)
    weekly = host.weekly()
    assert weekly.percent == pytest.approx(1.5 / 25)
    assert [path for path in reads if path.parent.name in ("mine", "theirs")] == []


def _scan_during(host, during):
    """The monitor's first history collection runs ``during`` first, as a long cold scan lets
    the host change under it."""
    store = host.monitor.history_store
    scan = store.runs

    def slow_scan():
        during()
        return scan()

    store.runs = slow_scan


def test_a_run_launched_during_the_cold_history_scan_is_running_on_the_first_snapshot(tmp_path):
    host = Host(tmp_path)

    def launch():
        run = make_run(host.runs, "r1")
        host.containers = [container("r1")]
        host.own(run, login=True)

    _scan_during(host, launch)
    [view] = host.monitor.snapshot().running
    assert (view.run.run_id, view.run.stage, view.run.reasons) == ("r1", Stage.RUNNING, ())


def test_a_run_already_present_and_unowned_still_needs_recovery_on_the_first_snapshot(tmp_path):
    host = Host(tmp_path)
    make_run(host.runs, "r1")
    host.containers = [container("r1")]
    _scan_during(host, lambda: None)
    [view] = host.monitor.snapshot().running
    assert (view.run.stage, view.run.reasons) == (Stage.NEEDS_RECOVER, ("no_record",))


def test_the_history_read_hands_priming_the_identity_it_keys_the_record_by(tmp_path):
    directory = publish(tmp_path / "repo", "r1")
    seen = []
    store = HistoryStore(tmp_path / "repo", on_read=lambda *call: seen.append(call))
    store.runs()
    [(run_dir, key, *_)] = seen
    assert (run_dir, key) == (directory, _identities(directory))


def test_an_atomic_replacement_keeping_size_and_mtime_is_read_again(tmp_path):
    directory = publish(tmp_path / "repo", "r1")
    store = HistoryStore(tmp_path / "repo")
    store.runs()
    manifest = directory / "manifest.json"
    stat = manifest.stat()
    replacement = manifest.with_name("replacement")
    replacement.write_text(manifest.read_text())
    os.utime(replacement, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    os.replace(replacement, manifest)
    assert manifest.stat().st_size == stat.st_size
    assert manifest.stat().st_mtime_ns == stat.st_mtime_ns
    assert manifest.stat().st_ino != stat.st_ino
    reads = []
    original = store._summary
    store._summary = lambda *args: reads.append(args[3]) or original(*args)
    store.runs()
    assert reads == [directory]
