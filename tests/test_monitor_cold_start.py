"""A cold monitor judges each record once (#259): caches that must not change any verdict."""

from __future__ import annotations

import copy
import json

import pytest

from silverquillm.karn import records
from silverquillm.karn.definition import (
    KarnError,
    _definition_validator,
    canonical,
    decode_definition,
)
from silverquillm.karn.records import InvalidRunRecordError, KarnRunRecord
from silverquillm.monitor import live
from silverquillm.monitor.live import UNREADABLE, RecordCache

from .test_monitor import DEFINITION, publish, valid_record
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
    original = live.read_json

    def counted(path, **kwargs):
        reads.append(path)
        return original(path, **kwargs)

    monkeypatch.setattr(live, "read_json", counted)
    weekly = host.weekly()
    assert weekly.percent == pytest.approx(1.5 / 25)
    assert [path for path in reads if path.parent.name in ("mine", "theirs")] == []
