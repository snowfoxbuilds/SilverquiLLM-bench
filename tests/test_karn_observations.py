"""Observation accounting uses request records, never repeated native totals."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from decimal import Decimal

import pytest

from silverquillm.karn.observations import (
    CodexTelemetryCollector,
    normalize_otlp,
    normalize_rollout,
    summarize_events,
)
from silverquillm.karn.pricing import price_requests, price_table_metadata


def record(kind, payload, millis=0):
    return json.dumps(
        {"type": kind, "timestamp": f"2026-09-26T00:00:00.{millis:03}Z", "payload": payload}
    )


def usage(input_tokens=100, cached=20, output=30, written=0):
    return {
        "input_tokens": input_tokens,
        "cached_input_tokens": cached,
        "cache_write_input_tokens": written,
        "output_tokens": output,
        "reasoning_output_tokens": 5,
        "total_tokens": input_tokens + output,
    }


def journal(*, thread="thread-1", response="response-1", model="gpt-5.4", closed=True):
    lines = [
        record("session_meta", {"id": thread, "cli_version": "0.153.4"}),
        record("event_msg", {"type": "task_started", "turn_id": "turn-1"}),
        record("turn_context", {"model": model}),
    ]
    if response:
        lines.append(
            record(
                "token_usage_record",
                {
                    "response_id": response,
                    "thread_id": thread,
                    "usage": usage(),
                    "thread_token_usage": usage(10000),
                    "turn_token_usage": usage(10000),
                },
                5,
            )
        )
    if closed:
        lines.append(record("event_msg", {"type": "task_complete", "turn_id": "turn-1"}, 10))
    return lines


def otlp(*, name="codex.sse_event", kind="response.created", nanos=1, **attrs):
    values = {
        "event.name": name,
        "event.kind": kind,
        "event.timestamp": "2026-09-26T00:00:00.001Z",
        "conversation.id": "thread-1",
        "app.version": "0.153.4",
        "model": "gpt-5.4",
        **attrs,
    }
    return {
        "resourceLogs": [
            {
                "scopeLogs": [
                    {
                        "logRecords": [
                            {
                                "observedTimeUnixNano": str(nanos),
                                "attributes": [
                                    {"key": key, "value": {"stringValue": str(value)}}
                                    for key, value in values.items()
                                ],
                            }
                        ]
                    }
                ]
            }
        ]
    }


def test_per_response_usage_deduplicates_embedded_compaction_and_ignores_parent_totals():
    lines = journal()
    response = {
        "response_id": "compact-1",
        "thread_id": "thread-1",
        "usage": usage(200),
        "thread_token_usage": usage(9000),
        "turn_token_usage": usage(9000),
    }
    lines += [
        record("token_usage_record", response),
        record(
            "compacted",
            {
                "compaction_response_id": "compact-1",
                "latest_token_usage_record": response,
                "replacement_history": [{"type": "function_call", "call_id": "historical-call"}],
            },
        ),
    ]
    events, reasons = normalize_rollout(lines)
    result = summarize_events(events, exit_kind="completed", collection_reasons=reasons)
    assert result["agent_turns"]["responses"]["value"] == 2
    assert result["agent_turns"]["tool_calls"]["value"] == 0
    assert result["usage"]["value"]["input_tokens"] == 300
    assert result["coverage"]["remote_or_local_compactions"] == 1


def test_model_request_response_is_not_each_output_item_or_native_user_turn():
    lines = journal()
    lines += [
        record(
            "response_item",
            {
                "type": "message",
                "role": "assistant",
                "id": name,
                "content": [{"text": "not persisted"}],
            },
        )
        for name in ("commentary", "final")
    ]
    events, _ = normalize_rollout(lines)
    assert summarize_events(events, exit_kind="completed")["agent_turns"]["responses"]["value"] == 1


def test_tool_call_count_unions_start_result_and_native_call_including_failed_calls():
    lines = journal() + [
        record(
            "response_item",
            {
                "type": "function_call",
                "call_id": "call-1",
                "name": "exec_command",
                "arguments": "secret",
            },
        )
    ]
    events, _ = normalize_rollout(lines)
    events += normalize_otlp(
        otlp(name="codex.tool_decision", call_id="call-1", tool_name="exec_command")
    )
    events += normalize_otlp(
        otlp(name="codex.tool_result", nanos=2, call_id="call-1", success="false")
    )
    result = summarize_events(events, exit_kind="completed")
    assert result["agent_turns"]["tool_calls"]["value"] == 1
    assert result["agent_turns"]["total"]["value"] == 2


def test_descendant_usage_is_added_once_without_summing_ancestor_rollups():
    root, _ = normalize_rollout(journal())
    child, _ = normalize_rollout(journal(thread="child-1", response="child-response"))
    result = summarize_events(root + child + child, exit_kind="completed")
    assert result["agent_turns"]["responses"]["value"] == 2
    assert result["usage"]["value"]["input_tokens"] == 200
    assert result["coverage"]["native_threads"] == 2


def test_missing_observations_are_not_zero_but_confirmed_no_requests_are_zero():
    missing = summarize_events([], exit_kind="failed")
    assert missing["agent_turns"]["total"]["value"] is None
    assert missing["estimated_cost"]["value"] is None
    events, _ = normalize_rollout(journal(response=None))
    zero = summarize_events(events, exit_kind="completed")
    assert zero["agent_turns"]["total"] == {"value": 0, "completeness": "complete", "reasons": []}
    assert zero["estimated_cost"]["value"] == "0"
    # A hosted run that confirmed no requests cost nothing, unlike a local model's run.
    assert zero["run_cost"] == {
        "value": "0",
        "completeness": "complete",
        "reasons": [],
        "source": "estimated",
    }


def test_codex_reports_no_cost_so_its_cost_is_the_estimate():
    events, _ = normalize_rollout(journal())
    result = summarize_events(events, exit_kind="completed")
    assert result["reported_cost"]["value"] is None
    assert result["reported_cost"]["completeness"] == "missing"
    assert "native_cost_not_reported" in result["reported_cost"]["reasons"]
    assert result["request_reported_costs"] == []
    assert result["estimated_cost"]["value"] is not None
    assert result["run_cost"] == {**result["estimated_cost"], "source": "estimated"}
    assert result["cost_verification"] is None


@pytest.mark.parametrize("version", ["0.153.4", "0.172.0"])
def test_any_codex_version_counts_and_none_is_unknown(version):
    events, _ = normalize_rollout(
        [line.replace('"0.153.4"', f'"{version}"') for line in journal()]
    )
    result = summarize_events(events, exit_kind="completed")
    assert result["coverage"]["native_versions"] == [version]
    assert result["estimated_cost"]["completeness"] == "complete"
    assert result["estimated_cost"]["reasons"] == []

    unnamed, _ = normalize_rollout(
        [line.replace(', "cli_version": "0.153.4"', "") for line in journal()]
    )
    result = summarize_events(unnamed, exit_kind="completed")
    assert result["coverage"]["native_versions"] == []
    assert "native_version_unknown" in result["estimated_cost"]["reasons"]
    assert "native_version_not_qualified" not in result["estimated_cost"]["reasons"]


def test_interrupted_model_response_retains_lower_bound_and_missing_usage():
    events, _ = normalize_rollout(journal(response=None, closed=False))
    events += normalize_otlp(otlp())
    result = summarize_events(events, exit_kind="interrupted")
    assert result["agent_turns"]["responses"]["value"] == 1
    assert result["agent_turns"]["total"]["completeness"] == "partial"
    assert result["usage"]["value"] is None
    assert result["estimated_cost"]["value"] is None


def test_unknown_model_does_not_discard_tokens_or_invent_price():
    events, _ = normalize_rollout(journal(model="future-model"))
    result = summarize_events(events, exit_kind="completed")
    assert result["usage"]["value"]["input_tokens"] == 100
    assert result["estimated_cost"]["value"] is None
    assert "model_price_unavailable" in result["estimated_cost"]["reasons"]


def test_conflicting_response_observation_is_explicit():
    events, _ = normalize_rollout(journal())
    bad = next(e.copy() for e in events if e["kind"] == "response")
    bad["usage"] = usage(101)
    result = summarize_events(events + [bad], exit_kind="completed")
    assert result["usage"]["completeness"] == "partial"
    assert "conflicting_response_observations" in result["usage"]["reasons"]


def test_sanitization_never_retains_native_content_or_otel_arguments_and_credentials():
    payload = otlp(
        name="codex.tool_result",
        call_id="call-1",
        arguments="DO_NOT_RETAIN",
        output="DO_NOT_RETAIN",
        prompt="DO_NOT_RETAIN",
        **{"user.email": "DO_NOT_RETAIN", "auth.header_value": "DO_NOT_RETAIN"},
    )
    sanitized = normalize_otlp(payload)
    lines = journal() + [
        record(
            "response_item",
            {
                "type": "function_call",
                "call_id": "call-1",
                "name": "tool",
                "arguments": "DO_NOT_RETAIN",
            },
        )
    ]
    native, _ = normalize_rollout(lines)
    assert "DO_NOT_RETAIN" not in json.dumps(sanitized + native)


def test_receiver_export_retry_is_deduplicated_and_native_capture_never_reads_auth(tmp_path):
    native = tmp_path / "native"
    sessions = native / "sessions" / "nested"
    sessions.mkdir(parents=True)
    (native / "auth.json").write_text("DO_NOT_RETAIN")
    (sessions / "rollout-one.jsonl").write_text("\n".join(journal()))
    (sessions / "rollout-unsafe.jsonl").symlink_to(native / "auth.json")
    with CodexTelemetryCollector(tmp_path / "evidence") as collector:
        data = json.dumps(otlp()).encode()
        for _ in range(2):
            request = urllib.request.Request(
                collector.endpoint, data=data, headers={"Content-Type": "application/json"}
            )
            with urllib.request.urlopen(request) as response:
                assert response.status == 200
        collector.harvest_native(native)
        result = collector.finalize(exit_kind="completed")
        assert result["agent_turns"]["responses"]["value"] == 1
        assert "native_journal_unreadable" in result["usage"]["reasons"]
    assert "DO_NOT_RETAIN" not in (tmp_path / "evidence" / "observations.events.jsonl").read_text()


def test_http_receiver_rejects_oversize_payload_with_visible_completeness(tmp_path):
    with CodexTelemetryCollector(tmp_path, max_body_bytes=12) as collector:
        with pytest.raises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(urllib.request.Request(collector.endpoint, data=b"x" * 13))
        assert error.value.code == 413
        assert (
            "otel_request_size_invalid"
            in collector.finalize(exit_kind="failed")["usage"]["reasons"]
        )


def test_collector_configuration_uses_external_network_relay_endpoint_without_prompts(tmp_path):
    with CodexTelemetryCollector(tmp_path) as collector:
        text = collector.config_toml("http://relay:9000/v1/logs/qualification")
        import tomllib

        config = tomllib.loads(text)["otel"]
        assert config["log_user_prompt"] is False
        assert config["exporter"]["otlp-http"]["protocol"] == "json"
        with pytest.raises(ValueError):
            collector.config_toml("file:///auth.json")


def test_request_prices_use_each_request_context_not_aggregate_context():
    requests = [
        {
            "response_id": str(n),
            "thread_id": "thread-1",
            "model": "gpt-6-astra",
            "usage": usage(200000, 20000, 100, 1000),
        }
        for n in range(2)
    ]
    rows = price_requests(requests)
    assert not any(row["long_context"] for row in rows)
    assert sum(Decimal(row["usd"]) for row in rows) == Decimal("3.655")
    requests[0]["usage"] = usage(272001, 20000, 100, 1000)
    assert price_requests(requests)[0]["long_context"] is True
    requests[0]["usage"] = usage(272000, 20000, 100, 1000)
    assert price_requests(requests)[0]["long_context"] is False


def test_gpt61_sol_halves_the_cached_input_rate_of_gpt6_sol():
    def price(model, input_tokens):
        request = {"response_id": "r", "model": model, "usage": usage(input_tokens, 100000, 1000)}
        return Decimal(price_requests([request])[0]["usd"])

    # Both: input $2, output $10 per MTok; cached input $0.10 on 6.1 against $0.20 on 6.
    assert price("gpt-6.1-sol", 200000) == Decimal("0.22")
    assert price("gpt-6-sol", 200000) == Decimal("0.23")
    # Above 272K input tokens: 2x input and cache rates, 1.5x output.
    assert price("gpt-6.1-sol", 300000) == Decimal("0.835")


def test_gpt62_and_gpt61_terra_are_priced_from_their_model_pages():
    def price(model, input_tokens):
        request = {"response_id": "r", "model": model, "usage": usage(input_tokens, 100000, 1000)}
        return Decimal(price_requests([request])[0]["usd"])

    # Per MTok, input / cached input / output: Astra 6.2 $8 / $0.40 / $40,
    # Sol 6.2 $2 / $0.10 / $10, Terra 6.1 $1 / $0.05 / $5.
    assert price("gpt-6.2-astra", 200000) == Decimal("0.88")
    assert price("gpt-6.2-sol", 200000) == Decimal("0.22")
    assert price("gpt-6.1-terra", 200000) == Decimal("0.11")
    # Above 272K input tokens: 2x input and cache rates, 1.5x output, for the whole request.
    assert price("gpt-6.2-astra", 300000) == Decimal("3.34")
    assert price("gpt-6.2-sol", 300000) == Decimal("0.835")
    assert price("gpt-6.1-terra", 300000) == Decimal("0.4175")


def test_published_gpt54_session_context_rule_is_recorded_and_applied():
    rows = price_requests(
        [
            {"response_id": "a", "thread_id": "one", "model": "gpt-5.4", "usage": usage(300000)},
            {"response_id": "b", "thread_id": "one", "model": "gpt-5.4", "usage": usage(100)},
            {"response_id": "c", "thread_id": "two", "model": "gpt-5.4", "usage": usage(100)},
        ]
    )
    assert [r["long_context"] for r in rows] == [True, True, False]
    assert rows[1]["context_scope"] == "session"


@pytest.mark.parametrize(
    "changes",
    [
        {"cached_input_tokens": None},
        {"input_tokens": -1},
        {"output_tokens": True},
        {"cached_input_tokens": 500},
    ],
)
def test_unusable_usage_does_not_become_a_zero_cost(changes):
    row = price_requests(
        [{"response_id": "a", "model": "gpt-6-astra", "usage": {**usage(), **changes}}]
    )[0]
    assert row["usd"] is None
    assert row["reasons"]


def test_price_table_is_reproducible_and_carries_source_and_assumptions():
    assert price_table_metadata() == price_table_metadata()
    assert len(price_table_metadata()["sha256"]) == 64
    assert price_table_metadata()["models"]["gpt-6-astra"]["source"].startswith(
        "https://developers.openai.com/"
    )


def test_malformed_native_line_preserves_good_observations_and_marks_partial():
    events, reasons = normalize_rollout([*journal(), '{"truncated":'])
    result = summarize_events(events, exit_kind="completed", collection_reasons=reasons)
    assert result["usage"]["value"]["input_tokens"] == 100
    assert result["usage"]["completeness"] == "partial"


def test_forked_journal_cannot_reassign_child_activity_to_inherited_parent_metadata():
    child = [
        record("session_meta", {"id": "child", "cli_version": "0.153.4"}, 20),
        record("session_meta", {"id": "parent", "cli_version": "0.153.4"}, 0),
        record("turn_context", {"model": "gpt-5.4"}, 1),
        record(
            "response_item",
            {"type": "function_call", "name": "spawn_agent", "call_id": "old-call"},
            2,
        ),
        record("event_msg", {"type": "task_started", "turn_id": "child-turn"}, 21),
        record("turn_context", {"model": "gpt-5.4"}, 22),
        record(
            "response_item",
            {"type": "function_call", "name": "exec_command", "call_id": "child-call"},
            23,
        ),
        record(
            "token_usage_record",
            {"response_id": "child-response", "thread_id": "child", "usage": usage()},
            24,
        ),
        record("event_msg", {"type": "task_complete", "turn_id": "child-turn"}, 25),
    ]
    events, _ = normalize_rollout(child)
    result = summarize_events(events, exit_kind="completed")
    assert result["agent_turns"]["tool_calls"]["value"] == 1
    assert {e["thread_id"] for e in events} == {"child"}


def test_failed_transport_without_observed_usage_does_not_invent_zero_cost():
    events, _ = normalize_rollout(journal(response=None))
    result = summarize_events(events, exit_kind="failed")
    assert result["agent_turns"]["responses"]["value"] == 0
    assert result["usage"]["value"] is None
    assert result["estimated_cost"]["value"] is None


def test_otel_only_capture_preserves_known_usage_and_cost_as_partial():
    events = normalize_otlp(
        otlp(
            kind="response.completed",
            input_token_count="100",
            cached_token_count="20",
            cache_write_token_count="0",
            output_token_count="30",
            reasoning_token_count="5",
            tool_token_count="130",
        )
    )
    result = summarize_events(events, exit_kind="completed")
    assert result["usage"]["value"]["input_tokens"] == 100
    assert result["estimated_cost"]["value"] == "0.000655"
    assert result["estimated_cost"]["completeness"] == "partial"


def test_inherited_tool_call_is_deduplicated_by_original_turn_and_call():
    base = journal(thread="parent") + [
        record(
            "response_item",
            {
                "type": "function_call",
                "name": "exec_command",
                "call_id": "shared-call",
                "internal_chat_message_metadata_passthrough": {"turn_id": "original-turn"},
            },
        )
    ]
    inherited = journal(thread="child", response="child-response") + [
        record(
            "response_item",
            {
                "type": "function_call",
                "name": "exec_command",
                "call_id": "shared-call",
                "internal_chat_message_metadata_passthrough": {"turn_id": "original-turn"},
            },
        )
    ]
    first, _ = normalize_rollout(base)
    second, _ = normalize_rollout(inherited)
    assert (
        summarize_events(first + second, exit_kind="completed")["agent_turns"]["tool_calls"][
            "value"
        ]
        == 1
    )


def test_missing_reasoning_breakdown_does_not_make_exact_total_token_price_unknown():
    events, _ = normalize_rollout(journal())
    request = next(e for e in events if e["kind"] == "response")
    request["usage"]["reasoning_output_tokens"] = None
    result = summarize_events(events, exit_kind="completed")
    assert result["usage"]["completeness"] == "partial"
    assert result["estimated_cost"]["completeness"] == "complete"


def test_current_epoch_nanoseconds_preserve_distinct_events_in_one_millisecond():
    first = normalize_otlp(otlp(nanos=1790420000000000001))[0]
    second = normalize_otlp(otlp(nanos=1790420000000000002))[0]
    assert first["observed_ns"] == 1790420000000000001
    assert first["id"] != second["id"]


def test_streaming_fragments_are_not_retained_or_counted():
    assert normalize_otlp(otlp(kind="response.output_text.delta")) == []
    assert normalize_otlp(otlp(kind="response.output_item.done")) == []


@pytest.mark.parametrize(
    "scenario",
    [
        "basic",
        "tool_error",
        "retry",
        "export_retry",
        "interruption",
        "killed_response",
        "compaction",
        "descendant",
    ],
)
@pytest.mark.parametrize(
    "fixture_name",
    ["karn_observations", "karn_observations_codex_0.157.1", "karn_observations_codex_0.159.0"],
)
def test_replay_actual_pinned_binary_qualification_matches_scripted_ground_truth(
    scenario, fixture_name
):
    import hashlib
    from pathlib import Path

    fixture = Path(__file__).parent / "fixtures" / fixture_name
    proof = json.loads((fixture / "qualification.json").read_text())
    version = proof["native_binary"].removeprefix("codex-cli ")
    expected = proof["scenarios"][scenario]
    raw = (fixture / (scenario + ".jsonl")).read_bytes()
    assert hashlib.sha256(raw).hexdigest() == expected["events_sha256"]
    events = [json.loads(line) for line in raw.splitlines()]
    result = summarize_events(events, exit_kind=expected["coverage"]["exit_kind"])
    assert result["agent_turns"] == expected["agent_turns"]
    assert result["agent_turns"]["responses"]["value"] == expected["scripted_responses"]
    assert result["agent_turns"]["tool_calls"]["value"] == expected["scripted_tool_calls"]
    assert result["usage"] == expected["usage"]
    assert result["estimated_cost"] == expected["estimated_cost"]
    assert result["coverage"]["native_versions"] == [version]
    for event in events:
        assert not (
            {"prompt", "arguments", "output", "user.email", "authorization"}
            & set(event.get("attributes", {}))
        )


def test_cost_breakdown_tallies_each_input_type_and_sums_to_the_request_price():
    rows = price_requests(
        [
            {
                "response_id": "r",
                "model": "gpt-6-astra",
                "usage": {
                    "input_tokens": 100,
                    "cached_input_tokens": 20,
                    "cache_write_input_tokens": 7,
                    "output_tokens": 30,
                },
            }
        ]
    )
    parts = rows[0]["breakdown"]
    assert {name: part["tokens"] for name, part in parts.items()} == {
        "uncached_input": 73,
        "cache_read": 20,
        "cache_write": 7,
        "cache_write_1h": 0,
        "output": 30,
    }
    assert sum(Decimal(part["usd"]) for part in parts.values()) == Decimal(rows[0]["usd"])


def claude_request(written_1h, **usage_changes):
    usage_values = {
        "input_tokens": 1000 + 4000 + 300,
        "cached_input_tokens": 4000,
        "cache_write_input_tokens": 300,
        "cache_write_1h_input_tokens": written_1h,
        "output_tokens": 50,
        **usage_changes,
    }
    return {"response_id": "c", "model": "claude-opus-5-5", "usage": usage_values}


def test_anthropic_five_minute_and_one_hour_writes_price_separately():
    row = price_requests([claude_request(100)])[0]
    parts = row["breakdown"]
    # Opus 5.5: input $4, 5m write $5, 1h write $8, read $0.20 (0.05x), output $20 per MTok.
    assert parts["uncached_input"] == {"tokens": 1000, "usd": "0.004"}
    assert parts["cache_read"] == {"tokens": 4000, "usd": "0.0008"}
    assert parts["cache_write"] == {"tokens": 200, "usd": "0.001"}
    assert parts["cache_write_1h"] == {"tokens": 100, "usd": "0.0008"}
    assert parts["output"] == {"tokens": 50, "usd": "0.001"}
    assert Decimal(row["usd"]) == Decimal("0.0076")


def test_fable_is_priced_from_anthropic_rates():
    row = price_requests([{**claude_request(100), "model": "claude-fable-5-1"}])[0]
    parts = row["breakdown"]
    # Fable 5.1: input $10, 5m write $12.50, 1h write $20, read $0.25 (0.025x), output $50.
    expected = {
        "uncached_input": (1000, "0.01"),
        "cache_read": (4000, "0.001"),
        "cache_write": (200, "0.0025"),
        "cache_write_1h": (100, "0.002"),
        "output": (50, "0.0025"),
    }
    for kind, (tokens, usd) in expected.items():
        assert parts[kind]["tokens"] == tokens
        assert Decimal(parts[kind]["usd"]) == Decimal(usd)
    assert Decimal(row["usd"]) == Decimal("0.018")


def test_sonnet_cache_reads_are_priced_at_a_twentieth_of_input():
    row = price_requests([{**claude_request(100), "model": "claude-sonnet-5-5"}])[0]
    parts = row["breakdown"]
    # Sonnet 5.5: input $2, 5m write $2.50, 1h write $4, read $0.10 (0.05x), output $10.
    expected = {
        "uncached_input": (1000, "0.002"),
        "cache_read": (4000, "0.0004"),
        "cache_write": (200, "0.0005"),
        "cache_write_1h": (100, "0.0004"),
        "output": (50, "0.0005"),
    }
    for kind, (tokens, usd) in expected.items():
        assert parts[kind]["tokens"] == tokens
        assert Decimal(parts[kind]["usd"]) == Decimal(usd)
    assert Decimal(row["usd"]) == Decimal("0.0038")


def test_unknown_one_hour_split_is_not_priced_at_either_rate():
    row = price_requests([claude_request(None)])[0]
    assert row["usd"] is None
    assert row["reasons"] == ["cache_write_split_missing_or_invalid"]
    no_writes = price_requests(
        [claude_request(None, input_tokens=5000, cache_write_input_tokens=0)]
    )
    assert no_writes[0]["usd"] is not None


@pytest.mark.parametrize(
    ("field", "tier"), [("speed", "fast"), ("service_tier", "priority"), ("service_tier", "flex")]
)
def test_every_tier_is_priced_at_standard_rates(field, tier):
    standard = price_requests([claude_request(0)])[0]
    row = price_requests([{**claude_request(0), field: tier}])[0]
    assert row["reasons"] == []
    assert row["usd"] == standard["usd"]
    assert row["rate_basis"] == "standard"


def test_unknown_models_stay_unpriced_whatever_their_tier():
    row = price_requests([{**claude_request(0), "model": "future-model", "service_tier": "flex"}])[
        0
    ]
    assert row["usd"] is None
    assert row["reasons"] == ["model_price_unavailable"]


def completed_otlp(nanos, **attrs):
    return otlp(
        kind="response.completed",
        nanos=nanos,
        input_token_count="100",
        cached_token_count="20",
        cache_write_token_count="0",
        output_token_count="30",
        reasoning_token_count="5",
        tool_token_count="130",
        **attrs,
    )


def test_codex_rows_record_the_tier_codex_requested():
    native, _ = normalize_rollout(journal())
    standard = summarize_events(native, exit_kind="completed")
    flex = summarize_events(
        native + normalize_otlp(completed_otlp(1, service_tier="flex")), exit_kind="completed"
    )
    assert [r["requested_service_tier"] for r in standard["requests"]] == [None]
    assert [r["requested_service_tier"] for r in flex["requests"]] == ["flex"]
    # Recorded, never repriced: the estimate stays at standard rates.
    assert flex["estimated_cost"]["value"] == standard["estimated_cost"]["value"]
    mixed = summarize_events(
        native
        + normalize_otlp(completed_otlp(1, service_tier="flex"))
        + normalize_otlp(completed_otlp(2, service_tier="priority")),
        exit_kind="completed",
    )
    assert [r["requested_service_tier"] for r in mixed["requests"]] == ["mixed"]


def test_an_unrecognized_codex_tier_is_kept_only_as_unknown():
    [event] = normalize_otlp(completed_otlp(1, service_tier="sk-live-token-lookalike"))
    assert event["attributes"]["service_tier"] == "unknown"
    otel_only = summarize_events([event], exit_kind="completed")
    assert [r["requested_service_tier"] for r in otel_only["requests"]] == ["unknown"]
    assert otel_only["estimated_cost"]["value"] is not None


def test_summary_reports_the_cost_breakdown_beside_the_estimate():
    events, _ = normalize_rollout(journal())
    result = summarize_events(events, exit_kind="completed")
    breakdown = result["cost_breakdown"]
    assert breakdown["completeness"] == result["estimated_cost"]["completeness"]
    assert sum(Decimal(part["usd"]) for part in breakdown["value"].values()) == Decimal(
        result["estimated_cost"]["value"]
    )


@pytest.mark.parametrize(("scenario", "expected"), [("basic", 0), ("descendant", 1)])
def test_codex_subagent_threads_count_threads_beyond_the_main_one(scenario, expected):
    from pathlib import Path

    fixture = Path(__file__).parent / "fixtures" / "karn_observations_codex_0.157.1"
    raw = (fixture / (scenario + ".jsonl")).read_bytes()
    events = [json.loads(line) for line in raw.splitlines()]
    result = summarize_events(events, exit_kind="completed")
    assert result["subagent_threads"] == expected
    assert len(result["subagents"]) == expected
    main = {r["thread_id"] for r in result["requests"]} - {
        row["thread_id"] for row in result["subagents"]
    }
    for row in result["subagents"]:
        own = [r for r in result["requests"] if r["thread_id"] == row["thread_id"]]
        assert row["requests"] == len(own)
        assert row["models"] == sorted({r["model"] for r in own if r["model"]})
    assert len(main) <= 1


def test_subagent_threads_are_missing_without_observations():
    result = summarize_events([], exit_kind="completed")
    assert result["subagent_threads"] is None
    assert result["subagents"] is None


def _otlp_record(thread, **extra):
    attributes = [
        {"key": "event.name", "value": {"stringValue": "codex.sse_event"}},
        {"key": "event.kind", "value": {"stringValue": "response.completed"}},
        {"key": "conversation.id", "value": thread},
        {"key": "input_token_count", "value": {"stringValue": "1"}},
        {"key": "model", "value": {"stringValue": "gpt-5"}},
        {"key": "event.timestamp", "value": {"stringValue": "2026-01-01T00:00:00Z"}},
    ]
    attributes += [{"key": k, "value": v} for k, v in extra.items()]
    return {"attributes": attributes}


def _otlp(*records):
    return {"resourceLogs": [{"scopeLogs": [{"logRecords": list(records)}]}]}


def test_a_boolean_thread_id_is_dropped_and_cannot_fail_collection():
    events = normalize_otlp(
        _otlp(
            _otlp_record({"stringValue": "main"}),
            _otlp_record({"stringValue": "sub"}),
            _otlp_record({"boolValue": True}, model={"boolValue": True}),
        )
    )
    assert [e["thread_id"] for e in events] == ["main", "sub", None]
    assert events[2]["attributes"]["model"] == "gpt-5"  # the boolean duplicate is refused
    result = summarize_events(events, exit_kind="completed")
    assert result["subagent_threads"] == len(result["subagents"]) == 1
    assert result["subagents_truncated"] == 0


def test_subagent_derivation_failure_leaves_the_rows_out_with_a_reason(monkeypatch):
    from silverquillm.karn import observations

    def broken(*arguments):
        raise TypeError("forged")

    monkeypatch.setattr(observations, "subagent_rows", broken)
    events = normalize_otlp(_otlp(_otlp_record({"stringValue": "main"})))
    result = summarize_events(events, exit_kind="completed")
    assert result["subagents"] is None and result["subagent_threads"] is None
    assert result["subagents_reason"] == "subagent_derivation_failed"
    assert result["usage"]["value"] is not None


def test_many_subagent_threads_are_capped_and_summarised_in_linear_time():
    import time

    from silverquillm.karn.observations import SUBAGENT_ROWS_MAX

    events = normalize_otlp(
        _otlp(*(_otlp_record({"stringValue": f"t{i:05d}"}) for i in range(8000)))
    )
    started = time.monotonic()
    result = summarize_events(events, exit_kind="completed")
    assert time.monotonic() - started < 5
    assert len(result["subagents"]) == SUBAGENT_ROWS_MAX
    assert result["subagent_threads"] == 7999
    assert result["subagents_truncated"] == 7999 - SUBAGENT_ROWS_MAX
    assert all(row["requests"] == 1 for row in result["subagents"])


@pytest.mark.parametrize(
    ("version", "child"),
    [
        ("0.157.1", "01a0e3b8-301a-70a0-aaed-0df7042feaad"),
        ("0.159.0", "01a0ee48-3315-7401-b286-80247bea480f"),
    ],
)
def test_a_codex_subagent_row_keeps_the_effort_its_telemetry_requested(version, child):
    from pathlib import Path

    fixture = Path(__file__).parent / "fixtures" / f"karn_observations_codex_{version}"
    events = [json.loads(line) for line in (fixture / "descendant.jsonl").read_bytes().splitlines()]
    result = summarize_events(events, exit_kind="completed")
    assert result["subagents"] == [
        {"thread_id": child, "models": ["gpt-5.4"], "requests": 2, "requested_efforts": ["low"]}
    ]


def _effort_events(**efforts_by_thread):
    records = []
    for thread, efforts in efforts_by_thread.items():
        for effort in efforts:
            records.append(
                _otlp_record({"stringValue": thread}, model_reasoning_effort=effort)
            )
    return normalize_otlp(_otlp(*records))


def test_subagent_efforts_are_the_childs_own_every_level_kept_and_none_when_unseen():
    events = _effort_events(
        a_main=[{"stringValue": "high"}],
        b_child=[{"stringValue": "medium"}, {"stringValue": "low"}, {"stringValue": "low"}],
        c_quiet=[{"intValue": "3"}, {"boolValue": True}, {"stringValue": "bad effort!"}],
    )
    # The parent is the first thread seen; put it first in time.
    for event in events:
        if event["thread_id"] == "a_main":
            event["timestamp_ms"] -= 1000
    rows = {row["thread_id"]: row for row in summarize_events(events, exit_kind="completed")["subagents"]}
    assert set(rows) == {"b_child", "c_quiet"}
    assert rows["b_child"]["requested_efforts"] == ["low", "medium"]  # never the parent's high
    assert rows["c_quiet"]["requested_efforts"] is None  # malformed values are not efforts


def test_subagent_efforts_are_bounded():
    from silverquillm.karn.observations import SUBAGENT_EFFORTS_MAX, subagent_rows

    rows, unlisted = subagent_rows(
        [], ["t"], {"t": [f"e{i:02d}" for i in range(40)] + [3, None, "x" * 300, "3", "High"]}
    )
    assert unlisted == 0
    assert rows[0]["requested_efforts"] == [f"e{i:02d}" for i in range(SUBAGENT_EFFORTS_MAX)]


def codex_call(call, *, millis=6, **payload):
    return record("response_item", {"type": "function_call", "call_id": call, **payload}, millis)


def shell_call(call, command):
    return codex_call(call, name="exec_command", arguments=json.dumps({"cmd": command}))


def script_call(call, script):
    return codex_call(call, type="custom_tool_call", name="exec", input=script)


def executed_code(lines, *otel, reasons=()):
    events, problems = normalize_rollout(lines)
    for payload in otel:
        events += normalize_otlp(payload)
    result = summarize_events(
        events, exit_kind="completed", collection_reasons=[*problems, *reasons]
    )
    return result["executed_code"], events


def test_executed_code_counts_what_shell_calls_ran_and_keeps_no_command():
    measured, events = executed_code(
        [
            *journal(),
            shell_call("call-1", "cat private_card.py"),
            shell_call("call-2", "python3 -m pytest private_card.py; python3 private_card.py"),
            script_call("call-3", "await tools.exec_command({cmd: 'pytest private_card.py'})"),
            codex_call("call-4", name="view_image", arguments="{}"),
        ]
    )
    assert measured == {
        "value": {"commands": 3, "kinds": {"pytest": 2, "python_file": 1}, "unparsed": 0},
        "completeness": "complete",
        "reasons": [],
    }
    assert "private_card" not in json.dumps(events)


def test_a_run_whose_shell_calls_only_read_is_a_complete_zero():
    measured, _ = executed_code([*journal(), shell_call("call-1", "git diff | head")])
    assert measured == {
        "value": {"commands": 0, "kinds": {}, "unparsed": 0},
        "completeness": "complete",
        "reasons": [],
    }


def test_an_unreadable_shell_call_makes_the_executed_code_a_lower_bound():
    measured, _ = executed_code([*journal(), shell_call("call-1", "pytest; $RUNNER x")])
    assert measured["value"] == {"commands": 1, "kinds": {"pytest": 1}, "unparsed": 1}
    assert measured["completeness"] == "partial"
    assert measured["reasons"] == ["shell_call_unparsed"]


def nested_call(call, tool="exec_command", kind="codex.tool_result"):
    return otlp(name=kind, call_id=call, tool_name=tool)


SHELL_SCRIPT = "await tools.exec_command({cmd: 'ls'})"
POLL_SCRIPT = "await tools.write_stdin({session_id: 1, chars: ''})"
LOST = ["otel_tool_call_without_transcript"]
NESTED = {
    "a poll beside a launch": (POLL_SCRIPT, [nested_call("exec-1")], LOST),
    "a poll": (POLL_SCRIPT, [nested_call("exec-1", "write_stdin")], []),
    "a launch beside input": (SHELL_SCRIPT, [nested_call("exec-1", "write_stdin")], LOST),
    "a launch without a call id": (
        SHELL_SCRIPT,
        [otlp(name="codex.tool_result", tool_name="exec_command")],
        LOST,
    ),
    "another tool without a call id": (
        SHELL_SCRIPT,
        [otlp(name="codex.tool_result", tool_name="view_image")],
        [],
    ),
    "accounted for": (SHELL_SCRIPT, [nested_call("exec-1")], []),
    "one call reported twice": (
        SHELL_SCRIPT,
        [nested_call("exec-1", kind="codex.tool_decision"), nested_call("exec-1")],
        [],
    ),
    # A call written once in a loop runs many times, so an excess is no gap.
    "a call in a loop": (
        "for (const n of [1, 2]) " + SHELL_SCRIPT,
        [nested_call("exec-1"), nested_call("exec-2")],
        [],
    ),
    "another tool of a script without a shell call": (
        "await tools.apply_patch(p)",
        [nested_call("exec-1", "apply_patch")],
        [],
    ),
    "a script that makes no shell call": (
        "text(1)",
        [nested_call("exec-1")],
        ["otel_tool_call_without_transcript"],
    ),
    "no script at all": (
        None,
        [nested_call("exec-1")],
        ["otel_tool_call_without_transcript"],
    ),
    "a call outside any script": (
        SHELL_SCRIPT,
        [nested_call("exec-1"), nested_call("call-9")],
        ["otel_tool_call_without_transcript"],
    ),
}


@pytest.mark.parametrize("case", NESTED)
def test_a_nested_shell_call_needs_a_script_that_makes_one(case):
    script, otel, reasons = NESTED[case]
    measured, events = executed_code(
        [*journal(), *([script_call("call-1", script)] if script else [])], *otel
    )
    assert measured["reasons"] == reasons
    assert measured["completeness"] == ("partial" if reasons else "complete")
    replayed = [json.loads(json.dumps(event)) for event in events]
    assert summarize_events(replayed, exit_kind="completed")["executed_code"] == measured


@pytest.mark.parametrize(
    "command, expected",
    [
        ('files=(a.py b.py); cat "${files[@]}"', (0, 1)),
        ("files=($(pytest)); cat a.py", (0, 1)),
        ('cmd=ls; export cmd=pytest; "$cmd"', (0, 1)),
        ('cmd=pytest; export cmd=ls; "$cmd"', (0, 1)),
        ('pytest; cat "${files[@]}"; x=(a)', (1, 1)),
    ],
)
def test_what_the_grammar_leaves_out_is_neither_a_count_nor_a_clean_zero(command, expected):
    measured, events = executed_code([*journal(), shell_call("call-1", command)])
    replayed = [json.loads(json.dumps(event)) for event in events]
    for summary in (measured, summarize_events(replayed, exit_kind="completed")["executed_code"]):
        assert (summary["value"]["commands"], summary["value"]["unparsed"]) == expected
        assert summary["completeness"] == "partial"


@pytest.mark.parametrize(
    "named",
    [{}, {"name": None}, {"name": ["exec_command"]}, {"name": {}}, {"name": ""}, {"name": "a b"}],
)
def test_a_call_without_a_usable_name_leaves_only_the_executed_code_partial(named):
    after = [
        shell_call("call-2", "pytest"),
        record(
            "token_usage_record",
            {"response_id": "response-2", "thread_id": "thread-1", "usage": usage(7)},
            8,
        ),
    ]
    damaged = codex_call("call-1", arguments="{}", **named)
    events, problems = normalize_rollout([*journal(), damaged, *after])
    clean, _ = normalize_rollout([*journal(), codex_call("call-1", name="view_image"), *after])
    assert problems == []
    for rows in (events, [json.loads(json.dumps(event)) for event in events]):
        result = summarize_events(rows, exit_kind="completed")
        expected = summarize_events(clean, exit_kind="completed")
        assert result.pop("executed_code") == {
            "value": {"commands": 1, "kinds": {"pytest": 1}, "unparsed": 1},
            "completeness": "partial",
            "reasons": ["shell_call_unparsed"],
        }
        expected.pop("executed_code")
        assert result == expected
        assert result["usage"]["value"]["input_tokens"] == 107


def test_executed_code_is_missing_without_journals_and_partial_with_an_unread_one():
    events = normalize_otlp(otlp(name="codex.tool_result", call_id="call-1"))
    missing = summarize_events(events, exit_kind="completed")["executed_code"]
    assert missing["value"] is None and missing["completeness"] == "missing"
    measured, _ = executed_code(journal(), reasons=["native_journal_unreadable"])
    assert measured["reasons"] == ["native_journal_unreadable"]


def test_events_from_before_the_classification_are_unknown_not_zero():
    events, _ = normalize_rollout([*journal(), shell_call("call-1", "ls")])
    for event in events:
        event.pop("executed_code", None)
    measured = summarize_events(events, exit_kind="completed")["executed_code"]
    assert measured["completeness"] == "partial"
    assert measured["reasons"] == ["tool_call_not_classified"]


def test_executed_code_changes_no_other_measurement():
    plain, _ = normalize_rollout([*journal(), shell_call("call-1", "ls")])
    running, _ = normalize_rollout([*journal(), shell_call("call-1", "pytest; $X y")])
    first, second = (summarize_events(rows, exit_kind="completed") for rows in (plain, running))
    assert first.pop("executed_code") != second.pop("executed_code")
    assert first == second
