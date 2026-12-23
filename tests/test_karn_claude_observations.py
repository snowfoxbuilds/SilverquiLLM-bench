"""Claude Code accounting from sanitized transcripts, cross-checked by OTel (synthetic data)."""

from __future__ import annotations

import json
import urllib.request
from decimal import Decimal

import pytest

from silverquillm.karn.claude_observations import (
    ClaudeTelemetryCollector,
    claude_usage,
    normalize_claude_otlp,
    normalize_transcript,
    summarize_claude_events,
)
from silverquillm.karn.host import NATIVE_TELEMETRY_ENVIRONMENT
from silverquillm.karn.observations import summarize_events
from silverquillm.monitor.details import record_detail
from silverquillm.monitor.history import run_cost, summarize

SESSION = "0b9c7f6e-1111-4222-8333-944455556666"


def usage(uncached=10, read=4000, written=300, written_1h=100, output=50):
    return {
        "input_tokens": uncached,
        "cache_read_input_tokens": read,
        "cache_creation_input_tokens": written,
        "cache_creation": {
            "ephemeral_5m_input_tokens": written - written_1h,
            "ephemeral_1h_input_tokens": written_1h,
        },
        "output_tokens": output,
        "output_tokens_details": {"thinking_tokens": 7},
        "service_tier": "standard",
        "speed": "standard",
    }


# Synthetic transcripts use a version no real run has used.
SYNTHETIC_VERSION = "2.1.999"


def line(kind, *, sidechain=False, second=0, **fields):
    value = {
        "type": kind,
        "sessionId": SESSION,
        "isSidechain": sidechain,
        "version": SYNTHETIC_VERSION,
        "timestamp": f"2026-09-28T00:00:{second:02}.000Z",
        "uuid": f"00000000-0000-4000-8000-{second:012d}",
        **fields,
    }
    if sidechain:
        value["agentId"] = "a0123456789abcdef"
    return json.dumps(value)


def assistant(message_id, request, blocks, *, stop=None, second=1, sidechain=False, **usage_args):
    rows = []
    for index, block in enumerate(blocks):
        rows.append(
            line(
                "assistant",
                sidechain=sidechain,
                second=second,
                requestId=request,
                message={
                    "id": message_id,
                    "model": "claude-opus-5-5",
                    "content": [block],
                    "stop_reason": stop if index == len(blocks) - 1 else None,
                    "usage": usage(**usage_args),
                },
            )
        )
    return rows


def prompt(second=0):
    return line("user", second=second, message={"role": "user", "content": "private prompt"})


def tool_use(call):
    return {"type": "tool_use", "id": call, "name": "Bash", "input": {"command": "secret"}}


def main_transcript():
    return [
        prompt(),
        *assistant(
            "msg_01", "req_01", [{"type": "thinking"}, tool_use("toolu_01")], stop="tool_use"
        ),
        line(
            "user",
            second=2,
            message={"content": [{"type": "tool_result", "tool_use_id": "toolu_01"}]},
        ),
        *assistant("msg_02", "req_02", [{"type": "text", "text": "done"}], stop="end_turn"),
    ]


def events_of(*transcripts):
    rows = []
    for transcript in transcripts:
        found, problems = normalize_transcript(transcript)
        assert problems == []
        rows += found
    return rows


def test_usage_is_normalized_to_include_cache_reads_and_writes():
    assert claude_usage(usage()) == {
        "input_tokens": 10 + 4000 + 300,
        "cached_input_tokens": 4000,
        "cache_write_input_tokens": 300,
        "cache_write_1h_input_tokens": 100,
        "output_tokens": 50,
        "reasoning_output_tokens": 7,
        "total_tokens": 4360,
    }
    inconsistent = usage()
    inconsistent["cache_creation"]["ephemeral_1h_input_tokens"] = 999
    assert claude_usage(inconsistent)["cache_write_1h_input_tokens"] is None
    assert claude_usage({"input_tokens": 1})["input_tokens"] is None


def test_a_message_split_across_block_lines_counts_once_with_its_tools():
    result = summarize_claude_events(events_of(main_transcript()), exit_kind="completed")
    assert result["agent_turns"]["responses"]["value"] == 2
    assert result["agent_turns"]["tool_calls"]["value"] == 1
    assert result["usage"]["value"]["input_tokens"] == 2 * 4310
    assert result["cost_breakdown"]["value"]["cache_write_1h"]["tokens"] == 200
    assert sum(Decimal(p["usd"]) for p in result["cost_breakdown"]["value"].values()) == Decimal(
        result["estimated_cost"]["value"]
    )


def test_any_claude_code_version_counts_as_complete():
    for version in (SYNTHETIC_VERSION, "2.1.318"):
        events = events_of(main_transcript())
        for event in events:
            if event["kind"] == "session":
                event["native_version"] = version
        result = summarize_claude_events(events, exit_kind="completed")
        assert result["estimated_cost"]["completeness"] == "complete", version
        assert result["estimated_cost"]["reasons"] == []


def test_a_run_with_no_observed_version_is_partial():
    events = events_of(main_transcript())
    for event in events:
        if event["kind"] == "session":
            event["native_version"] = None
    result = summarize_claude_events(events, exit_kind="completed")
    assert result["estimated_cost"]["completeness"] == "partial"
    assert result["estimated_cost"]["reasons"] == ["native_version_unknown"]


def test_subagent_transcripts_add_their_own_responses_and_tools():
    child = [
        line("user", sidechain=True, message={"content": "task"}),
        *assistant(
            "msg_c1", "req_c1", [tool_use("toolu_c1")], stop="tool_use", sidechain=True, second=3
        ),
    ]
    result = summarize_claude_events(events_of(main_transcript(), child), exit_kind="completed")
    assert result["agent_turns"]["responses"]["value"] == 3
    assert result["agent_turns"]["tool_calls"]["value"] == 2
    assert result["coverage"]["native_threads"] == 2
    assert "native_turn_not_completed" not in result["agent_turns"]["total"]["reasons"]


def test_an_unfinished_main_thread_is_not_a_completed_turn():
    transcript = [prompt(), *assistant("msg_01", "req_01", [tool_use("toolu_t")], stop="tool_use")]
    result = summarize_claude_events(events_of(transcript), exit_kind="completed")
    assert "native_turn_not_completed" in result["agent_turns"]["total"]["reasons"]


def test_synthetic_error_messages_are_not_model_responses():
    transcript = main_transcript() + [
        line(
            "assistant",
            second=5,
            message={"id": "msg_x", "model": "<synthetic>", "content": [], "usage": usage()},
        )
    ]
    result = summarize_claude_events(events_of(transcript), exit_kind="completed")
    assert result["agent_turns"]["responses"]["value"] == 2


@pytest.mark.parametrize(
    "hostile",
    [
        "[" * 100000 + "]" * 100000,
        json.dumps(
            {"type": "assistant", "sessionId": SESSION, "message": {"id": "m", "content": 5}}
        ),
        json.dumps(
            {"type": "assistant", "sessionId": SESSION, "message": {"id": "m", "stop_reason": []}}
        ),
        json.dumps({"type": "assistant", "sessionId": SESSION, "message": {"id": "m", "usage": 1}}),
    ],
)
def test_a_hostile_transcript_line_cannot_break_accounting(hostile):
    rows, _ = normalize_transcript([*main_transcript(), hostile])
    result = summarize_claude_events(rows, exit_kind="completed")
    assert result["agent_turns"]["tool_calls"]["value"] == 1


def test_non_finite_otel_costs_are_dropped_or_flagged():
    [event] = normalize_claude_otlp(otlp(request_id="req_r", cost_usd=float("inf")))
    assert "cost_usd" not in event["attributes"]
    flagged = api_request("req_01", cost_usd="NaN") + api_request("req_02")
    result = summarize_claude_events(events_of(main_transcript()) + flagged, exit_kind="completed")
    assert "otel_cost_malformed" in result["estimated_cost"]["reasons"]


@pytest.mark.parametrize("cost", ["1E+1000000", "9E+999999"])
def test_an_absurd_otel_cost_is_flagged_not_raised_or_expanded(cost):
    otel = api_request("req_01", cost_usd=cost) + api_request("req_02")
    result = summarize_claude_events(events_of(main_transcript()) + otel, exit_kind="completed")
    assert "otel_cost_malformed" in result["estimated_cost"]["reasons"]
    assert result["coverage"]["native_reported_cost_usd"] == "0.0123"


def test_a_boolean_otel_cost_is_not_read_as_one_dollar():
    [event] = normalize_claude_otlp(
        {
            "resourceLogs": [
                {
                    "scopeLogs": [
                        {
                            "logRecords": [
                                {
                                    "attributes": [
                                        {
                                            "key": "event.name",
                                            "value": {"stringValue": "api_request"},
                                        },
                                        {"key": "request_id", "value": {"stringValue": "req_01"}},
                                        {"key": "cost_usd", "value": {"boolValue": True}},
                                    ]
                                }
                            ]
                        }
                    ]
                }
            ]
        }
    )
    result = summarize_claude_events(
        events_of(main_transcript()) + [event] + api_request("req_02"), exit_kind="completed"
    )
    assert "otel_cost_malformed" in result["estimated_cost"]["reasons"]
    assert result["coverage"]["native_reported_cost_usd"] == "0.0123"


def test_unescaped_unicode_line_separators_in_content_do_not_split_records(tmp_path):
    # JSON.stringify leaves U+2028, U+2029 and U+0085 raw; only "\n" ends a transcript line.
    text = {"type": "text", "text": "a b c\x85d"}
    transcript = [prompt(), *assistant("msg_01", "req_01", [text], stop="end_turn")]
    session = tmp_path / "work/projects/-workspace"
    session.mkdir(parents=True)
    (session / (SESSION + ".jsonl")).write_text(
        "\n".join(json.dumps(json.loads(row), ensure_ascii=False) for row in transcript) + "\n"
    )
    with ClaudeTelemetryCollector(tmp_path / "run") as collector:
        collector.harvest_native(tmp_path / "work")
        result = collector.finalize(exit_kind="completed")
    assert result["agent_turns"]["responses"]["value"] == 1
    assert "native_record_malformed" not in result["usage"]["reasons"]


def test_a_pathologically_deep_projects_tree_marks_the_harvest_incomplete(tmp_path):
    from .test_karn_claude_login import nest

    work = tmp_path / "work"
    session = work / "projects/-workspace"
    session.mkdir(parents=True)
    (session / (SESSION + ".jsonl")).write_text("\n".join(main_transcript()))
    nest(session, 1200)
    with ClaudeTelemetryCollector(tmp_path / "run") as collector:
        collector.harvest_native(work)
        result = collector.finalize(exit_kind="completed")
    assert "native_journal_size_limit" in result["usage"]["reasons"]


def otlp(name="claude_code.api_request", **attrs):
    values = {
        "event.name": name,
        "event.timestamp": "2026-09-28T00:00:09.000Z",
        "session.id": SESSION,
        "app.version": SYNTHETIC_VERSION,
        "model": "claude-opus-5-5",
        "user.email": "person@example.com",
        "organization.id": "org-secret",
        "prompt": "private prompt",
        **attrs,
    }
    attributes = []
    for key, value in values.items():
        if isinstance(value, float):
            attributes.append({"key": key, "value": {"doubleValue": value}})
        else:
            attributes.append({"key": key, "value": {"stringValue": str(value)}})
    return {"resourceLogs": [{"scopeLogs": [{"logRecords": [{"attributes": attributes}]}]}]}


def api_request(request, source="repl_main_thread", **overrides):
    values = {
        "request_id": request,
        "query_source": source,
        "input_tokens": "10",
        "cache_read_tokens": "4000",
        "cache_creation_tokens": "300",
        "output_tokens": "50",
        "cost_usd": 0.0123,
        **overrides,
    }
    return normalize_claude_otlp(otlp(**values))


def test_otel_normalization_keeps_accounting_and_drops_identity_and_content():
    [event] = api_request("req_01")
    assert event["kind"] == "claude_code.api_request"
    assert event["thread_id"] == SESSION
    assert event["attributes"]["cost_usd"] == "0.0123"
    assert not {"user.email", "organization.id", "prompt"} & set(event["attributes"])
    assert normalize_claude_otlp(otlp(name="api_request", request_id="req_r"))[0]["kind"] == (
        "claude_code.api_request"
    )
    assert normalize_claude_otlp(otlp(name="claude_code.user_prompt")) == []


def test_a_compaction_request_is_priced_from_otel_and_counted_once():
    transcript = main_transcript() + [
        line("system", second=4, subtype="compact_boundary", compactMetadata={"preTokens": 9})
    ]
    native = events_of(transcript)
    without = summarize_claude_events(native, exit_kind="completed")
    assert without["agent_turns"]["responses"]["value"] == 3
    assert "compaction_usage_unavailable" in without["estimated_cost"]["reasons"]
    otel = (
        api_request("req_01")
        + api_request("req_02")
        + api_request("req_c", "compact", cache_creation_tokens="0")
    )
    both = summarize_claude_events(native + otel, exit_kind="completed")
    assert both["agent_turns"]["responses"]["value"] == 3
    assert "compaction_usage_unavailable" not in both["estimated_cost"]["reasons"]
    compaction = next(r for r in both["requests"] if r["compaction"])
    assert compaction["usage"]["input_tokens"] == 4010
    assert both["coverage"]["native_reported_cost_usd"] == "0.0369"


def test_a_compaction_at_otel_normal_speed_is_priced_as_standard():
    # Claude Code's OTel names the API's "standard" speed "normal".
    transcript = main_transcript() + [line("system", second=4, subtype="compact_boundary")]
    otel = api_request("req_01") + api_request("req_02")
    otel += api_request("req_c", "compact", cache_creation_tokens="0", speed="normal")
    result = summarize_claude_events(events_of(transcript) + otel, exit_kind="completed")
    compaction = next(
        row for row in result["request_prices"] if row["response_id"].startswith("otel:")
    )
    assert compaction["usd"] is not None, compaction["reasons"]
    fast = summarize_claude_events(
        events_of(transcript)
        + otel[:2]
        + api_request("req_c", "compact", cache_creation_tokens="0", speed="fast"),
        exit_kind="completed",
    )
    # Fast is recorded on the request and priced at standard rates, like every tier.
    assert fast["estimated_cost"]["value"] == result["estimated_cost"]["value"]
    assert {r["speed"] for r in fast["requests"] if r["compaction"]} == {"fast"}


def test_an_otel_compaction_without_a_transcript_boundary_is_flagged():
    native = events_of(main_transcript())
    otel = api_request("req_01") + api_request("req_02")
    otel += api_request("req_c", "compact", input_tokens="999999", output_tokens="999999")
    result = summarize_claude_events(native + otel, exit_kind="completed")
    assert "otel_compaction_without_boundary" in result["usage"]["reasons"]


def test_otel_cross_check_flags_requests_missing_from_either_stream():
    native = events_of(main_transcript())
    result = summarize_claude_events(native + api_request("req_01"), exit_kind="completed")
    assert "otel_missing_native_request" in result["usage"]["reasons"]
    extra = summarize_claude_events(
        native + api_request("req_01") + api_request("req_02") + api_request("req_99"),
        exit_kind="completed",
    )
    assert "native_usage_unavailable_for_request" in extra["usage"]["reasons"]
    assert extra["agent_turns"]["responses"]["value"] == 3


def reconciled(*otel):
    return summarize_claude_events(
        events_of(main_transcript()) + [e for group in otel for e in group],
        exit_kind="completed",
    )


def test_agreeing_streams_are_complete():
    agreed = reconciled(api_request("req_01"), api_request("req_02"))
    native_only = summarize_claude_events(events_of(main_transcript()), exit_kind="completed")
    for key in ("usage", "estimated_cost", "cost_breakdown"):
        assert agreed[key]["completeness"] == "complete", agreed[key]["reasons"]
        assert agreed[key]["value"] == native_only[key]["value"]


@pytest.mark.parametrize(
    "field",
    ["input_tokens", "cache_read_tokens", "cache_creation_tokens", "output_tokens"],
)
def test_a_token_field_otel_disagrees_on_keeps_native_values_but_is_partial(field):
    expected = reconciled(api_request("req_01"), api_request("req_02"))
    result = reconciled(api_request("req_01", **{field: "7"}), api_request("req_02"))
    for key in ("usage", "estimated_cost", "cost_breakdown"):
        assert result[key]["value"] == expected[key]["value"]
        assert result[key]["completeness"] == "partial"
        assert "otel_usage_conflicts_with_native" in result[key]["reasons"]
    assert result["requests"] == expected["requests"]


def test_a_model_otel_disagrees_on_is_flagged():
    result = reconciled(api_request("req_01", model="claude-haiku-4-5"), api_request("req_02"))
    assert "otel_model_conflicts_with_native" in result["usage"]["reasons"]
    assert {r["model"] for r in result["requests"]} == {"claude-opus-5-5"}


@pytest.mark.parametrize(
    "field",
    ["input_tokens", "cache_read_tokens", "cache_creation_tokens", "output_tokens", "model"],
)
def test_a_field_missing_from_otel_leaves_the_comparison_unavailable(field):
    [event] = api_request("req_01")
    del event["attributes"][field]
    result = reconciled([event], api_request("req_02"))
    assert result["usage"]["completeness"] == "partial"
    reason = (
        "otel_model_comparison_unavailable"
        if field == "model"
        else ("otel_usage_comparison_unavailable")
    )
    assert reason in result["usage"]["reasons"]


def test_a_transcript_response_without_a_request_id_cannot_be_reconciled():
    transcript = [
        row.replace('"requestId": "req_02", ', "") if '"req_02"' in row else row
        for row in main_transcript()
    ]
    events = events_of(transcript) + api_request("req_01") + api_request("req_02")
    result = summarize_claude_events(events, exit_kind="completed")
    assert "otel_usage_comparison_unavailable" in result["usage"]["reasons"]


@pytest.mark.parametrize("first", [True, False])
def test_a_request_id_reused_by_a_second_response_is_flagged(first):
    extra = assistant("msg_00", "req_01", [{"type": "text"}], uncached=99999, output=77777)
    body = main_transcript()
    transcript = [body[0], *extra, *body[1:]] if first else [*body, *extra]
    events = events_of(transcript) + api_request("req_01") + api_request("req_02")
    result = summarize_claude_events(events, exit_kind="completed")
    assert result["usage"]["completeness"] == "partial"
    assert "native_request_identity_reused" in result["usage"]["reasons"]
    assert "otel_usage_conflicts_with_native" in result["usage"]["reasons"]


def test_a_malformed_retained_response_degrades_instead_of_crashing():
    events = events_of(main_transcript()) + api_request("req_01") + api_request("req_02")
    for event in events:
        if event["kind"] == "response":
            del event["usage"]["output_tokens"]
    result = summarize_events(events, exit_kind="interrupted", adapter="claude")
    assert "otel_usage_comparison_unavailable" in result["usage"]["reasons"]


def test_duplicate_observations_reconcile_once_each():
    otel = api_request("req_01") + api_request("req_02")
    repeated = [dict(e, id=e["id"] + "-again") for e in api_request("req_01")]
    native = events_of(main_transcript())
    result = summarize_claude_events(
        native + native + otel + otel + repeated, exit_kind="completed"
    )
    assert result["usage"]["completeness"] == "complete", result["usage"]["reasons"]
    assert result["agent_turns"]["responses"]["value"] == 2
    conflicting = [dict(e, id=e["id"] + "-again") for e in api_request("req_01", output_tokens="1")]
    flagged = summarize_claude_events(native + otel + conflicting, exit_kind="completed")
    assert "otel_usage_conflicts_with_native" in flagged["usage"]["reasons"]
    assert flagged["usage"]["value"] == result["usage"]["value"]


def test_recovery_summaries_reconcile_the_same_way():
    events = (
        events_of(main_transcript())
        + api_request("req_01", output_tokens="1")
        + api_request("req_02")
    )
    recovered = summarize_events(events, exit_kind="interrupted", adapter="claude")
    assert "otel_usage_conflicts_with_native" in recovered["usage"]["reasons"]
    assert recovered == summarize_claude_events(events, exit_kind="interrupted")


def test_an_otel_tool_result_joins_the_transcript_call_by_id():
    native = events_of(main_transcript())
    otel = normalize_claude_otlp(
        otlp(name="claude_code.tool_result", tool_use_id="toolu_01", tool_name="Bash")
    )
    joined = summarize_claude_events(native + otel, exit_kind="completed")
    assert joined["agent_turns"]["tool_calls"]["value"] == 1
    assert "otel_tool_call_without_transcript" not in joined["agent_turns"]["total"]["reasons"]
    otel += normalize_claude_otlp(otlp(name="claude_code.tool_result", tool_use_id="toolu_09"))
    result = summarize_claude_events(native + otel, exit_kind="completed")
    # A call only OTel saw still counts, and the gap in the transcript is visible.
    assert result["agent_turns"]["tool_calls"]["value"] == 2
    assert "otel_tool_call_without_transcript" in result["agent_turns"]["total"]["reasons"]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("sessionId", "sk-ant-oat01-secret"),
        ("requestId", "req_abc def"),
        ("model", "claude-opus-5-5 sk-ant-secret"),
        ("version", "2.1.284-sk-ant"),
    ],
)
def test_a_transcript_label_without_its_real_shape_is_dropped_and_flagged(field, value):
    lines = main_transcript()
    # The session and version come from the first record; request and model from a response.
    index = 0 if field in ("sessionId", "version") else 1
    record = json.loads(lines[index])
    if field == "model":
        record["message"]["model"] = value
    else:
        record[field] = value
    lines[index] = json.dumps(record)
    rows, problems = normalize_transcript(lines)
    assert "native_label_rejected" in problems
    assert value not in json.dumps(rows)


def test_a_tool_label_without_its_real_shape_is_dropped_and_flagged():
    block = {"type": "tool_use", "id": "toolu_ok", "name": "sk-ant-oat01 secret"}
    transcript = [prompt(), *assistant("msg_01", "req_01", [block], stop="end_turn")]
    rows, problems = normalize_transcript(transcript)
    assert "native_label_rejected" in problems
    assert next(r for r in rows if r["kind"] == "tool_call")["tool_name"] == "tool_use"
    bad_id = {"type": "tool_use", "id": "sk-ant-oat01-secret", "name": "Bash"}
    rows, problems = normalize_transcript(
        [prompt(), *assistant("msg_01", "req_01", [bad_id], stop="end_turn")]
    )
    assert "sk-ant" not in json.dumps(rows)
    assert "native_tool_identity_missing" in problems


def test_otel_labels_without_their_real_shape_are_dropped_and_flagged(tmp_path):
    payload = otlp(
        request_id="req_ok",
        tool_name="sk-ant-oat01-secret",
        query_source="agent:sk-ant-secret",
        speed="warp",
    )
    problems = []
    [event] = normalize_claude_otlp(payload, problems)
    assert "tool_name" not in event["attributes"]
    assert "speed" not in event["attributes"]
    assert event["attributes"]["query_source"] == "other"
    assert problems
    with ClaudeTelemetryCollector(tmp_path / "run") as collector:
        collector.ingest_otlp(payload)
        assert "otel_label_rejected" in collector.reasons
    assert "sk-ant" not in (tmp_path / "run/observations.events.jsonl").read_text()


def test_an_api_request_without_a_shaped_cost_is_flagged():
    otel = api_request("req_01", cost_usd="12 dollars") + api_request("req_02")
    result = summarize_claude_events(events_of(main_transcript()) + otel, exit_kind="completed")
    assert "otel_cost_malformed" in result["estimated_cost"]["reasons"]


def test_summaries_dispatch_on_the_recorded_adapter():
    native = events_of(main_transcript())
    assert summarize_events(native, exit_kind="completed", adapter="claude") == (
        summarize_claude_events(native, exit_kind="completed")
    )


def test_harvest_reads_transcripts_only_and_never_credentials_or_links(tmp_path):
    work = tmp_path / "work"
    session = work / "projects/-workspace"
    (session / SESSION / "subagents").mkdir(parents=True)
    (session / (SESSION + ".jsonl")).write_text("\n".join(main_transcript()))
    (session / SESSION / "subagents/agent-a.meta.json").write_text("{}")
    (work / ".credentials.json").write_text('{"claudeAiOauth": {"accessToken": "secret"}}')
    outside = tmp_path / "outside.jsonl"
    outside.write_text("\n".join(main_transcript()))
    (session / "linked.jsonl").symlink_to(outside)
    with ClaudeTelemetryCollector(tmp_path / "run") as collector:
        collector.harvest_native(work)
        result = collector.finalize(exit_kind="completed")
    assert result["agent_turns"]["responses"]["value"] == 2
    retained = (tmp_path / "run/observations.events.jsonl").read_text()
    assert "secret" not in retained and "private prompt" not in retained


def test_a_missing_projects_tree_is_explicit(tmp_path):
    with ClaudeTelemetryCollector(tmp_path / "run") as collector:
        collector.harvest_native(tmp_path / "work")
        result = collector.finalize(exit_kind="completed")
    assert result["usage"]["value"] is None
    assert "native_sessions_unavailable" in result["usage"]["reasons"]


def test_the_receiver_ingests_claude_code_otlp_json(tmp_path):
    with ClaudeTelemetryCollector(tmp_path / "run") as collector:
        body = json.dumps(otlp(request_id="req_01", input_tokens="1")).encode()
        request = urllib.request.Request(
            collector.endpoint,
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            assert response.status == 200
        assert [e["kind"] for e in collector.events] == ["claude_code.api_request"]


def qualification():
    import importlib.util
    from pathlib import Path

    path = Path(__file__).parents[1] / "silverquillm/tools/qualify_claude_telemetry.py"
    spec = importlib.util.spec_from_file_location("qualify_claude_telemetry", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.qualify


def raw_events(*groups):
    return "\n".join(json.dumps(e, sort_keys=True) for group in groups for e in group).encode()


def test_a_run_whose_streams_agree_qualifies_its_version():
    tool = normalize_claude_otlp(otlp(name="claude_code.tool_result", tool_use_id="toolu_01"))
    otel = api_request("req_01", cache_creation_tokens="300", input_tokens="10")
    otel += api_request("req_02", cache_creation_tokens="300", input_tokens="10")
    proof = qualification()(raw_events(events_of(main_transcript()), otel, tool))
    assert proof["mismatches"] == []
    assert proof["qualified"] is True
    assert proof["native_binary"] == "claude-code " + SYNTHETIC_VERSION


def test_disagreeing_token_counts_do_not_qualify():
    otel = api_request("req_01", cache_creation_tokens="0") + api_request("req_02")
    proof = qualification()(raw_events(events_of(main_transcript()), otel))
    assert proof["qualified"] is False
    assert {m["check"] for m in proof["mismatches"]} >= {"usage_agrees", "tool_calls_agree"}


def test_every_committed_claude_proof_replays():
    import hashlib
    from pathlib import Path

    fixtures = sorted((Path(__file__).parent / "fixtures").glob("karn_observations_claude_*"))
    assert fixtures
    for fixture in fixtures:
        proof = json.loads((fixture / "qualification.json").read_text())
        raw = (fixture / "events.jsonl").read_bytes()
        assert hashlib.sha256(raw).hexdigest() == proof["events_sha256"]
        assert qualification()(raw) == proof


def test_the_exporter_environment_is_allowlisted_and_never_logs_prompts(tmp_path):
    with ClaudeTelemetryCollector(tmp_path / "run") as collector:
        environment = collector.otel_environment("http://10.0.0.2:3128/v1/logs")
        with pytest.raises(ValueError):
            collector.otel_environment("file:///etc/passwd")
    assert set(environment) <= NATIVE_TELEMETRY_ENVIRONMENT
    assert environment["OTEL_EXPORTER_OTLP_LOGS_ENDPOINT"] == "http://10.0.0.2:3128/v1/logs"
    for gate in (
        "OTEL_LOG_USER_PROMPTS",
        "OTEL_LOG_ASSISTANT_RESPONSES",
        "OTEL_LOG_TOOL_DETAILS",
        "OTEL_LOG_TOOL_CONTENT",
        "OTEL_LOG_RAW_API_BODIES",
        "OTEL_LOG_MANAGED_SETTINGS",
        "CLAUDE_CODE_ENHANCED_TELEMETRY_BETA",
    ):
        assert environment[gate] == "0"
    assert environment["OTEL_EXPORTER_OTLP_LOGS_PROTOCOL"] == "http/json"


HAIKU_FIXTURE = "karn_observations_claude_2.1.284"


def haiku_events():
    from pathlib import Path

    raw = (Path(__file__).parent / "fixtures" / HAIKU_FIXTURE / "events.jsonl").read_text()
    return [json.loads(line) for line in raw.splitlines() if line.strip()]


def first(events, kind):
    return next(e for e in events if e["kind"] == kind)


def verdict(events):
    proof = qualification()(raw_events(events))
    return proof["qualified"], {m["check"] for m in proof["mismatches"]}, proof


def test_the_unaltered_haiku_fixture_qualifies():
    assert verdict(haiku_events())[:2] == (True, set())


def test_a_conflicting_model_does_not_qualify():
    events = haiku_events()
    first(events, "claude_code.api_request")["attributes"]["model"] = "claude-opus-5-5"
    qualified, checks, proof = verdict(events)
    assert not qualified and checks == {"model_agrees"}
    [mismatch] = proof["mismatches"]
    assert mismatch["transcript"] == "claude-haiku-4-5-20251001"
    assert mismatch["otel"] == "claude-opus-5-5"


@pytest.mark.parametrize("side", ["transcript", "otel"])
def test_a_missing_model_does_not_qualify(side):
    events = haiku_events()
    if side == "otel":
        del first(events, "claude_code.api_request")["attributes"]["model"]
    else:
        first(events, "response")["model"] = None
    qualified, checks, proof = verdict(events)
    assert not qualified and checks == {"model_comparable"}
    assert proof["mismatches"][0]["missing"] == side


@pytest.mark.parametrize(
    ("side", "field", "attribute"),
    [
        ("otel", "input_tokens", "input_tokens"),
        ("otel", "cached_input_tokens", "cache_read_tokens"),
        ("otel", "cache_write_input_tokens", "cache_creation_tokens"),
        ("otel", "output_tokens", "output_tokens"),
        ("transcript", "input_tokens", None),
        ("transcript", "cached_input_tokens", None),
        ("transcript", "cache_write_input_tokens", None),
        ("transcript", "output_tokens", None),
    ],
)
def test_a_missing_shared_token_field_does_not_qualify(side, field, attribute):
    events = haiku_events()
    if side == "otel":
        del first(events, "claude_code.api_request")["attributes"][attribute]
    else:
        first(events, "response")["usage"][field] = None
    qualified, checks, proof = verdict(events)
    assert not qualified and checks == {"usage_comparable"}
    assert {(m["field"], m["missing"]) for m in proof["mismatches"]} >= {(field, side)}


def test_two_transcript_responses_sharing_a_request_id_do_not_qualify():
    events = haiku_events()
    response = first(events, "response")
    events.append(dict(response, id="response:msg_forged", response_id="msg_forged"))
    qualified, checks, _ = verdict(events)
    assert not qualified and "native_request_ids_unique" in checks


@pytest.mark.parametrize("forged_first", [True, False])
def test_conflicting_otel_duplicates_do_not_qualify_in_either_order(forged_first):
    events = haiku_events()
    report = first(events, "claude_code.api_request")
    forged = json.loads(json.dumps(report))
    forged["id"] = "otel:forged"
    forged["attributes"]["output_tokens"] = "1"
    at = events.index(report)
    events.insert(at if forged_first else at + 1, forged)
    qualified, checks, _ = verdict(events)
    assert not qualified
    assert {"otel_observations_agree", "usage_agrees"} <= checks


def test_agreeing_duplicates_still_qualify():
    events = haiku_events()
    report = first(events, "claude_code.api_request")
    events.append(dict(report, id="otel:reexported", observed_ns=1))
    events.append(first(events, "response"))
    qualified, checks, proof = verdict(events)
    assert (qualified, checks) == (True, set())
    assert proof["usage"] == verdict(haiku_events())[2]["usage"]


def test_an_otherwise_valid_unqualified_version_qualifies():
    events = haiku_events()
    for event in events:
        if event["kind"] == "session":
            event["native_version"] = "2.1.300"
        if event["source"] == "otel" and "app.version" in event["attributes"]:
            event["attributes"]["app.version"] = "2.1.300"
    qualified, checks, proof = verdict(events)
    assert (qualified, checks) == (True, set())
    assert proof["native_binary"] == "claude-code 2.1.300"
    assert proof["usage"]["completeness"] == "complete"


@pytest.mark.parametrize("valid", [True, False])
def test_the_cli_exits_nonzero_for_evidence_that_does_not_qualify(tmp_path, valid):
    import subprocess
    import sys
    from pathlib import Path

    events = haiku_events()
    if not valid:
        first(events, "claude_code.api_request")["attributes"]["model"] = "claude-opus-5-5"
    (tmp_path / "observations.events.jsonl").write_bytes(raw_events(events))
    script = Path(__file__).parents[1] / "silverquillm/tools/qualify_claude_telemetry.py"
    result = subprocess.run(
        [sys.executable, str(script), str(tmp_path), "--out", str(tmp_path / "proof.json")],
        capture_output=True,
        check=False,
    )
    assert result.returncode == (0 if valid else 1)
    assert json.loads((tmp_path / "proof.json").read_text())["qualified"] is valid


def test_a_repeated_otel_only_request_counts_once_and_a_conflict_is_flagged():
    transcript = main_transcript() + [line("system", second=4, subtype="compact_boundary")]
    otel = api_request("req_01") + api_request("req_02")
    [compaction] = api_request("req_c", "compact", cache_creation_tokens="0")
    again = dict(compaction, id=compaction["id"] + "-again")
    once = summarize_claude_events(
        events_of(transcript) + otel + [compaction], exit_kind="completed"
    )
    twice = summarize_claude_events(
        events_of(transcript) + otel + [compaction, again], exit_kind="completed"
    )
    assert twice["usage"] == once["usage"]
    assert twice["agent_turns"] == once["agent_turns"]
    assert (
        twice["coverage"]["native_reported_cost_usd"]
        == once["coverage"]["native_reported_cost_usd"]
    )
    [forged] = api_request("req_c", "compact", cache_creation_tokens="0", output_tokens="9")
    conflicted = summarize_claude_events(
        events_of(transcript) + otel + [compaction, forged], exit_kind="completed"
    )
    assert "otel_request_observations_conflict" in conflicted["usage"]["reasons"]
    assert conflicted["usage"]["value"] == once["usage"]["value"]


def test_transcript_responses_without_ids_are_unconfirmed_even_without_otel_requests():
    transcript = [
        row.replace('"requestId": "req_0', '"noRequestId": "req_0') for row in main_transcript()
    ]
    tool = normalize_claude_otlp(otlp(name="claude_code.tool_result", tool_use_id="toolu_01"))
    result = summarize_claude_events(events_of(transcript) + tool, exit_kind="completed")
    assert "otel_usage_comparison_unavailable" in result["usage"]["reasons"]


@pytest.mark.parametrize(
    ("field", "values"),
    [
        ("speed", ("normal", "fast")),
        ("query_source", ("compact", "repl_main_thread")),
        ("cost_usd", (0.0001, 5.0)),
    ],
)
def test_repeated_otel_reports_differing_in_any_field_are_flagged(field, values):
    transcript = main_transcript() + [line("system", second=4, subtype="compact_boundary")]
    otel = api_request("req_01") + api_request("req_02")
    base = {"cache_creation_tokens": "0"}
    first_value, second_value = values
    [one] = api_request("req_c", "compact", **{**base, field: first_value})
    [two] = api_request("req_c", "compact", **{**base, field: second_value})
    result = summarize_claude_events(
        events_of(transcript) + otel + [one, two], exit_kind="completed"
    )
    assert "otel_request_observations_conflict" in result["usage"]["reasons"]


def test_subagent_threads_count_sidechain_transcripts_only():
    main = summarize_claude_events(events_of(main_transcript()), exit_kind="completed")
    assert main["subagent_threads"] == 0
    child = assistant(
        "msg_09", "req_09", [{"type": "text"}], sidechain=True, stop="end_turn", second=3
    )
    both = summarize_claude_events(events_of(main_transcript(), child), exit_kind="completed")
    assert both["subagent_threads"] == 1
    assert main["subagents"] == []
    [row] = both["subagents"]
    own = [r for r in both["requests"] if r["thread_id"] == row["thread_id"]]
    assert row["requests"] == len(own) == 1
    assert row["models"] == sorted({r["model"] for r in own if r["model"]})
    # Claude's telemetry shows no subagent's requested effort.
    assert row["requested_efforts"] is None
    # An observation, not a reason: the child adds no incompleteness of its own.
    assert set(both["usage"]["reasons"]) == set(main["usage"]["reasons"])


def table_priced(*requests):
    """``api_request`` events each reporting the price table's own figure for its request."""
    native = summarize_claude_events(events_of(main_transcript()), exit_kind="completed")
    prices = {row["response_id"]: row["usd"] for row in native["request_prices"]}
    by_request = {"req_01": prices["msg_01"], "req_02": prices["msg_02"]}
    return [api_request(request, cost_usd=float(by_request[request])) for request in requests]


def test_claude_codes_reported_cost_is_recorded_beside_the_estimate():
    result = reconciled(*table_priced("req_01", "req_02"))
    assert result["reported_cost"]["completeness"] == "complete", result["reported_cost"]
    assert Decimal(result["reported_cost"]["value"]) == Decimal(result["estimated_cost"]["value"])
    assert result["reported_cost"]["value"] == result["coverage"]["native_reported_cost_usd"]
    assert result["cost_warnings"] == []
    reported = {row["response_id"]: row["usd"] for row in result["request_reported_costs"]}
    priced = {row["response_id"]: row["usd"] for row in result["request_prices"]}
    assert {k: Decimal(v) for k, v in reported.items()} == {
        k: Decimal(v) for k, v in priced.items()
    }


def test_a_reported_cost_that_differs_from_a_complete_estimate_stays_complete_with_a_warning():
    result = reconciled(api_request("req_01", cost_usd=5.0), api_request("req_02", cost_usd=5.0))
    assert result["estimated_cost"]["completeness"] == "complete"
    assert result["reported_cost"]["value"] == "10.0"
    assert result["reported_cost"]["completeness"] == "complete", result["reported_cost"]
    assert result["cost_warnings"] == ["reported_cost_disagrees_with_estimate"]


def test_a_model_missing_from_the_price_table_still_has_its_reported_cost():
    events = events_of(main_transcript()) + api_request("req_01") + api_request("req_02")
    for event in events:
        if event["kind"] == "response":
            event["model"] = "claude-unpriced-9"
        if event["source"] == "otel":
            event["attributes"]["model"] = "claude-unpriced-9"
    result = summarize_claude_events(events, exit_kind="completed")
    assert result["estimated_cost"]["value"] is None
    assert "model_price_unavailable" in result["estimated_cost"]["reasons"]
    assert result["reported_cost"] == {
        "value": "0.0246",
        "completeness": "complete",
        "reasons": [],
    }
    assert result["run_cost"] == {**result["reported_cost"], "source": "reported"}
    assert result["cost_verification"] == {
        "requests_checked": 0,
        "requests_unchecked": 2,
        "requests_disagreeing": 0,
    }
    assert result["cost_warnings"] == ["reported_cost_unverified"]


def one_request_unpriced(*otel):
    """The main transcript and each ``otel`` request's events, with request ``req_02`` on a
    model the table lacks."""
    events = events_of(main_transcript()) + [e for events in otel for e in events]
    for event in events:
        attributes = event.get("attributes") or {}
        if event.get("request_id") == "req_02" and event["kind"] == "response":
            event["model"] = "claude-unpriced-9"
        if attributes.get("request_id") == "req_02":
            attributes["model"] = "claude-unpriced-9"
    return summarize_claude_events(events, exit_kind="completed")


def test_the_estimate_checks_each_request_it_prices_when_others_are_unpriced():
    result = one_request_unpriced(*table_priced("req_01"), api_request("req_02"))
    assert "model_price_unavailable" in result["estimated_cost"]["reasons"]
    assert result["run_cost"]["source"] == "reported"
    assert result["cost_verification"] == {
        "requests_checked": 1,
        "requests_unchecked": 1,
        "requests_disagreeing": 0,
    }
    assert result["cost_warnings"] == []


def test_a_priced_request_that_disagrees_warns_although_the_estimate_is_partial():
    result = one_request_unpriced(api_request("req_01", cost_usd=5.0), api_request("req_02"))
    assert result["estimated_cost"]["completeness"] != "complete"
    assert result["cost_verification"]["requests_disagreeing"] == 1
    assert result["cost_warnings"] == ["reported_cost_disagrees_with_estimate"]
    assert result["run_cost"]["value"] == result["reported_cost"]["value"]


def test_without_a_reported_cost_the_run_cost_is_the_estimate():
    result = summarize_claude_events(events_of(main_transcript()), exit_kind="completed")
    assert result["run_cost"] == {**result["estimated_cost"], "source": "estimated"}
    assert result["cost_verification"] is None


def test_a_compaction_and_every_session_add_their_reported_costs():
    other = "1c2d3e4f-1111-4222-8333-944455556666"
    second = [
        row.replace(SESSION, other).replace("msg_0", "msg_1").replace("req_0", "req_1")
        for row in main_transcript()
    ]
    transcripts = main_transcript() + [
        line("system", second=4, subtype="compact_boundary", compactMetadata={"preTokens": 9})
    ]
    otel = [
        *api_request("req_01"),
        *api_request("req_02"),
        *api_request("req_c", "compact", cache_creation_tokens="0"),
        *api_request("req_11", **{"session.id": other}),
        *api_request("req_12", **{"session.id": other}),
    ]
    result = summarize_claude_events(events_of(transcripts, second) + otel, exit_kind="completed")
    assert result["coverage"]["native_threads"] == 2
    assert result["reported_cost"]["value"] == "0.0615"
    assert len(result["request_reported_costs"]) == len(result["requests"]) == 5


def test_without_otel_there_is_no_reported_cost():
    result = summarize_claude_events(events_of(main_transcript()), exit_kind="completed")
    assert result["reported_cost"]["value"] is None
    assert result["reported_cost"]["completeness"] == "missing"
    assert "native_cost_not_reported" in result["reported_cost"]["reasons"]
    assert result["request_reported_costs"] == []


def test_a_request_whose_reported_cost_is_malformed_leaves_the_total_partial():
    result = reconciled(api_request("req_01", cost_usd="NaN"), api_request("req_02"))
    assert result["reported_cost"]["value"] == "0.0123"
    assert "otel_cost_malformed" in result["reported_cost"]["reasons"]
    assert [row["response_id"] for row in result["request_reported_costs"]] == ["msg_02"]


def test_no_valid_reported_cost_is_missing_and_the_run_cost_is_the_estimate():
    result = reconciled(
        api_request("req_01", cost_usd="NaN"), api_request("req_02", cost_usd="NaN")
    )
    assert result["reported_cost"]["value"] is None
    assert result["reported_cost"]["completeness"] == "missing"
    assert {"otel_cost_malformed", "native_cost_not_reported"} <= set(
        result["reported_cost"]["reasons"]
    )
    cost, source = run_cost(result)
    assert (cost["value"], source) == (result["estimated_cost"]["value"], "estimated")


@pytest.mark.parametrize("first", [True, False])
def test_a_reused_request_id_does_not_charge_the_clis_cost_twice(first):
    extra = assistant("msg_00", "req_01", [{"type": "text"}])
    body = main_transcript()
    transcript = [body[0], *extra, *body[1:]] if first else [*body, *extra]
    events = events_of(transcript) + api_request("req_01") + api_request("req_02")
    result = summarize_claude_events(events, exit_kind="completed")
    assert result["reported_cost"]["value"] == "0.0246"
    assert result["coverage"]["native_reported_cost_usd"] == "0.0246"
    assert len(result["request_reported_costs"]) == 2


# Records written before ADR-019 carry only coverage.native_reported_cost_usd, which started
# at zero whenever any OTel event arrived, so a zero there may sum no figure at all.
_ADDED_SINCE_ADR_019 = (
    "reported_cost",
    "request_reported_costs",
    "cost_warnings",
    "run_cost",
    "cost_verification",
)


def legacy(result, *, estimate=True):
    measurements = {k: v for k, v in result.items() if k not in _ADDED_SINCE_ADR_019}
    if not estimate:
        measurements["estimated_cost"] = {
            "value": None,
            "completeness": "missing",
            "reasons": [*measurements["estimated_cost"]["reasons"], "model_price_unavailable"],
        }
        measurements["request_prices"] = [
            {**row, "usd": None} for row in measurements["request_prices"]
        ]
    return measurements


def legacy_run_cost(measurements, tmp_path):
    """The Run Cost and its source through run_cost(), summarize() and record_detail()."""
    cost, source = run_cost(measurements)
    manifest = {"run_id": "run-a", "run_metadata": {"measurements": measurements}}
    run = summarize(manifest, {}, tmp_path / "results" / "hash" / "run-a")
    assert (run.cost, run.cost_source) == (
        Decimal(cost["value"]) if cost.get("value") is not None else None,
        source,
    )
    record = tmp_path / "record"
    record.mkdir(parents=True)
    (record / "manifest.json").write_text(json.dumps(manifest))
    detail = record_detail(record)
    priced = {row["response_id"]: row["usd"] for row in measurements["request_prices"]}
    assert [request.usd for request in detail.requests] == [
        Decimal(priced[r["response_id"]]) if priced.get(r["response_id"]) else None
        for r in sorted(measurements["requests"], key=lambda r: r["timestamp_ms"])
    ]
    return cost, source


def tool_only_otel():
    return normalize_claude_otlp(
        otlp(name="claude_code.tool_result", tool_use_id="toolu_01", tool_name="Bash")
    )


LEGACY_FALSE_ZEROS = {
    "all_invalid": lambda: reconciled(
        api_request("req_01", cost_usd="NaN"), api_request("req_02", cost_usd="NaN")
    ),
    "all_absent": lambda: reconciled(
        api_request("req_01", cost_usd=None), api_request("req_02", cost_usd=None)
    ),
    "tool_only": lambda: reconciled(tool_only_otel()),
}


@pytest.mark.parametrize("case", sorted(LEGACY_FALSE_ZEROS))
def test_a_legacy_zero_beside_a_cost_gap_is_not_a_reported_zero(case, tmp_path):
    result = LEGACY_FALSE_ZEROS[case]()
    measurements = legacy(result)
    assert measurements["coverage"]["native_reported_cost_usd"] == "0"
    assert measurements["estimated_cost"]["value"] not in (None, "0")
    cost, source = legacy_run_cost(measurements, tmp_path)
    assert (cost["value"], source) == (measurements["estimated_cost"]["value"], "estimated")


@pytest.mark.parametrize("case", sorted(LEGACY_FALSE_ZEROS))
def test_a_legacy_zero_beside_a_cost_gap_without_an_estimate_stays_missing(case, tmp_path):
    measurements = legacy(LEGACY_FALSE_ZEROS[case](), estimate=False)
    cost, source = legacy_run_cost(measurements, tmp_path)
    assert (cost["value"], cost["completeness"], source) == (None, "missing", "estimated")


def test_a_legacy_genuine_zero_and_a_positive_total_stay_reported(tmp_path):
    zero = legacy(
        reconciled(api_request("req_01", cost_usd=0.0), api_request("req_02", cost_usd=0.0))
    )
    cost, source = legacy_run_cost(zero, tmp_path / "zero")
    assert (Decimal(cost["value"]), source) == (0, "reported")
    positive = legacy(reconciled(api_request("req_01"), api_request("req_02")))
    cost, source = legacy_run_cost(positive, tmp_path / "positive")
    assert (cost["value"], source) == ("0.0246", "reported")
    # A partial positive sum still says what the CLI reported.
    partial = legacy(reconciled(api_request("req_01", cost_usd="NaN"), api_request("req_02")))
    cost, source = legacy_run_cost(partial, tmp_path / "partial")
    assert (cost["value"], cost["completeness"]) == ("0.0123", "partial")


def test_a_legacy_run_with_no_requests_keeps_its_reported_zero():
    measurements = {
        "estimated_cost": {"value": "0", "completeness": "complete", "reasons": []},
        "usage": {"value": {}, "completeness": "complete", "reasons": []},
        "requests": [],
        "request_prices": [],
        "coverage": {"native_reported_cost_usd": "0"},
    }
    cost, source = run_cost(measurements)
    assert (cost["value"], cost["completeness"], source) == ("0", "complete", "reported")


def usage_note(
    second, note=None, text="[Usage limit approaching. Checkpoint now: finish the step.]"
):
    fields = {"isMeta": True, "turnCompanion": True, "message": {"role": "user", "content": text}}
    if note is not None:
        fields["usageLimitNote"] = note
    return line("user", second=second, **fields)


def test_usage_limit_notes_in_the_context_are_counted_by_kind_without_their_text():
    transcript = [
        *main_transcript(),
        usage_note(3, "near_limit"),
        usage_note(4, "wrap_up", text="[A served text with a secret.]"),
        usage_note(5, "release", text="[Carry on.]"),
    ]
    rows = events_of(transcript)
    notes = [row for row in rows if row["kind"] == "usage_limit_note"]
    assert [row["note"] for row in notes] == ["near_limit", "wrap_up", "release"]
    assert "secret" not in json.dumps(rows)
    result = summarize_claude_events(rows, exit_kind="completed")
    assert result["usage_wrap_up"] == {
        "value": {"messages": 3, "kinds": {"near_limit": 1, "release": 1, "wrap_up": 1}},
        "completeness": "complete",
        "reasons": [],
        "diagnostics": [],
    }
    # A flag, never a reason: the run's other measurements stay complete.
    assert result["usage"]["completeness"] == "complete"


def test_a_run_without_usage_limit_notes_reads_none():
    result = summarize_claude_events(events_of(main_transcript()), exit_kind="completed")
    assert result["usage_wrap_up"]["value"] == {"messages": 0, "kinds": {}}
    assert result["usage_wrap_up"]["completeness"] == "complete"


def test_built_in_wrap_up_texts_are_recognized_without_the_note_field():
    texts = {
        "near_limit": "[Usage limit approaching. Checkpoint now: finish the current step.]",
        "wrap_up": "[Usage limit reached — grace window active. Wrap up: finish or checkpoint.]",
    }
    transcript = [
        *main_transcript(),
        usage_note(3, text=texts["near_limit"]),
        usage_note(4, text=[{"type": "text", "text": texts["wrap_up"]}]),
        # The model's own words, or a tool's output, are not the CLI's note.
        line("user", second=5, message={"content": texts["near_limit"]}),
    ]
    result = summarize_claude_events(events_of(transcript), exit_kind="completed")
    assert result["usage_wrap_up"]["value"]["kinds"] == {"near_limit": 1, "wrap_up": 1}


REJECTED_UUID = "not a uuid sk-ant-secret"
MALFORMED_NOTES = {
    "label": ({"note": "Not A Label!"}, "unknown", "note_label_rejected", "Not A Label!"),
    "uuid": (
        {"note": "near_limit", "uuid": REJECTED_UUID},
        "near_limit",
        "note_identity_rejected",
        REJECTED_UUID,
    ),
}


def malformed_note(case):
    fields, *_ = MALFORMED_NOTES[case]
    note = json.loads(usage_note(3, fields["note"]))
    note["uuid"] = fields.get("uuid", note["uuid"])
    return json.dumps(note)


@pytest.mark.parametrize("case", MALFORMED_NOTES)
def test_a_malformed_usage_limit_note_is_diagnosed_on_its_event_not_in_accounting(case):
    _, kind, diagnostic, rejected = MALFORMED_NOTES[case]
    rows, problems = normalize_transcript([*main_transcript(), malformed_note(case)])
    # The accounting's problems decide its completeness; a note's own fault is not one of them.
    assert problems == []
    [note] = [row for row in rows if row["kind"] == "usage_limit_note"]
    assert (note["note"], note["diagnostics"]) == (kind, [diagnostic])
    assert rejected not in json.dumps(rows)
    result = summarize_claude_events(rows, exit_kind="completed")
    assert result["usage_wrap_up"]["value"] == {"messages": 1, "kinds": {kind: 1}}
    assert result["usage_wrap_up"]["completeness"] == "complete"
    assert result["usage_wrap_up"]["diagnostics"] == [diagnostic]


def collect(tmp_path, transcript, *payloads):
    """A harvested run: its summary, and the summary replayed from its retained events."""
    session = tmp_path / "work/projects/-workspace"
    session.mkdir(parents=True)
    (session / (SESSION + ".jsonl")).write_text("\n".join(transcript) + "\n")
    with ClaudeTelemetryCollector(tmp_path / "run") as collector:
        collector.harvest_native(tmp_path / "work")
        for payload in payloads:
            collector.ingest_otlp(payload)
        result = collector.finalize(exit_kind="completed")
    retained = (tmp_path / "run/observations.events.jsonl").read_text()
    replayed = [json.loads(row) for row in retained.splitlines()]
    recovered = summarize_events(replayed, exit_kind="completed", adapter="claude")
    return result, recovered, retained + (tmp_path / "run/observations.json").read_text()


def api_payload(request, source="repl_main_thread"):
    return otlp(
        request_id=request,
        query_source=source,
        input_tokens="10",
        cache_read_tokens="4000",
        cache_creation_tokens="300",
        output_tokens="50",
        cost_usd=0.0123,
    )


def accounting(result):
    return {key: value for key, value in result.items() if key != "usage_wrap_up"}


@pytest.mark.parametrize("case", MALFORMED_NOTES)
def test_a_malformed_note_leaves_harvested_accounting_as_a_clean_note_does(tmp_path, case):
    _, kind, diagnostic, rejected = MALFORMED_NOTES[case]
    otel = (api_payload("req_01"), api_payload("req_02"))
    clean, clean_recovered, _ = collect(
        tmp_path / "clean", [*main_transcript(), usage_note(3, "near_limit")], *otel
    )
    result, recovered, retained = collect(
        tmp_path / "malformed", [*main_transcript(), malformed_note(case)], *otel
    )
    assert clean["reported_cost"]["completeness"] == "complete"
    assert accounting(result) == accounting(clean)
    assert accounting(recovered) == accounting(clean_recovered)
    for summary in (result, recovered):
        assert summary["usage_wrap_up"] == {
            "value": {"messages": 1, "kinds": {kind: 1}},
            "completeness": "complete",
            "reasons": [],
            "diagnostics": [diagnostic],
        }
    assert rejected not in retained


GAPS = {
    "an unmatched ordinary request": (
        api_payload("req_missing", "other"),
        "native_usage_unavailable_for_request",
    ),
    "an unmatched tool call": (
        otlp(name="claude_code.tool_result", tool_use_id="toolu_09"),
        "otel_tool_call_without_transcript",
    ),
}


@pytest.mark.parametrize("gap", GAPS)
def test_otel_activity_missing_from_the_transcripts_makes_the_counts_a_lower_bound(tmp_path, gap):
    payload, reason = GAPS[gap]
    transcript = [*main_transcript(), usage_note(3, "near_limit")]
    result, recovered, _ = collect(
        tmp_path, transcript, api_payload("req_01"), api_payload("req_02"), payload
    )
    for summary in (result, recovered):
        assert summary["usage_wrap_up"] == {
            "value": {"messages": 1, "kinds": {"near_limit": 1}},
            "completeness": "partial",
            "reasons": [reason],
            "diagnostics": [],
        }


def test_a_reconciled_compaction_request_does_not_degrade_the_counts(tmp_path):
    transcript = [
        *main_transcript(),
        line("system", second=4, subtype="compact_boundary"),
        usage_note(5, "near_limit"),
    ]
    otel = (api_payload("req_01"), api_payload("req_02"), api_payload("req_c", "compact"))
    result, recovered, _ = collect(tmp_path, transcript, *otel)
    assert "compaction_usage_unavailable" not in result["usage"]["reasons"]
    for summary in (result, recovered):
        assert summary["usage_wrap_up"]["completeness"] == "complete"
        assert summary["usage_wrap_up"]["value"] == {"messages": 1, "kinds": {"near_limit": 1}}


def test_a_fully_read_run_without_notes_is_a_complete_zero(tmp_path):
    otel = (api_payload("req_01"), api_payload("req_02"))
    result, recovered, _ = collect(tmp_path, main_transcript(), *otel)
    for summary in (result, recovered):
        assert summary["usage_wrap_up"] == {
            "value": {"messages": 0, "kinds": {}},
            "completeness": "complete",
            "reasons": [],
            "diagnostics": [],
        }


def test_usage_wrap_up_is_missing_when_no_transcript_was_read(tmp_path):
    with ClaudeTelemetryCollector(tmp_path / "run") as collector:
        collector.harvest_native(tmp_path / "absent")
        result = collector.finalize(exit_kind="completed")
    assert result["usage_wrap_up"]["completeness"] == "missing"
    assert result["usage_wrap_up"]["value"] is None


def test_harvested_usage_limit_notes_reach_the_summary_and_replay_in_recovery(tmp_path):
    session = tmp_path / "work/projects/-workspace"
    session.mkdir(parents=True)
    transcript = [*main_transcript(), usage_note(3, "near_limit")]
    (session / (SESSION + ".jsonl")).write_text("\n".join(transcript) + "\n")
    with ClaudeTelemetryCollector(tmp_path / "run") as collector:
        collector.harvest_native(tmp_path / "work")
        result = collector.finalize(exit_kind="completed")
    assert result["usage_wrap_up"]["value"] == {"messages": 1, "kinds": {"near_limit": 1}}
    replayed = [
        json.loads(row)
        for row in (tmp_path / "run/observations.events.jsonl").read_text().splitlines()
    ]
    recovered = summarize_events(replayed, exit_kind="interrupted", adapter="claude")
    assert recovered["usage_wrap_up"]["value"] == {"messages": 1, "kinds": {"near_limit": 1}}


def bash_transcript(command):
    block = {**tool_use("toolu_01"), "input": {"command": command}}
    return [
        prompt(),
        *assistant("msg_01", "req_01", [block], stop="tool_use"),
        *assistant("msg_02", "req_02", [{"type": "text", "text": "done"}], stop="end_turn"),
    ]


def test_executed_code_reaches_the_summary_and_replays_in_recovery_without_the_command(tmp_path):
    otel = (api_payload("req_01"), api_payload("req_02"))
    result, recovered, retained = collect(
        tmp_path, bash_transcript("cd private && python3 -m pytest private.py"), *otel
    )
    for summary in (result, recovered):
        assert summary["executed_code"] == {
            "value": {"commands": 1, "kinds": {"pytest": 1}, "unparsed": 0},
            "completeness": "complete",
            "reasons": [],
        }
    assert "private" not in retained


def test_a_subagents_command_counts_as_the_runs():
    subagent = [
        line("user", sidechain=True, second=3, message={"content": "private prompt"}),
        *assistant(
            "msg_09",
            "req_09",
            [{**tool_use("toolu_09"), "input": {"command": "python3 x.py"}}],
            sidechain=True,
        ),
    ]
    events = events_of(bash_transcript("ls"), subagent)
    measured = summarize_events(events, exit_kind="completed", adapter="claude")["executed_code"]
    assert measured["value"] == {"commands": 1, "kinds": {"python_file": 1}, "unparsed": 0}


def test_executed_code_is_a_lower_bound_when_telemetry_saw_an_unread_tool_call(tmp_path):
    otel = (api_payload("req_01"), api_payload("req_02"))
    result, recovered, _ = collect(
        tmp_path,
        bash_transcript("ls"),
        *otel,
        otlp(name="claude_code.tool_result", tool_use_id="toolu_99"),
    )
    for summary in (result, recovered):
        assert summary["executed_code"]["completeness"] == "partial"
        assert summary["executed_code"]["reasons"] == ["otel_tool_call_without_transcript"]


@pytest.mark.parametrize(
    ("observed", "reasons"),
    [
        ({"tool_name": "Bash"}, ["otel_shell_result_without_call_id"]),
        ({"tool_name": "Bash", "tool_use_id": "not an id"}, ["otel_shell_result_without_call_id"]),
        ({}, ["otel_shell_result_without_call_id"]),
        ({"tool_name": "Read"}, []),
        ({"tool_name": "Bash", "tool_use_id": "toolu_01"}, []),
    ],
)
def test_a_shell_result_that_names_no_call_leaves_only_the_executed_code_partial(
    tmp_path, observed, reasons
):
    otel = (api_payload("req_01"), api_payload("req_02"))
    result, recovered, _ = collect(
        tmp_path,
        bash_transcript("pytest"),
        *otel,
        otlp(name="claude_code.tool_result", **observed),
    )
    for summary in (result, recovered):
        assert summary["executed_code"] == {
            "value": {"commands": 1, "kinds": {"pytest": 1}, "unparsed": 0},
            "completeness": "partial" if reasons else "complete",
            "reasons": reasons,
        }
        assert summary["agent_turns"]["tool_calls"]["value"] == 1
        assert "otel_shell_result_without_call_id" not in summary["usage"]["reasons"]


@pytest.mark.parametrize("named", [{}, {"name": ["Bash"]}, {"name": {"a": 1}}])
def test_a_call_without_a_usable_name_is_unread_and_later_rows_survive(tmp_path, named):
    damaged = {"type": "tool_use", "id": "toolu_01", "input": {"command": "ls"}, **named}
    transcript = [
        prompt(),
        *assistant("msg_01", "req_01", [damaged], stop="tool_use"),
        *assistant(
            "msg_02",
            "req_02",
            [{**tool_use("toolu_02"), "input": {"command": "pytest"}}],
            stop="end_turn",
        ),
    ]
    result, recovered, _ = collect(
        tmp_path, transcript, api_payload("req_01"), api_payload("req_02")
    )
    for summary in (result, recovered):
        assert summary["executed_code"] == {
            "value": {"commands": 1, "kinds": {"pytest": 1}, "unparsed": 1},
            "completeness": "partial",
            "reasons": ["shell_call_unparsed"],
        }
        assert summary["agent_turns"]["tool_calls"]["value"] == 2
        assert len(summary["requests"]) == 2
    if not named:
        # A name of the wrong type was always flagged as a rejected label; a missing one not.
        assert result["usage"]["completeness"] == "complete"


def test_a_skipped_response_leaves_the_executed_code_partial():
    skipped = [
        json.dumps({**row, "message": {k: v for k, v in row["message"].items() if k != "id"}})
        for row in map(json.loads, assistant("msg_01", "req_01", [tool_use("toolu_01")]))
    ]
    rows, problems = normalize_transcript([prompt(), *skipped, *bash_transcript("ls")[1:]])
    assert problems == ["native_response_identity_missing"]
    summary = summarize_events(
        [json.loads(json.dumps(row)) for row in rows],
        exit_kind="completed",
        collection_reasons=problems,
        adapter="claude",
    )
    assert summary["executed_code"] == {
        "value": {"commands": 0, "kinds": {}, "unparsed": 0},
        "completeness": "partial",
        "reasons": ["native_response_identity_missing"],
    }
