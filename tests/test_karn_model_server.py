"""The local model server (issues #262, #271), against a fake llama-server."""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest

from silverquillm.karn.definition import KarnError
from silverquillm.karn.docker import Network
from silverquillm.karn.model_server import (
    ANTHROPIC_KEY_FILE,
    MODEL_SERVER_ENV,
    MODEL_SERVER_URL,
    AnthropicRelayCollector,
    GpuReading,
    ModelRelayCollector,
    ModelServerBusyError,
    ModelServerHost,
    claim_gpu_slot,
    claim_model_server,
    file_sha256,
    gpu_slot_availability,
    gpu_slots,
    model_server_spec,
    plan_anthropic_relay,
    plan_model_server,
    read_gpus,
    server_environment,
    summarize_model_events,
)
from silverquillm.karn.observations import summarize_events
from silverquillm.karn.proxy import ModelForwardServer
from silverquillm.monitor.history import run_cost as monitor_run_cost

FAKE_SERVER = r"""
import json, os, sys, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
if "--version" in sys.argv:
    with open(sys.argv[0] + ".version-env", "w") as out:
        json.dump(dict(os.environ), out)
    print("version: 0.9.0-dev (build 12182, commit fd27b2034)")
    sys.exit(0)
port = int(sys.argv[sys.argv.index("--port") + 1])
alias = sys.argv[sys.argv.index("--alias") + 1]
with open(sys.argv[0] + ".argv", "w") as out:
    json.dump(sys.argv[1:], out)
with open(sys.argv[0] + ".env", "w") as out:
    json.dump(dict(os.environ), out)

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self, *args):
        pass
    def do_GET(self):
        body = b"{}" if self.path == "/health" else json.dumps({"data": [{"id": alias}]}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    def hold(self):
        # A request still in prompt processing: say so, then wait to be released.
        open(sys.argv[0] + ".held", "a").write("1")
        for _ in range(600):
            if os.path.exists(sys.argv[0] + ".release"):
                return
            time.sleep(0.05)
    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        with open(sys.argv[0] + ".paths", "a") as out:
            out.write(self.path + "\n")
        with open(sys.argv[0] + ".headers", "a") as out:
            out.write(json.dumps({k.lower(): v for k, v in self.headers.items()}) + "\n")
        with open(sys.argv[0] + ".bodies", "a") as out:
            out.write(json.dumps(request) + "\n")
        if self.path.startswith("/v1/messages"):
            return self.messages(request)
        if self.path == "/v1/responses":
            return self.openai_responses(request)
        messages = request.get("messages")
        last = messages[-1].get("content") if isinstance(messages, list) and messages else None
        if last == "hold":
            self.hold()
        if isinstance(last, str) and last.startswith("delay:"):
            time.sleep(float(last[len("delay:"):]))
        if last == "hold-close":
            # A close-delimited stream, which http.client reads after dropping its socket.
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(b"data: {}\n\n")
            self.wfile.flush()
            self.hold()
            return
        if last in ("eof-stream", "eof-after-finish"):
            # The server closes a stream early, before or after its final choice.
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Connection", "close")
            self.end_headers()
            choice = {"index": 0, "delta": {"content": "partial"}}
            if last == "eof-after-finish":
                choice["finish_reason"] = "stop"
            self.wfile.write(b"data: " + json.dumps({"id": "chatcmpl-1", "model": alias,
                "choices": [choice]}).encode() + b"\n\n")
            self.close_connection = True
            return
        if last in ("truncated", "malformed"):
            body = b'{"id": "chatcmpl-1", "choices": ['
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body) + (100 if last == "truncated" else 0)))
            self.end_headers()
            self.wfile.write(body)
            self.close_connection = True
            return
        usage = {"prompt_tokens": 100, "completion_tokens": 7, "total_tokens": 107,
                 "prompt_tokens_details": {"cached_tokens": 60}}
        if last == "no-usage":
            usage = None
        timings = {"cache_n": 60, "prompt_n": 40, "prompt_ms": 20.0,
                   "predicted_n": 7, "predicted_ms": 70.0}
        base = {"id": "chatcmpl-1", "model": alias, "object": "chat.completion.chunk"}
        if not request.get("stream"):
            body = json.dumps({**base, "choices": [{"index": 0, "finish_reason": "stop",
                "message": {"role": "assistant", "content": "done"}}],
                "usage": usage, "timings": timings}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        chunks = [
            {**base, "choices": [{"index": 0, "delta": {"reasoning_content": "think"}}]},
            {**base, "choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "id": "c1",
                "function": {"name": "bash", "arguments": "{\"command\":"}}]}}]},
            {**base, "choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0,
                "function": {"arguments": "\"ls\"}"}}]}}]},
            {**base, "choices": [{"index": 0, "finish_reason": "tool_calls", "delta": {}}]},
            {**base, "choices": [], "usage": usage, "timings": timings},
        ]
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        for position, chunk in enumerate(
            [*(b"data: " + json.dumps(c).encode() + b"\n\n" for c in chunks), b"data: [DONE]\n\n"]
        ):
            if position == 1 and last == "hold-stream":
                self.wfile.flush()
                self.hold()
            self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
        self.wfile.write(b"0\r\n\r\n")

    def messages(self, request):
        # llama.cpp's Anthropic Messages API: input apart from cache reads, output at the end.
        if self.path == "/v1/messages/count_tokens":
            return self.whole({"input_tokens": 42})
        usage = {"input_tokens": 40, "cache_read_input_tokens": 60, "output_tokens": 0}
        messages = request.get("messages") or [{}]
        if messages[-1].get("content") == "cache-split":
            # Anthropic's own usage: writes, split by cache lifetime.
            usage = {"input_tokens": 10, "cache_read_input_tokens": 200,
                "cache_creation_input_tokens": 30, "output_tokens": 0,
                "cache_creation": {"ephemeral_5m_input_tokens": 20,
                    "ephemeral_1h_input_tokens": 10}}
        base = {"id": "chatcmpl-2", "type": "message", "role": "assistant", "model": alias}
        if not request.get("stream"):
            return self.whole({**base, "content": [{"type": "text", "text": "done"}],
                "stop_reason": "end_turn", "usage": {**usage, "output_tokens": 7}})
        events = [
            {"type": "message_start", "message": {**base, "content": [], "usage": usage}},
            {"type": "content_block_start", "index": 0,
                "content_block": {"type": "thinking", "thinking": ""}},
            {"type": "content_block_delta", "index": 0,
                "delta": {"type": "thinking_delta", "thinking": "think"}},
            {"type": "content_block_stop", "index": 0},
            {"type": "content_block_start", "index": 1,
                "content_block": {"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {}}},
            {"type": "content_block_delta", "index": 1,
                "delta": {"type": "input_json_delta", "partial_json": "{\"command\":"}},
            {"type": "content_block_delta", "index": 1,
                "delta": {"type": "input_json_delta", "partial_json": "\"ls\"}"}},
            {"type": "content_block_stop", "index": 1},
            {"type": "message_delta", "delta": {"stop_reason": "tool_use"},
                "usage": {"output_tokens": 5 if "cache_creation" in usage else 7}},
            {"type": "message_stop"},
        ]
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        for event in events:
            chunk = b"event: %s\ndata: %s\n\n" % (event["type"].encode(), json.dumps(event).encode())
            self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
        self.wfile.write(b"0\r\n\r\n")
    def openai_responses(self, request):
        # OpenAI's Responses API: input counts cached tokens, output counts reasoning tokens.
        given = request.get("input")
        last = given[-1].get("content") if isinstance(given, list) and given else given
        usage = {"input_tokens": 100, "input_tokens_details": {"cached_tokens": 60},
            "output_tokens": 7, "output_tokens_details": {"reasoning_tokens": 4},
            "total_tokens": 107}
        output = [
            {"type": "reasoning", "id": "rs_1",
                "summary": [{"type": "summary_text", "text": "think"}]},
            {"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": "shell",
                "arguments": "{\"command\":\"ls\"}"},
        ]
        response = {"id": "resp_1", "object": "response", "model": alias,
            "status": "completed", "output": output, "usage": usage}
        if last == "fail":
            response.update(status="failed", output=[], usage=None,
                error={"code": "server_error", "message": "failed"})
        if last == "cut":
            response.update(status="incomplete",
                incomplete_details={"reason": "max_output_tokens"})
        if not request.get("stream"):
            return self.whole(response)
        terminal = {"completed": "response.completed", "failed": "response.failed",
            "incomplete": "response.incomplete"}[response["status"]]
        events = [
            {"type": "response.created",
                "response": {**response, "status": "in_progress", "output": [], "usage": None}},
            {"type": "response.reasoning_summary_text.delta", "delta": "think"},
            {"type": "response.function_call_arguments.delta", "delta": "{\"command\":"},
        ]
        if last != "eof-stream":
            events.append({"type": terminal, "response": response})
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        for event in events:
            chunk = b"event: %s\ndata: %s\n\n" % (event["type"].encode(), json.dumps(event).encode())
            self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
        self.wfile.write(b"0\r\n\r\n")
    def whole(self, document):
        body = json.dumps(document).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
"""


def spec_document(**overrides):
    document = {
        "engine": "llama.cpp",
        "build": "b12182",
        "model": {"file": "model.gguf", "sha256": "0" * 64},
        "arguments": ["-c", "262144", "-ctk", "f16", "--jinja"],
    }
    document.update(overrides)
    return document


def runtime(document=None, *, mode="restricted", **environment):
    environment = {
        "CONSTRUCT_MODEL": "qwen3.8-27b",
        "CONSTRUCT_PI_BASE_URL": MODEL_SERVER_URL,
        MODEL_SERVER_ENV: json.dumps(spec_document() if document is None else document),
        **environment,
    }
    return {"environment": environment, "network": {"mode": mode, "https_hosts": []}}


@pytest.fixture(autouse=True)
def no_gpus(monkeypatch):
    """Runs never ask this machine's ``nvidia-smi``; a test that wants GPUs sets them."""
    from silverquillm.karn import model_server

    reading = GpuReading(None, reason="nvidia_smi_unavailable")
    monkeypatch.setattr(model_server, "read_gpus", lambda **_: reading)
    return reading


@pytest.fixture
def served(tmp_path):
    """A fake llama-server build and a model file, as a host would configure them."""
    binary = tmp_path / "llama-server"
    binary.write_text("#!" + sys.executable + "\n" + FAKE_SERVER)
    binary.chmod(0o755)
    models = tmp_path / "models"
    models.mkdir()
    (models / "model.gguf").write_bytes(b"GGUF weights")
    document = spec_document(
        model={"file": "model.gguf", "sha256": file_sha256(models / "model.gguf")}
    )
    spec = model_server_spec(runtime(document))
    host = ModelServerHost(models, {"b12182": binary})
    return SimpleNamespace(binary=binary, spec=spec, host=host, state=tmp_path / "state")


def test_a_definition_without_a_model_server_has_none():
    assert model_server_spec({"environment": {}, "network": {"mode": "none"}}) is None


def test_the_spec_keeps_the_recipes_server_and_serves_its_construct_model():
    spec = model_server_spec(runtime())
    assert spec.served_model == "qwen3.8-27b"
    assert spec.arguments == ("-c", "262144", "-ctk", "f16", "--jinja")
    assert spec.to_dict()["model"] == {"file": "model.gguf", "sha256": "0" * 64}


@pytest.mark.parametrize(
    ("document", "reason"),
    [
        (spec_document(engine="vllm"), "model_server_engine_unsupported"),
        (spec_document(build="12182"), "model_server_build_invalid"),
        (spec_document(model={"file": "../x.gguf", "sha256": "0" * 64}), "model_invalid"),
        (spec_document(model={"file": "m.gguf", "sha256": "abc"}), "model_invalid"),
        (spec_document(arguments=["--host", "0.0.0.0"]), "flag_not_allowed:--host"),
        (spec_document(arguments=["-m", "/etc/passwd"]), "flag_not_allowed:-m"),
        (spec_document(arguments=["--api-key", "x"]), "flag_not_allowed:--api-key"),
        (spec_document(arguments=["--host=0.0.0.0"]), "flag_not_allowed:--host"),
        (spec_document(arguments=["-hf", "org/model"]), "flag_not_allowed:-hf"),
        (spec_document(arguments=["--rpc", "10.0.0.2:50052"]), "flag_not_allowed:--rpc"),
        (spec_document(arguments=["--log-file", "/tmp/x"]), "flag_not_allowed:--log-file"),
        (spec_document(arguments=["--media-path", "/"]), "flag_not_allowed:--media-path"),
        (spec_document(arguments=["--tools", "all"]), "flag_not_allowed:--tools"),
        *(
            (spec_document(arguments=[flag]), "flag_not_allowed:" + flag)
            for flag in (
                *("-ag", "--agent", "--connect", "--embd-gemma-default", "--fim-qwen-1.5b-default"),
                *("--fim-qwen-3b-default", "--fim-qwen-7b-default", "--fim-qwen-7b-spec"),
                *("--fim-qwen-14b-spec", "--fim-qwen-30b-default", "--gpt-oss-20b-default"),
                *("--gpt-oss-120b-default", "--vision-gemma-4b-default", "-f", "-bf"),
                "--vision-gemma-12b-default",
            )
        ),
        (spec_document(arguments=["-md", "draft.gguf"]), "flag_not_allowed:-md"),
        (spec_document(arguments=["--chat-template-file=t.jinja"]), "flag_not_allowed:--chat"),
        (spec_document(arguments=["-c", "8\0"]), "model_server_arguments_invalid"),
        ({**spec_document(), "files": []}, "model_server_spec_invalid"),
        ({**spec_document(), "extra": 1}, "model_server_spec_invalid"),
    ],
)
def test_a_malformed_server_is_refused(document, reason):
    with pytest.raises(KarnError, match=reason):
        model_server_spec(runtime(document))


def test_any_agent_variable_may_point_at_the_relay_on_a_restricted_network():
    environment = runtime()["environment"]
    del environment["CONSTRUCT_PI_BASE_URL"]
    agent = {"environment": {**environment, "OPENAI_BASE_URL": MODEL_SERVER_URL}}
    assert model_server_spec({**agent, "network": {"mode": "restricted"}}) is not None
    with pytest.raises(KarnError, match="model_server_requires_restricted_network"):
        model_server_spec(runtime(mode="open"))
    with pytest.raises(KarnError, match="model_server_requires_construct_model"):
        model_server_spec(runtime(CONSTRUCT_MODEL=""))


def test_the_plan_checks_the_hosts_build_and_model_file(served):
    plan = plan_model_server(served.spec, served.host, served.state)
    assert plan.commit == "fd27b2034"
    assert plan.model_path == served.host.models_dir / "model.gguf"
    with pytest.raises(KarnError, match="model_server_build_unavailable:b12182"):
        plan_model_server(served.spec, ModelServerHost(served.host.models_dir, {}), served.state)
    other = ModelServerHost(served.host.models_dir, {"b12183": served.binary})
    with pytest.raises(KarnError, match="model_server_build_mismatch"):
        plan_model_server(
            model_server_spec(runtime(spec_document(build="b12183"))), other, served.state
        )
    missing = model_server_spec(
        runtime(spec_document(model={"file": "other.gguf", "sha256": "0" * 64}))
    )
    with pytest.raises(KarnError, match="model_file_unavailable:other.gguf"):
        plan_model_server(missing, served.host, served.state)
    with pytest.raises(KarnError, match="model_server_models_dir_unset"):
        plan_model_server(served.spec, ModelServerHost(None, served.host.llama_cpp), served.state)


def post(url, document):
    request = urllib.request.Request(
        url,
        data=json.dumps(document).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        return response.status, response.read()


def test_the_relay_streams_through_and_records_each_request(served, tmp_path):
    plan = plan_model_server(served.spec, served.host, served.state)
    run_dir = tmp_path / "run"
    with ModelRelayCollector(run_dir, plan=plan) as collector:
        argv = json.loads(Path(str(served.binary) + ".argv").read_text())
        assert argv[argv.index("--host") + 1] == "127.0.0.1"
        assert argv[argv.index("--alias") + 1] == "qwen3.8-27b"
        assert argv[-5:] == ["-c", "262144", "-ctk", "f16", "--jinja"]
        assert collector.facts["model_sha256_verified"] is True
        status, body = post(
            collector.endpoint + "/v1/chat/completions",
            {
                "model": "qwen3.8-27b",
                "stream": True,
                "messages": [
                    {"role": "user", "content": "task"},
                    {"role": "assistant", "content": "earlier"},
                    {"role": "tool", "content": "output"},
                ],
            },
        )
        assert status == 200 and body.endswith(b"data: [DONE]\n\n")
        status, _ = post(
            collector.endpoint + "/v1/chat/completions",
            {"messages": [{"role": "user", "content": "again"}]},
        )
        with pytest.raises(urllib.error.HTTPError) as refused:
            post(collector.endpoint + "/v1/completions", {})
        assert refused.value.code == 404
        measurements = collector.finalize(exit_kind="completed")
    assert collector.llama.process.poll() is not None
    first, second = measurements["requests"]
    assert first["model"] == "qwen3.8-27b" and first["thread_id"] == "main"
    assert first["usage"]["input_tokens"] == 100 and first["usage"]["cached_input_tokens"] == 60
    assert first["finish_reason"] == "tool_calls" and second["finish_reason"] == "stop"
    assert measurements["subagents"] is None and measurements["subagent_threads"] is None
    assert measurements["subagents_reason"] == "threads_not_observable"
    assert measurements["agent_turns"]["tool_calls"]["value"] == 1
    assert "model_price_unavailable" in measurements["estimated_cost"]["reasons"]
    timings = measurements["server_timings"]
    assert timings["generated_tokens"] == 14 and timings["generation_tokens_per_second"] == 100.0
    transcript = [json.loads(line) for line in (run_dir / "model-transcript.jsonl").open()]
    assert transcript[0]["new_messages"] == [{"role": "tool", "content": "output"}]
    assert transcript[0]["response"]["tool_calls"] == [
        {"id": "c1", "name": "bash", "arguments": '{"command":"ls"}'}
    ]
    assert transcript[0]["response"]["reasoning"] == "think"
    events = [json.loads(line) for line in (run_dir / "observations.events.jsonl").open()]
    assert (
        summarize_events(events, exit_kind="completed", adapter="model_server")["requests"]
        == measurements["requests"]
    )


def test_the_relay_records_claude_codes_messages_requests(served, tmp_path):
    plan = plan_model_server(served.spec, served.host, served.state)
    run_dir = tmp_path / "run"
    with ModelRelayCollector(run_dir, plan=plan) as collector:
        status, body = post(
            collector.endpoint + "/v1/messages?beta=true",
            {
                "model": "qwen3.8-27b",
                "stream": True,
                "max_tokens": 128000,
                "system": [{"type": "text", "text": "You are Claude Code."}],
                "thinking": {"type": "enabled", "budget_tokens": 31999},
                "messages": [{"role": "user", "content": "task"}],
            },
        )
        assert status == 200 and body.rstrip().endswith(b'{"type": "message_stop"}')
        status, body = post(
            collector.endpoint + "/v1/messages/count_tokens",
            {"model": "qwen3.8-27b", "messages": [{"role": "user", "content": "x"}]},
        )
        assert status == 200 and json.loads(body) == {"input_tokens": 42}
        post(
            collector.endpoint + "/v1/messages",
            {
                "model": "qwen3.8-27b",
                "system": "kept once",
                "messages": [
                    {"role": "user", "content": "task"},
                    {"role": "assistant", "content": "earlier"},
                    {"role": "user", "content": "output"},
                ],
            },
        )
        measurements = collector.finalize(exit_kind="completed")
    # The server sees no query; the token count is passed on and never counted as a request.
    paths = Path(str(served.binary) + ".paths").read_text().split()
    assert paths == ["/v1/messages", "/v1/messages/count_tokens", "/v1/messages"]
    first, second = measurements["requests"]
    assert first["model"] == "qwen3.8-27b" and first["finish_reason"] == "tool_use"
    # Input includes cache reads, as on every Claude run.
    assert first["usage"] == {
        "input_tokens": 100,
        "cached_input_tokens": 60,
        "cache_write_input_tokens": 0,
        "cache_write_1h_input_tokens": 0,
        "output_tokens": 7,
        "reasoning_output_tokens": None,
        "total_tokens": 107,
    }
    assert second["finish_reason"] == "end_turn" and second["usage"]["output_tokens"] == 7
    assert "multiple_usage_reports" not in measurements["usage"]["reasons"]
    assert "relayed_request_incomplete" not in measurements["usage"]["reasons"]
    assert measurements["agent_turns"]["tool_calls"]["value"] == 1
    events = [json.loads(line) for line in (run_dir / "observations.events.jsonl").open()]
    responses = [event for event in events if event["kind"] == "response"]
    assert responses[0]["request_parameters"] == {
        "thinking": {"type": "enabled", "budget_tokens": 31999}
    }
    assert responses[0]["max_completion_tokens"] == 128000
    assert responses[1]["request_parameters"] == {}
    transcript = [json.loads(line) for line in (run_dir / "model-transcript.jsonl").open()]
    assert transcript[0]["system"] == [{"type": "text", "text": "You are Claude Code."}]
    assert transcript[0]["new_messages"] == [{"role": "user", "content": "task"}]
    assert transcript[0]["response"] == {
        "content": "",
        "reasoning": "think",
        "tool_calls": [{"id": "toolu_1", "name": "Bash", "arguments": '{"command":"ls"}'}],
    }
    # Later requests carry the system prompt again; the transcript keeps it where one starts.
    assert "system" not in transcript[1]
    assert transcript[1]["new_messages"] == [{"role": "user", "content": "output"}]
    assert transcript[1]["response"]["content"] == "done"
    assert (
        summarize_events(events, exit_kind="completed", adapter="model_server")["requests"]
        == measurements["requests"]
    )


def test_a_messages_stream_without_its_end_counts_failed():
    from silverquillm.karn.model_server import MESSAGES, _Response

    response = _Response(MESSAGES)
    response.feed_stream(
        b'event: message_delta\ndata: {"type": "message_delta", "delta": {"stop_reason":'
        b' "end_turn"}, "usage": {"output_tokens": 3}}\n\n'
    )
    assert response.finish_reason == "end_turn" and not response.complete
    response.feed_stream(b'event: message_stop\ndata: {"type": "message_stop"}\n\n')
    assert response.complete


def test_the_sidecar_forwards_only_v1_paths_to_the_relay(served, tmp_path):
    plan = plan_model_server(served.spec, served.host, served.state)
    with ModelRelayCollector(tmp_path / "run", plan=plan) as collector:
        forward = ModelForwardServer(("127.0.0.1", 0), collector.endpoint)
        thread = threading.Thread(target=forward.serve_forever, daemon=True)
        thread.start()
        try:
            address = f"http://127.0.0.1:{forward.server_address[1]}"
            status, body = post(
                address + "/v1/chat/completions",
                {"stream": True, "messages": [{"role": "user", "content": "x"}]},
            )
            assert status == 200 and b'"usage"' in body
            status, body = post(
                address + "/v1/messages?beta=true",
                {"stream": True, "messages": [{"role": "user", "content": "x"}]},
            )
            assert status == 200 and b"message_stop" in body
            for request in (
                b"GET /health HTTP/1.1\r\n\r\n",
                b"GET /v1/models#x HTTP/1.1\r\n\r\n",
                b"GET /v1/models?a=%2e%2e HTTP/1.1\r\n\r\n",
                b"GET /v1/../health HTTP/1.1\r\n\r\n",
                b"CONNECT example.com:443 HTTP/1.1\r\n\r\n",
                b"POST /v1/chat/completions HTTP/1.1\r\nTransfer-Encoding: chunked\r\n\r\n",
            ):
                with socket.create_connection(forward.server_address, timeout=5) as client:
                    client.sendall(request)
                    assert b"403 Forbidden" in client.recv(4096)
        finally:
            forward.shutdown()
            forward.server_close()
            thread.join()
        assert len(collector.finalize(exit_kind="completed")["requests"]) == 2


def test_a_model_file_that_changed_is_refused_before_the_server_starts(served, tmp_path):
    plan = plan_model_server(served.spec, served.host, served.state)
    (served.host.models_dir / "model.gguf").write_bytes(b"other weights")
    with pytest.raises(KarnError, match="model_digest_mismatch"):
        ModelRelayCollector(tmp_path / "run", plan=plan).__enter__()
    assert not Path(str(served.binary) + ".argv").exists()


def gpu(index, *, used=14, uuid=None):
    return {
        "index": index,
        "uuid": uuid or f"GPU-{index}",
        "name": "NVIDIA H100 80GB HBM3",
        "memory_total_mib": 81559,
        "memory_used_mib": used,
        "power_limit_w": 700,
        "driver_version": "580.1",
    }


def h100s(*, used=None, compute=()):
    used = used or {}
    return GpuReading(
        tuple(gpu(index, used=used.get(index, 14)) for index in range(4)),
        frozenset(f"GPU-{index}" for index in compute),
    )


def test_a_host_without_gpu_slots_serves_one_run_at_a_time_on_the_runners_gpus(tmp_path):
    (slot,) = gpu_slots(tmp_path, None)
    assert slot.value is None and slot.lock_path == tmp_path.resolve() / "model-server.lock"
    runner = {"CUDA_VISIBLE_DEVICES": "1", "CUDA_DEVICE_ORDER": "FASTEST_FIRST"}
    # No busy check: a desktop's own display may hold more than 1 GiB.
    busy = h100s(used={0: 8000, 1: 8000}, compute=[0, 1])
    claim = claim_gpu_slot((slot,), lambda: busy, runner)
    assert claim.facts() == {
        "gpu_slot": None,
        "cuda_visible_devices": "1",
        "cuda_device_order": "FASTEST_FIRST",
        "gpus": [gpu(index, used=busy.gpus[index]["memory_used_mib"]) for index in range(4)],
    }
    with pytest.raises(ModelServerBusyError, match="model_server_busy"):
        claim_gpu_slot((slot,), h100s, runner)
    claim.release()
    claim_gpu_slot((slot,), h100s, runner).release()


@pytest.mark.parametrize(
    ("runner", "selection"),
    [
        (
            {"CUDA_VISIBLE_DEVICES": "2,0", "CUDA_DEVICE_ORDER": "FASTEST_FIRST"},
            ("2,0", "FASTEST_FIRST"),
        ),
        ({"CUDA_VISIBLE_DEVICES": "", "CUDA_DEVICE_ORDER": "PCI_BUS_ID"}, ("", "PCI_BUS_ID")),
        ({}, (None, None)),
    ],
    ids=["restricted", "empty", "unset"],
)
def test_without_gpu_slots_the_runners_selection_passes_exactly_as_set(
    served, tmp_path, runner, selection
):
    plan = plan_model_server(served.spec, served.host, served.state)
    claimed = claim_model_server(plan, inherited=runner)
    host = claimed.to_dict()["host"]
    assert (host["cuda_visible_devices"], host["cuda_device_order"]) == selection
    environment = server_environment(
        served.spec, {}, tmp_path, {"PATH": "/bin", **runner}, gpu=claimed.claim.environment
    )
    for name, value in zip(("CUDA_VISIBLE_DEVICES", "CUDA_DEVICE_ORDER"), selection, strict=True):
        assert environment.get(name) == value
    claimed.claim.release()


def test_each_run_claims_the_first_free_gpu_slot_and_its_lock_is_named_by_its_value(tmp_path):
    slots = gpu_slots(tmp_path, ("0", "1", "2"))
    assert [slot.lock_path.name for slot in slots] == [
        "model-server-gpu-0.lock",
        "model-server-gpu-1.lock",
        "model-server-gpu-2.lock",
    ]
    first, second = (claim_gpu_slot(slots, h100s) for _ in range(2))
    assert (first.slot.value, second.slot.value) == ("0", "1")
    assert second.facts() == {
        "gpu_slot": "1",
        "cuda_visible_devices": "1",
        "cuda_device_order": "PCI_BUS_ID",
        "gpus": [gpu(1)],
    }
    reordered = gpu_slots(tmp_path, ("1", "0", "2"))
    assert claim_gpu_slot(reordered, h100s).slot.value == "2"


@pytest.mark.parametrize(
    "reading",
    [h100s(compute=[0]), h100s(used={0: 2048})],
    ids=["another-users-process", "memory-in-use-with-no-process-listed"],
)
def test_a_gpu_another_job_is_using_keeps_its_slot_busy_whatever_its_lock(tmp_path, reading):
    slots = gpu_slots(tmp_path, ("0", "1"))
    assert claim_gpu_slot(slots, lambda: reading).slot.value == "1"
    with pytest.raises(ModelServerBusyError):
        claim_gpu_slot(gpu_slots(tmp_path, ("0",)), lambda: reading)


def test_without_nvidia_smi_only_the_lock_decides_and_the_gpus_are_unknown(tmp_path):
    slots = gpu_slots(tmp_path, ("0", "1"))
    unread = GpuReading(None, reason="nvidia_smi_unavailable")
    claim = claim_gpu_slot(slots, lambda: unread)
    assert claim.facts() == {
        "gpu_slot": "0",
        "cuda_visible_devices": "0",
        "cuda_device_order": "PCI_BUS_ID",
        "gpus": None,
        "gpus_reason": "nvidia_smi_unavailable",
    }


def test_a_gpu_slot_naming_a_gpu_nvidia_smi_does_not_list_is_skipped_not_fatal(tmp_path):
    two = GpuReading((gpu(0), gpu(1)))
    claim = claim_gpu_slot(gpu_slots(tmp_path, ("7", "1")), lambda: two)
    assert claim.slot.value == "1"
    with pytest.raises(ModelServerBusyError, match="^model_server_busy$") as busy:
        claim_gpu_slot(gpu_slots(tmp_path, ("7", "1")), lambda: two)
    assert busy.value.unusable == ("gpu_slot_unknown_gpu:7: nvidia-smi lists no such GPU",)
    claim.release()
    # Only when no slot is usable at all is the unknown GPU the reason, and it still defers.
    with pytest.raises(ModelServerBusyError, match="gpu_slot_unknown_gpu:7,1,2"):
        claim_gpu_slot(gpu_slots(tmp_path, ("7", "1,2")), lambda: two)
    assert gpu_slot_availability(gpu_slots(tmp_path, ("7",)), lambda: two) == (
        False,
        ("gpu_slot_unknown_gpu:7: nvidia-smi lists no such GPU",),
    )
    # Unread, the slot cannot be judged, and only its lock decides.
    claim_gpu_slot(gpu_slots(tmp_path, ("7",)), lambda: GpuReading(None)).release()


def test_an_unusable_lock_file_skips_its_slot_and_defers_rather_than_failing(tmp_path):
    slots = gpu_slots(tmp_path, ("0", "1"))
    claim_gpu_slot(slots, h100s).release()
    claim_gpu_slot(slots[1:], h100s).release()
    slots[0].lock_path.chmod(0)
    try:
        claim = claim_gpu_slot(slots, h100s)
        assert claim.slot.value == "1"
        with pytest.raises(ModelServerBusyError) as refused:
            claim_gpu_slot(slots, h100s)
        assert refused.value.unusable == (
            f"model_server_lock_unusable: {slots[0].lock_path}: Permission denied",
        )
        assert refused.value.explained().startswith("model_server_busy; model_server_lock_")
        claim.release()
        claimable, unusable = gpu_slot_availability(slots, h100s)
        assert claimable and len(unusable) == 1
        slots[1].lock_path.chmod(0)
        assert gpu_slot_availability(slots, h100s) == (
            False,
            unusable + (f"model_server_lock_unusable: {slots[1].lock_path}: Permission denied",),
        )
    finally:
        for slot in slots:
            slot.lock_path.chmod(0o600)


def test_the_schedulers_probe_reads_the_lock_table_and_never_takes_a_lock(tmp_path):
    slots = gpu_slots(tmp_path, ("0",))
    claim_gpu_slot(slots, h100s).release()
    table = tmp_path / "proc-locks"
    table.write_text("")
    probes = []

    def flock(*args):
        probes.append(args)
        raise AssertionError("the probe took a lock")

    import fcntl

    original = fcntl.flock
    fcntl.flock = flock
    try:
        assert gpu_slot_availability(slots, h100s, locks=table) == (True, ())
    finally:
        fcntl.flock = original
    held = claim_gpu_slot(slots, h100s)
    table.write_text(Path("/proc/locks").read_text())
    assert gpu_slot_availability(slots, h100s, locks=table) == (False, ())
    held.release()
    # A host without GPU Slots never asks nvidia-smi to judge its one lock.
    unpinned = gpu_slots(tmp_path / "unpinned", None)

    def unexpected():
        raise AssertionError("nvidia-smi read for a host without GPU Slots")

    assert gpu_slot_availability(unpinned, unexpected, locks=table) == (True, ())


def smi_output(gpus: bytes, apps: bytes = b"", code: int = 0):
    def run(argv):
        assert "--format=csv,noheader,nounits" in argv
        return code, gpus if argv[1].startswith("--query-gpu=") else apps

    return run


def test_nvidia_smi_is_read_into_facts_and_its_failures_into_reasons():
    reading = read_gpus(
        smi_output(
            b"0, GPU-a, NVIDIA GeForce RTX 3090, 5, 24576, 240.00, 595.91.07\n\n"
            b"1, GPU-b, NVIDIA GeForce RTX 3090, 3000, 24576, [N/A], 595.91.07\n",
            b"\nGPU-b, 4242, 2990\n",
        )
    )
    assert reading.reason is None and reading.compute_uuids == {"GPU-b"}
    assert reading.gpus[0] == {
        "index": 0,
        "uuid": "GPU-a",
        "name": "NVIDIA GeForce RTX 3090",
        "memory_total_mib": 24576,
        "memory_used_mib": 5,
        "power_limit_w": 240,
        "driver_version": "595.91.07",
    }
    assert reading.gpus[1]["power_limit_w"] is None

    def missing(argv):
        raise FileNotFoundError(argv[0])

    def hangs(argv):
        raise subprocess.TimeoutExpired(argv, 10)

    assert read_gpus(missing) == GpuReading(None, reason="nvidia_smi_unavailable")
    assert read_gpus(hangs) == GpuReading(None, reason="nvidia_smi_unavailable")
    assert read_gpus(smi_output(b"", code=9)).reason == "nvidia_smi_failed"
    for output in (
        b"garbage\n",
        b"\xff\xfe, GPU-a, x, 5, 24576, 240, 1\n",
        b"0, GPU-a, x, nan, 24576, 240, 1\n",
        b"0, GPU-a, x, 5, inf, 240, 1\n",
        "\u00b2, GPU-a, x, 5, 24576, 240, 1\n".encode(),
        "0, GPU-a, x, \uff11\uff10\uff12\uff14, 24576, 240, 1\n".encode(),
        b"0, GPU-a, x, 1_0, 24576, 240, 1\n",
        b"0, GPU-a, x, 5, 24576, -1, 1\n",
    ):
        assert read_gpus(smi_output(output)).reason == "nvidia_smi_unreadable", output


def test_a_stuck_nvidia_smi_is_abandoned_within_its_bound(tmp_path, monkeypatch):
    from silverquillm.karn import model_server

    stuck = tmp_path / "nvidia-smi"
    stuck.write_text("#!/bin/sh\nexec sleep 30\n")
    stuck.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    monkeypatch.setattr(model_server, "NVIDIA_SMI_SECONDS", 0.5)
    started = time.monotonic()
    reading = read_gpus()
    assert reading == GpuReading(None, reason="nvidia_smi_unavailable")
    assert time.monotonic() - started < 5


def test_no_second_nvidia_smi_starts_while_an_abandoned_one_lives(monkeypatch):
    from silverquillm.karn import model_server

    stuck = SimpleNamespace(poll=lambda: None)
    monkeypatch.setattr(model_server, "_abandoned", [stuck])

    def never(*args, **kwargs):
        raise AssertionError("a second nvidia-smi started")

    monkeypatch.setattr(model_server.subprocess, "Popen", never)
    assert read_gpus() == GpuReading(None, reason="nvidia_smi_unavailable")
    stuck.poll = lambda: 0
    monkeypatch.setattr(
        model_server.subprocess,
        "Popen",
        lambda *a, **k: SimpleNamespace(communicate=lambda timeout: (b"", None), returncode=0),
    )
    assert read_gpus() == GpuReading(())
    assert model_server._abandoned == []


def test_a_release_while_the_server_lives_keeps_the_slot_until_the_runner_exits(tmp_path):
    import gc

    from silverquillm.karn import model_server

    slots = gpu_slots(tmp_path, ("0",))
    claim = claim_gpu_slot(slots, h100s)
    server = SimpleNamespace(stopped=False)
    claim.link(server)
    claim.release()
    with pytest.raises(ModelServerBusyError):
        claim_gpu_slot(slots, h100s)
    # Dropping every reference to the claim does not release a kept lock either.
    kept = len(model_server._kept_locks)
    del claim
    gc.collect()
    with pytest.raises(ModelServerBusyError):
        claim_gpu_slot(slots, h100s)
    assert len(model_server._kept_locks) == kept
    model_server._kept_locks.pop().close()
    stopped = claim_gpu_slot(slots, h100s)
    stopped.link(SimpleNamespace(stopped=True))
    stopped.release()
    claim_gpu_slot(slots, h100s).release()


def test_with_gpu_slots_the_slots_selection_overrides_the_runners(served, tmp_path):
    runner = {
        "PATH": "/bin",
        "CUDA_VISIBLE_DEVICES": "0,1,2,3",
        "CUDA_DEVICE_ORDER": "FASTEST_FIRST",
    }
    runner |= {"LLAMA_ARG_CTX_SIZE": "4096", "LD_LIBRARY_PATH": "/opt/old"}
    pinned = ModelServerHost(served.host.models_dir, served.host.llama_cpp, {}, ("0", "1"))
    plan = plan_model_server(served.spec, pinned, served.state)
    claimed = [claim_model_server(plan, h100s, runner) for _ in range(2)]
    environment = server_environment(
        served.spec, {}, tmp_path, runner, gpu=claimed[1].claim.environment
    )
    assert environment["CUDA_VISIBLE_DEVICES"] == "1"
    assert environment["CUDA_DEVICE_ORDER"] == "PCI_BUS_ID"
    assert "LLAMA_ARG_CTX_SIZE" not in environment and "LD_LIBRARY_PATH" not in environment
    unpinned = server_environment(served.spec, {}, tmp_path, runner)
    assert unpinned["CUDA_VISIBLE_DEVICES"] == "0,1,2,3"
    assert "LLAMA_ARG_CTX_SIZE" not in unpinned and "LD_LIBRARY_PATH" not in unpinned
    host = claimed[1].to_dict()["host"]
    assert host["gpu_slot"] == "1" and host["gpus"] == [gpu(1)]
    assert host["binary_sha256"] == hashlib.sha256(served.binary.read_bytes()).hexdigest()
    with ModelRelayCollector(tmp_path / "run", plan=claimed[1]):
        served_environment = json.loads(Path(str(served.binary) + ".env").read_text())
    assert served_environment["CUDA_VISIBLE_DEVICES"] == "1"
    assert served_environment["CUDA_DEVICE_ORDER"] == "PCI_BUS_ID"


def test_the_collector_releases_its_gpu_slot_once_the_server_stops(served, tmp_path):
    plan = plan_model_server(served.spec, served.host, served.state)
    claimed = claim_model_server(plan)
    with ModelRelayCollector(tmp_path / "run", plan=claimed) as collector:
        with pytest.raises(ModelServerBusyError):
            claim_model_server(plan)
        assert collector.facts["host"]["gpu_slot"] is None
    claim_model_server(plan).claim.release()


def test_a_server_that_outlives_its_stop_keeps_its_gpu_slot_held(served, tmp_path, monkeypatch):
    from silverquillm.karn import model_server

    plan = plan_model_server(served.spec, served.host, served.state)
    claimed = claim_model_server(plan)

    def stuck_exit(self, *_):
        raise subprocess.TimeoutExpired("llama-server", 30)

    monkeypatch.setattr(model_server.LlamaServer, "__exit__", stuck_exit)
    collector = ModelRelayCollector(tmp_path / "run", plan=claimed)
    with pytest.raises(subprocess.TimeoutExpired), collector:
        pass
    with pytest.raises(ModelServerBusyError):
        claim_model_server(plan)
    claimed.claim.release()
    with pytest.raises(ModelServerBusyError):
        claim_model_server(plan)
    collector.llama.process.kill()
    collector.llama.process.wait()


def pinned_run(served, tmp_path, slots):
    opts = model_server_run(served, tmp_path)
    opts["model_server_host"] = ModelServerHost(
        served.host.models_dir, served.host.llama_cpp, {}, slots
    )
    return opts


def test_a_run_claims_its_gpu_slot_before_the_preflight_and_the_version_probe(served, tmp_path):
    from silverquillm.karn.execution import run_benchmark

    opts = pinned_run(served, tmp_path, ("0", "1"))
    slots = gpu_slots(opts["state_root"], ("0", "1"))
    at_preflight = []

    def preflight():
        probe = claim_gpu_slot(slots, h100s)
        at_preflight.append(probe.slot.value)
        probe.release()

    opts["host"] = CountingHost(preflight)
    record = run_benchmark(**opts, run_id="ordered")
    assert at_preflight == ["1"]
    version_environment = json.loads(Path(str(served.binary) + ".version-env").read_text())
    assert version_environment["CUDA_VISIBLE_DEVICES"] == "0"
    assert version_environment["CUDA_DEVICE_ORDER"] == "PCI_BUS_ID"
    assert record.run_metadata["model_server"]["host"]["gpu_slot"] == "0"


def test_a_run_admitted_on_a_stale_reading_costs_no_preflight_or_version_probe(served, tmp_path):
    from silverquillm.karn.execution import run_benchmark

    opts = pinned_run(served, tmp_path, ("0",))
    held = claim_gpu_slot(gpu_slots(opts["state_root"], ("0",)), h100s)
    Path(str(served.binary) + ".version-env").unlink(missing_ok=True)
    preflights = []
    opts["host"] = CountingHost(lambda: preflights.append(1))
    with pytest.raises(ModelServerBusyError):
        run_benchmark(**opts, run_id="stale")
    assert preflights == [] and not Path(str(served.binary) + ".version-env").exists()
    held.release()


def test_a_direct_run_with_no_free_gpu_slot_is_refused_before_any_evidence(served, tmp_path):
    from silverquillm.karn.execution import run_benchmark

    opts = pinned_run(served, tmp_path, ("0",))
    held = claim_model_server(
        plan_model_server(served.spec, opts["model_server_host"], opts["state_root"])
    )
    launched = []
    with pytest.raises(ModelServerBusyError, match="model_server_busy"):
        run_benchmark(**opts, run_id="refused", on_launch=lambda: launched.append(1))
    assert not launched and not (opts["results_dir"] / "refused").exists()
    held.claim.release()


def test_a_run_holds_its_gpu_slot_from_before_launch_until_its_server_stops(served, tmp_path):
    from silverquillm.karn.execution import run_benchmark

    opts = pinned_run(served, tmp_path, ("0", "1"))
    plan = plan_model_server(served.spec, opts["model_server_host"], opts["state_root"])
    selected, at_launch, at_grading = [], [], []

    def probe():
        claim = claim_model_server(plan)
        claim.claim.release()
        return claim.claim.slot.value

    evaluate = opts["grader"].evaluate_run

    def evaluator(*args, **kwargs):
        at_grading.append(probe())
        return evaluate(*args, **kwargs)

    record = run_benchmark(
        **opts,
        run_id="pinned",
        on_gpu_slot_selected=selected.append,
        on_launch=lambda: at_launch.append(probe()),
        evaluator=evaluator,
    )
    assert selected == ["0"] and at_launch == ["1"] and at_grading == ["0"]
    host = record.run_metadata["model_server"]["host"]
    assert host["gpu_slot"] == "0"
    assert host["gpus"] is None and host["gpus_reason"] == "nvidia_smi_unavailable"
    run_input = json.loads((opts["results_dir"] / "pinned" / "run-input.json").read_text())
    assert run_input["model_server"]["host"] == host


def test_failed_requests_and_an_unfinished_run_are_counted_not_hidden():
    events = [
        {
            "id": "a",
            "kind": "response",
            "response_id": "a",
            "status": 200,
            "model": "m",
            "usage": None,
            "timestamp_ms": 1,
            "tool_calls": 0,
        },
        {
            "id": "b",
            "kind": "response",
            "response_id": "b",
            "status": 502,
            "model": None,
            "error": "upstream_failed:OSError",
            "usage": None,
            "timestamp_ms": 2,
            "tool_calls": 0,
        },
    ]
    measurements = summarize_model_events(events, exit_kind="deadline")
    assert measurements["coverage"]["failed_requests"] == 1
    assert len(measurements["requests"]) == 1
    reasons = measurements["usage"]["reasons"]
    assert "response_usage_missing" in reasons and "execution_did_not_complete" in reasons


class NetworkDocker:
    def __init__(self):
        self.commands = []

    def command(self, *args, check=True):
        self.commands.append(args)
        stdout = b""
        if args[:2] == ("network", "inspect"):
            stdout = json.dumps([{"IPAM": {"Config": [{"Subnet": "10.9.0.0/24"}]}}]).encode()
        return SimpleNamespace(returncode=0, stdout=stdout, stderr=b"")

    def inspect_container(self, name):
        return {"NetworkSettings": {"Networks": {"sq-net-r1": {"IPAddress": "10.9.0.2"}}}}

    def remove(self, name):
        self.commands.append(("remove", name))


def test_the_sidecar_is_the_model_server_and_is_not_proxied(tmp_path):
    docker = NetworkDocker()
    policy = {"mode": "restricted", "https_hosts": []}
    with Network(
        docker, "r1", policy, "sha256:" + "1" * 64, tmp_path, model_endpoint="http://h:1/model/x"
    ) as network:
        assert network.hosts == {"model-server": "10.9.0.2"}
        assert network.environment["NO_PROXY"].endswith(",model-server")
        create = next(command for command in docker.commands if command[0] == "create")
        runtime = create.index("--runtime")
        assert create[runtime + 1] == "runc" and runtime < create.index("sha256:" + "1" * 64)
        assert "SILVERQUILLM_MODEL_ENDPOINT=http://h:1/model/x" in create
        assert "SILVERQUILLM_MODEL_CLIENTS=10.9.0.0/24" in create
        assert "SILVERQUILLM_MODEL_TIMEOUT=1800" in create
        ready = next(command for command in docker.commands if command[0] == "exec")
        assert "(3128, 8080)" in ready[-1]
    with pytest.raises(KarnError, match="model_server_requires_restricted_network"):
        Network(
            docker,
            "r2",
            {"mode": "open", "https_hosts": []},
            "x",
            tmp_path,
            model_endpoint="http://h:1/model/x",
        ).__enter__()


def test_a_model_server_run_is_observed_by_its_relay_only():
    from silverquillm.karn.execution import select_native_telemetry

    candidate = SimpleNamespace(runtime=runtime())
    assert select_native_telemetry(candidate, "auto") == {
        "requested": "auto",
        "enabled": True,
        "source": "model_server",
        "adapter": "model_server",
    }
    with pytest.raises(KarnError, match="native_telemetry_unavailable_with_model_server"):
        select_native_telemetry(candidate, "codex")


def test_the_workload_resolves_model_server_without_dns(tmp_path):
    from silverquillm.karn.host import DockerHost

    docker = NetworkDocker()
    network = SimpleNamespace(
        network="sq-net-r1",
        policy={"mode": "restricted", "https_hosts": []},
        hosts={"model-server": "10.9.0.2"},
    )
    candidate = SimpleNamespace(
        runtime={
            "sudo": False,
            "bootstrap": None,
            "resources": {"cpus": None, "memory_bytes": None, "pids": None},
        },
        image_id="sha256:" + "1" * 64,
    )
    DockerHost(docker=docker)._create(
        candidate, "sq-run-r1", "r1", ["pi"], "1000:1000", [], network, {}
    )
    create = docker.commands[0]
    assert create[create.index("--add-host") + 1] == "model-server:10.9.0.2"
    assert create[create.index("--dns") + 1] == "127.0.0.1"


def test_the_host_config_names_builds_and_the_models_directory(tmp_path):
    from silverquillm.host_config import HostConfigError, load_host_config

    path = tmp_path / "config.toml"
    path.write_text(
        '[model_server]\nmodels_dir = "models"\n'
        '[model_server.llama_cpp]\nb12182 = "/opt/llama/b12182/llama-server"\n'
    )
    config = load_host_config(path)
    assert config.models_dir == tmp_path / "models"
    assert config.llama_cpp == {"b12182": Path("/opt/llama/b12182/llama-server")}
    path.write_text('[model_server.llama_cpp]\nlatest = "/opt/llama-server"\n')
    with pytest.raises(HostConfigError, match="maps builds like b12182"):
        load_host_config(path)
    path.write_text('[model_server]\nbinary = "/opt/llama-server"\n')
    with pytest.raises(HostConfigError, match="takes only models_dir, llama_cpp, environment"):
        load_host_config(path)


@pytest.mark.parametrize(
    "name", ["GGML_VK_VISIBLE_DEVICES", "HIP_VISIBLE_DEVICES", "ROCR_VISIBLE_DEVICES"]
)
def test_only_the_gpu_selection_chooses_gpus(name):
    from silverquillm.karn.model_server import environment_refusal

    assert environment_refusal({name: "0"}) == "refused:" + name
    assert environment_refusal({name: "0"}, host=True) == "refused:" + name


def test_the_host_config_lists_gpu_slots_that_never_share_a_gpu(tmp_path):
    from silverquillm.host_config import load_host_config

    path = tmp_path / "config.toml"
    assert load_host_config(path).gpu_slots is None
    path.write_text('[model_server]\ngpu_slots = ["0", "1", "2,3"]\n')
    assert load_host_config(path).gpu_slots == ("0", "1", "2,3")


@pytest.mark.parametrize(
    ("slots", "reason"),
    [
        ('["0", "0,1"]', "may not name a GPU twice"),
        ('["1", "1"]', "may not name a GPU twice"),
        ('["0,0"]', "may not name a GPU twice"),
        ("[]", "non-empty list"),
        ('"0"', "non-empty list"),
        ('["0, 1"]', "GPU indices"),
        ('["01"]', "GPU indices"),
        ('["GPU-abc"]', "GPU indices"),
        ('["\u00b2"]', "GPU indices"),
        ('["\u0661"]', "GPU indices"),
        ('[""]', "GPU indices"),
        ("[0]", "GPU indices"),
    ],
)
def test_gpu_slots_that_would_share_or_misname_a_gpu_are_refused(tmp_path, slots, reason):
    from silverquillm.host_config import HostConfigError, load_host_config

    path = tmp_path / "config.toml"
    path.write_text(f"[model_server]\ngpu_slots = {slots}\n")
    with pytest.raises(HostConfigError, match=reason):
        load_host_config(path)


def test_a_body_larger_than_one_read_reaches_the_relay_whole(served, tmp_path):
    plan = plan_model_server(served.spec, served.host, served.state)
    with ModelRelayCollector(tmp_path / "run", plan=plan) as collector:
        forward = ModelForwardServer(("127.0.0.1", 0), collector.endpoint)
        thread = threading.Thread(target=forward.serve_forever, daemon=True)
        thread.start()
        try:
            long_history = [{"role": "user", "content": "x" * 4_000_000}]
            status, body = post(
                f"http://127.0.0.1:{forward.server_address[1]}/v1/chat/completions",
                {"stream": True, "messages": long_history},
            )
            assert status == 200 and b'"usage"' in body
        finally:
            forward.shutdown()
            forward.server_close()
            thread.join()
        assert len(collector.finalize(exit_kind="completed")["requests"]) == 1


def test_the_sidecar_serves_only_its_own_runs_network(served, tmp_path):
    plan = plan_model_server(served.spec, served.host, served.state)
    with ModelRelayCollector(tmp_path / "run", plan=plan) as collector:
        forward = ModelForwardServer(("127.0.0.1", 0), collector.endpoint, "10.9.0.0/24")
        thread = threading.Thread(target=forward.serve_forever, daemon=True)
        thread.start()
        try:
            with socket.create_connection(forward.server_address, timeout=5) as client:
                client.sendall(b"GET /v1/models HTTP/1.1\r\n\r\n")
                assert client.recv(4096) == b""
        finally:
            forward.shutdown()
            forward.server_close()
            thread.join()
        assert collector.finalize(exit_kind="completed")["coverage"]["relayed_requests"] == 0


def test_workload_content_is_kept_bounded_and_overrides_are_recorded(served, tmp_path):
    plan = plan_model_server(served.spec, served.host, served.state)
    run_dir = tmp_path / "run"
    with ModelRelayCollector(run_dir, plan=plan) as collector:
        post(
            collector.endpoint + "/v1/chat/completions",
            {
                "model": "m" * 100_000,
                "temperature": 0,
                "messages": [{"role": "user", "content": "x" * 2_000_000}],
            },
        )
        with pytest.raises(urllib.error.HTTPError) as refused:
            post(collector.endpoint + "/v1/chat/completions", {"n": 4, "messages": []})
        assert refused.value.code == 400
        post(collector.endpoint + "/v1/chat/completions", {"messages": 5})
        measurements = collector.finalize(exit_kind="completed")
    start, event, _, malformed = collector.events
    assert start["kind"] == "request_started" and start["id"] == event["id"]
    assert start["requested_model"]["truncated_from_chars"] == 100_002
    assert event["requested_model"]["truncated_from_chars"] == 100_002
    assert event["request_parameters"] == {"temperature": 0}
    assert malformed["request_messages"] is None and malformed["status"] == 200
    assert (run_dir / "observations.events.jsonl").stat().st_size < 20_000
    kept = json.loads((run_dir / "model-transcript.jsonl").open().readline())["new_messages"]
    assert len(kept["head"]) == 1024 * 1024
    assert measurements["coverage"]["requests_with_parameter_overrides"] == 1


def test_split_models_are_refused_since_only_one_file_is_verified():
    document = spec_document(model={"file": "Qwen-BF16-00001-of-00002.gguf", "sha256": "0" * 64})
    with pytest.raises(KarnError, match="model_server_model_invalid"):
        model_server_spec(runtime(document))


def test_lost_or_repeated_usage_leaves_usage_partial():
    base = {"kind": "response", "status": 200, "model": "m", "timestamp_ms": 1, "tool_calls": 0}
    usage = {
        key: 1
        for key in (
            "input_tokens",
            "cached_input_tokens",
            "output_tokens",
            "total_tokens",
            "reasoning_output_tokens",
        )
    }
    usage["cache_write_input_tokens"] = 0
    lost = [
        {**base, "id": "a", "response_id": "a", "usage": usage},
        {**base, "id": "b", "response_id": "b", "usage": None, "error": "client_disconnected"},
    ]
    reasons = summarize_model_events(lost, exit_kind="completed")["usage"]["reasons"]
    assert reasons == ["relayed_request_incomplete"]
    repeated = [{**base, "id": "a", "response_id": "a", "usage": usage, "usage_reports": 4}]
    reasons = summarize_model_events(repeated, exit_kind="completed")["usage"]["reasons"]
    assert reasons == ["multiple_usage_reports"]


def held(served, count=1):
    marker = Path(str(served.binary) + ".held")
    for _ in range(200):
        if marker.exists() and len(marker.read_text()) >= count:
            return
        time.sleep(0.05)
    raise AssertionError("the fake server never held a request")


def in_background(url, content, *, stream=True):
    outcome = {}

    def send():
        try:
            outcome["status"] = post(
                url, {"stream": stream, "messages": [{"role": "user", "content": content}]}
            )[0]
        except Exception as error:  # noqa: BLE001 -- the client only reports what it saw.
            outcome["error"] = type(error).__name__

    thread = threading.Thread(target=send, daemon=True)
    thread.start()
    return thread, outcome


def replayed(run_dir, exit_kind):
    events = [json.loads(line) for line in (run_dir / "observations.events.jsonl").open()]
    return events, summarize_events(events, exit_kind=exit_kind, adapter="model_server")


def test_a_request_without_its_first_byte_at_finalize_is_cancelled_and_counted(served, tmp_path):
    plan = plan_model_server(served.spec, served.host, served.state)
    run_dir = tmp_path / "run"
    with ModelRelayCollector(run_dir, plan=plan) as collector:
        in_background(collector.endpoint + "/v1/chat/completions", "hold")
        held(served)
        started = time.monotonic()
        measurements = collector.finalize(exit_kind="deadline")
        assert time.monotonic() - started < 5
        Path(str(served.binary) + ".release").write_text("")
        time.sleep(0.3)
    assert measurements["coverage"]["relayed_requests"] == 1
    assert measurements["coverage"]["failed_requests"] == 1
    assert "relayed_request_incomplete" in measurements["usage"]["reasons"]
    events, replay = replayed(run_dir, "deadline")
    assert [event["kind"] for event in events] == ["request_started", "response"]
    assert events[1]["error"] == "cancelled_at_finalize"
    assert replay["coverage"] == measurements["coverage"]
    assert replay["usage"] == measurements["usage"]


def test_a_stream_cut_mid_response_is_never_counted_complete(served, tmp_path):
    plan = plan_model_server(served.spec, served.host, served.state)
    run_dir = tmp_path / "run"
    with ModelRelayCollector(run_dir, plan=plan) as collector:
        in_background(collector.endpoint + "/v1/chat/completions", "hold-stream")
        held(served)
        measurements = collector.finalize(exit_kind="deadline")
    assert measurements["requests"] == []
    assert measurements["coverage"]["failed_requests"] == 1
    events, replay = replayed(run_dir, "deadline")
    assert events[-1]["status"] == 200 and events[-1]["error"] == "cancelled_at_finalize"
    assert replay["coverage"] == measurements["coverage"]


def test_concurrent_requests_settle_once_each_at_finalize(served, tmp_path):
    plan = plan_model_server(served.spec, served.host, served.state)
    run_dir = tmp_path / "run"
    with ModelRelayCollector(run_dir, plan=plan) as collector:
        url = collector.endpoint + "/v1/chat/completions"
        assert post(url, {"messages": [{"role": "user", "content": "done"}]})[0] == 200
        in_background(url, "hold")
        in_background(url, "hold-stream")
        held(served, 2)
        measurements = collector.finalize(exit_kind="deadline")
        assert collector.finalize(exit_kind="deadline")["coverage"] == measurements["coverage"]
    assert measurements["coverage"]["relayed_requests"] == 3
    assert measurements["coverage"]["failed_requests"] == 2
    assert len(measurements["requests"]) == 1
    events, replay = replayed(run_dir, "deadline")
    assert sum(event["kind"] == "response" for event in events) == 3
    assert replay["coverage"] == measurements["coverage"]
    assert replay["requests"] == measurements["requests"]


def test_a_request_finishing_as_the_run_ends_is_counted_once(served, tmp_path):
    plan = plan_model_server(served.spec, served.host, served.state)
    run_dir = tmp_path / "run"
    with ModelRelayCollector(run_dir, plan=plan) as collector:
        thread, _ = in_background(collector.endpoint + "/v1/chat/completions", "hold")
        held(served)
        Path(str(served.binary) + ".release").write_text("")
        measurements = collector.finalize(exit_kind="completed")
        thread.join(5)
    assert measurements["coverage"]["relayed_requests"] == 1
    events, replay = replayed(run_dir, "completed")
    assert sum(event["kind"] == "response" for event in events) == 1
    assert replay["coverage"] == measurements["coverage"]
    assert replay["requests"] == measurements["requests"]


def test_a_start_with_no_terminal_record_is_unfinished_for_recovery():
    events = [
        {"id": "a", "kind": "request_started", "timestamp_ms": 1},
        {
            "id": "a",
            "kind": "response",
            "response_id": "x",
            "status": 200,
            "model": "m",
            "usage": None,
            "timestamp_ms": 1,
            "tool_calls": 0,
        },
        {"id": "b", "kind": "request_started", "timestamp_ms": 2},
        {"id": "b", "kind": "request_started", "timestamp_ms": 2},
    ]
    measurements = summarize_model_events(events, exit_kind="interrupted")
    assert measurements["coverage"]["relayed_requests"] == 2
    assert measurements["coverage"]["failed_requests"] == 1
    assert measurements["coverage"]["unfinished_requests"] == 1
    assert len(measurements["requests"]) == 1
    assert "relayed_request_incomplete" in measurements["usage"]["reasons"]


class RelayHost:
    """A workload that asks the run's model server one question and stops."""

    def __init__(self):
        from .test_karn_execution import FixtureHost

        self.inner = FixtureHost()
        self.docker = self.inner.docker

    def preflight(self, candidate, budget_seconds):
        pass

    def run(self, candidate, workspace, evidence_dir, prompt, *, model_endpoint, **kwargs):
        post(
            model_endpoint + "/v1/chat/completions",
            {"messages": [{"role": "user", "content": "go"}]},
        )
        return self.inner.run(candidate, workspace, evidence_dir, prompt, **kwargs)


class CountingHost(RelayHost):
    def __init__(self, on_preflight):
        super().__init__()
        self.on_preflight = on_preflight

    def preflight(self, candidate, budget_seconds):
        self.on_preflight()


def model_server_run(served, tmp_path):
    from .test_karn_execution import options
    from .test_karn_host import make_candidate

    document = spec_document(model={"file": "model.gguf", "sha256": served.spec.model_sha256})
    candidate = make_candidate(
        tmp_path / "recipe",
        network={"mode": "restricted", "https_hosts": []},
        environment={
            "CONSTRUCT_MODEL": "qwen3.8-27b",
            "CONSTRUCT_PI_BASE_URL": MODEL_SERVER_URL,
            MODEL_SERVER_ENV: json.dumps(document),
        },
    )
    return options(
        tmp_path,
        build_output=candidate.build_output,
        host=RelayHost(),
        model_server_host=served.host,
        collector_host="127.0.0.1",
    )


def interrupted_run(opts, run_id):
    from silverquillm.karn.execution import run_benchmark

    def runner_dies(*args, **kwargs):
        raise SystemExit(91)

    with pytest.raises(SystemExit):
        run_benchmark(**opts, run_id=run_id, evaluator=runner_dies)
    return opts["results_dir"] / run_id


def recover(opts, run_id, monkeypatch, tmp_path):
    from silverquillm.karn import recovery

    docker = SimpleNamespace(stop_and_confirm=lambda *args: None, cleanup_run=lambda *args: None)
    monkeypatch.setattr(
        recovery,
        "DockerHost",
        lambda **kwargs: SimpleNamespace(docker=docker, plugin_cache=tmp_path / "cache"),
    )
    keys = ("bench_root", "results_dir", "results_repo", "state_root", "grader")
    return recovery.recover_benchmark(run_id=run_id, spec={}, **{key: opts[key] for key in keys})


def test_recovery_keeps_the_server_the_run_verified_without_reverifying(
    served, tmp_path, monkeypatch
):
    opts = model_server_run(served, tmp_path)
    run_dir = interrupted_run(opts, "cut")
    inputs = json.loads((run_dir / "run-input.json").read_text())
    assert inputs["model_server"]["model_sha256_verified"] is True
    # The host's files are gone by the time the run is recovered; recovery never reads them.
    served.binary.unlink()
    (served.host.models_dir / "model.gguf").unlink()
    recovered = recover(opts, "cut", monkeypatch, tmp_path)
    server = recovered.run_metadata["model_server"]
    assert server == inputs["model_server"]
    assert server["model"]["sha256"] == served.spec.model_sha256
    assert server["model_bytes"] == len(b"GGUF weights")
    assert recovered.run_metadata["native_telemetry"]["adapter"] == "model_server"
    measurements = recovered.run_metadata["measurements"]
    assert measurements["coverage"]["relayed_requests"] == 1
    assert measurements["requests"][0]["model"] == "qwen3.8-27b"


def test_a_recovered_record_keeps_the_gpu_selection_its_run_recorded(served, tmp_path, monkeypatch):
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "1")
    monkeypatch.setenv("CUDA_DEVICE_ORDER", "FASTEST_FIRST")
    opts = model_server_run(served, tmp_path)
    interrupted_run(opts, "selected")
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "0,1")
    monkeypatch.delenv("CUDA_DEVICE_ORDER")
    recovered = recover(opts, "selected", monkeypatch, tmp_path)
    host = recovered.run_metadata["model_server"]["host"]
    assert (host["gpu_slot"], host["cuda_visible_devices"], host["cuda_device_order"]) == (
        None,
        "1",
        "FASTEST_FIRST",
    )
    assert host["gpus"] is None and host["gpus_reason"] == "nvidia_smi_unavailable"


def test_a_run_that_failed_before_verifying_recovers_with_verification_unknown(
    served, tmp_path, monkeypatch
):
    from silverquillm.karn import model_server

    opts = model_server_run(served, tmp_path)

    def runner_dies(path):
        raise SystemExit(91)

    with monkeypatch.context() as patch:
        patch.setattr(model_server, "file_sha256", runner_dies)
        with pytest.raises(SystemExit):
            from silverquillm.karn.execution import run_benchmark

            run_benchmark(**opts, run_id="unverified")
    recovered = recover(opts, "unverified", monkeypatch, tmp_path)
    server = recovered.run_metadata["model_server"]
    assert server["model_sha256_verified"] is None
    assert server["model"]["sha256"] == served.spec.model_sha256
    assert "model_bytes" not in server
    assert recovered.run_metadata["measurements"]["coverage"]["relayed_requests"] == 0


def test_a_changed_model_file_is_recorded_unverified_and_never_served(served, tmp_path):
    from silverquillm.karn.execution import run_benchmark

    opts = model_server_run(served, tmp_path)
    (served.host.models_dir / "model.gguf").write_bytes(b"other weights")
    record = run_benchmark(**opts, run_id="changed")
    assert record.run_metadata["model_server"]["model_sha256_verified"] is None
    assert record.run_metadata["execution"]["error"] == "model_digest_mismatch"


def test_a_close_delimited_stream_is_cancelled_without_waiting(served, tmp_path):
    plan = plan_model_server(served.spec, served.host, served.state)
    run_dir = tmp_path / "run"
    with ModelRelayCollector(run_dir, plan=plan) as collector:
        in_background(collector.endpoint + "/v1/chat/completions", "hold-close")
        held(served)
        started = time.monotonic()
        measurements = collector.finalize(exit_kind="deadline")
        assert time.monotonic() - started < 5
    events, replay = replayed(run_dir, "deadline")
    assert events[-1]["error"] == "cancelled_at_finalize"
    assert measurements["coverage"]["unfinished_requests"] == 0
    assert replay["coverage"] == measurements["coverage"]


def failing_writes(monkeypatch, sink, plan):
    """Makes the next appends to ``sink`` go as ``plan`` says: None writes, "error" writes
    nothing and fails, "partial" writes half the line and then fails."""
    from silverquillm.karn import model_server

    real, plan = model_server.os.write, list(plan)

    def write(fd, data):
        if fd != sink.fd or not plan or (step := plan.pop(0)) is None:
            return real(fd, data)
        if step == "partial":
            plan.insert(0, "error")
            return real(fd, bytes(data[: len(data) // 2]))
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(model_server.os, "write", write)


def test_a_start_that_cannot_be_written_is_refused_not_relayed(served, tmp_path, monkeypatch):
    plan = plan_model_server(served.spec, served.host, served.state)
    run_dir = tmp_path / "run"
    with ModelRelayCollector(run_dir, plan=plan) as collector:
        failing_writes(monkeypatch, collector._sink, ["error"])
        with pytest.raises(urllib.error.HTTPError) as refused:
            post(collector.endpoint + "/v1/chat/completions", {"messages": []})
        assert refused.value.code == 503
        started = time.monotonic()
        measurements = collector.finalize(exit_kind="completed")
        assert time.monotonic() - started < 5
    assert measurements["coverage"]["relayed_requests"] == 0
    assert not Path(str(served.binary) + ".held").exists()


def ask(collector, content, *, stream=True):
    return post(
        collector.endpoint + "/v1/chat/completions",
        {"stream": stream, "messages": [{"role": "user", "content": content}]},
    )


def assert_replay_agrees(run_dir, measurements, exit_kind="completed"):
    lines = (run_dir / "observations.events.jsonl").read_text().splitlines()
    events = [json.loads(line) for line in lines]
    replay = summarize_events(events, exit_kind=exit_kind, adapter="model_server")
    for key in ("coverage", "usage", "requests", "agent_turns"):
        assert replay[key] == measurements[key], key
    return events


@pytest.mark.parametrize(
    ("content", "stream", "error"),
    [
        ("eof-stream", True, "upstream_response_incomplete"),
        ("eof-after-finish", True, "upstream_response_incomplete"),
        ("truncated", False, "upstream_response_truncated"),
        ("malformed", False, "upstream_response_incomplete"),
    ],
)
def test_an_upstream_that_ends_before_its_completion_counts_failed(
    served, tmp_path, content, stream, error
):
    plan = plan_model_server(served.spec, served.host, served.state)
    run_dir = tmp_path / "run"
    with ModelRelayCollector(run_dir, plan=plan) as collector:
        assert ask(collector, content, stream=stream)[0] == 200
        measurements = collector.finalize(exit_kind="completed")
    assert measurements["requests"] == []
    assert measurements["coverage"]["failed_requests"] == 1
    assert measurements["coverage"]["unfinished_requests"] == 0
    assert "relayed_request_incomplete" in measurements["usage"]["reasons"]
    events = assert_replay_agrees(run_dir, measurements)
    assert events[-1]["error"] == error
    transcript = json.loads((run_dir / "model-transcript.jsonl").read_text())
    assert transcript["error"] == error
    if stream:
        assert transcript["response"]["content"] == "partial"


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("content", ["done", "no-usage"])
def test_a_finished_response_counts_whether_or_not_it_reports_usage(
    served, tmp_path, content, stream
):
    plan = plan_model_server(served.spec, served.host, served.state)
    run_dir = tmp_path / "run"
    with ModelRelayCollector(run_dir, plan=plan) as collector:
        ask(collector, content, stream=stream)
        measurements = collector.finalize(exit_kind="completed")
    assert measurements["coverage"]["failed_requests"] == 0
    assert len(measurements["requests"]) == 1
    reasons = measurements["usage"]["reasons"]
    assert ("response_usage_missing" in reasons) == (content == "no-usage")
    assert_replay_agrees(run_dir, measurements)


@pytest.mark.parametrize(
    ("plan", "failed", "unfinished"),
    [
        # The terminal write fails; its fallback is written and counts the request failed.
        ([None, "error"], 1, 0),
        # Half a line is written before the failure; it is cut back before the fallback.
        ([None, "partial"], 1, 0),
        # Nothing more can be written: the durable start leaves the request unfinished.
        ([None, *["error"] * 5], 1, 1),
    ],
)
def test_a_terminal_event_counts_only_once_it_is_written(
    served, tmp_path, monkeypatch, plan, failed, unfinished
):
    run_dir = tmp_path / "run"
    server = plan_model_server(served.spec, served.host, served.state)
    with ModelRelayCollector(run_dir, plan=server) as collector:
        failing_writes(monkeypatch, collector._sink, plan)
        ask(collector, "done")
        measurements = collector.finalize(exit_kind="completed")
    assert measurements["requests"] == []
    assert measurements["coverage"]["failed_requests"] == failed
    assert measurements["coverage"]["unfinished_requests"] == unfinished
    assert_replay_agrees(run_dir, measurements)


def test_a_file_that_cannot_be_cut_back_stops_admitting(served, tmp_path, monkeypatch):
    from silverquillm.karn import model_server

    run_dir = tmp_path / "run"
    server = plan_model_server(served.spec, served.host, served.state)
    with ModelRelayCollector(run_dir, plan=server) as collector:
        failing_writes(monkeypatch, collector._sink, [None, "partial"])
        real = model_server.os.ftruncate

        def ftruncate(fd, length):
            if fd == collector._sink.fd:
                raise OSError(5, "Input/output error")
            return real(fd, length)

        monkeypatch.setattr(model_server.os, "ftruncate", ftruncate)
        ask(collector, "done")
        with pytest.raises(urllib.error.HTTPError) as refused:
            ask(collector, "again")
        assert refused.value.code == 503
        measurements = collector.finalize(exit_kind="completed")
    assert measurements["coverage"]["relayed_requests"] == 1
    assert measurements["coverage"]["unfinished_requests"] == 1
    # Recovery reads the whole lines before the cut and counts the same request unfinished.
    first, cut = (run_dir / "observations.events.jsonl").read_text().splitlines()
    replay = summarize_events([json.loads(first)], exit_kind="completed", adapter="model_server")
    assert replay["coverage"] == measurements["coverage"]
    with pytest.raises(ValueError):
        json.loads(cut)


def test_a_lost_transcript_row_never_changes_the_requests_record(served, tmp_path, monkeypatch):
    run_dir = tmp_path / "run"
    server = plan_model_server(served.spec, served.host, served.state)
    with ModelRelayCollector(run_dir, plan=server) as collector:
        failing_writes(monkeypatch, collector._transcript, ["error"])
        ask(collector, "done")
        ask(collector, "again")
        measurements = collector.finalize(exit_kind="completed")
    assert len(measurements["requests"]) == 2
    assert measurements["coverage"]["failed_requests"] == 0
    assert measurements["coverage"]["transcript_rows_missing"] == 1
    events = assert_replay_agrees(run_dir, measurements)
    assert sum(event["kind"] == "response" for event in events) == 2
    assert len((run_dir / "model-transcript.jsonl").read_text().splitlines()) == 1


def test_a_cancelled_request_whose_record_cannot_be_written_stays_unfinished(
    served, tmp_path, monkeypatch
):
    run_dir = tmp_path / "run"
    server = plan_model_server(served.spec, served.host, served.state)
    with ModelRelayCollector(run_dir, plan=server) as collector:
        failing_writes(monkeypatch, collector._sink, [None, *["error"] * 5])
        in_background(collector.endpoint + "/v1/chat/completions", "hold")
        held(served)
        measurements = collector.finalize(exit_kind="deadline")
    assert measurements["coverage"]["unfinished_requests"] == 1
    assert_replay_agrees(run_dir, measurements, "deadline")


def events_file_faults(monkeypatch, plan, *, cut_back=True):
    """Runs ``plan`` (as ``failing_writes`` does, plus "unterminated", which writes all but
    the newline) against the events file of whatever run starts next; with ``cut_back``
    false, cutting a failed append back fails too."""
    from silverquillm.karn import model_server

    files, real_init = [], model_server._EventFile.__init__
    real_write, real_truncate, plan = model_server.os.write, model_server.os.ftruncate, list(plan)

    def init(self, path):
        real_init(self, path)
        if path.name == "observations.events.jsonl":
            files.append(self.fd)

    def write(fd, data):
        if fd not in files or not plan or (step := plan.pop(0)) is None:
            return real_write(fd, data)
        if step in ("partial", "unterminated"):
            plan.insert(0, "error")
            return real_write(fd, bytes(data[: len(data) // 2 if step == "partial" else -1]))
        raise OSError(28, "No space left on device")

    def ftruncate(fd, length):
        if fd in files and not cut_back:
            raise OSError(5, "Input/output error")
        return real_truncate(fd, length)

    monkeypatch.setattr(model_server._EventFile, "__init__", init)
    monkeypatch.setattr(model_server.os, "write", write)
    monkeypatch.setattr(model_server.os, "ftruncate", ftruncate)


@pytest.mark.parametrize(
    ("plan", "requests", "tail_cut"),
    [
        # The terminal event is whole JSON short of its newline, and cannot be cut back.
        ([None, "unterminated"], 0, True),
        # Half the terminal event is left, and cannot be cut back.
        ([None, "partial"], 0, True),
        # Every line is whole.
        ([], 1, False),
    ],
)
def test_recovery_reads_only_the_lines_the_relay_committed(
    served, tmp_path, monkeypatch, plan, requests, tail_cut
):
    opts = model_server_run(served, tmp_path)
    with monkeypatch.context() as patch:
        events_file_faults(patch, plan, cut_back=False)
        run_dir = interrupted_run(opts, "tail")
    live = json.loads((run_dir / "observations.json").read_text())
    recovered = recover(opts, "tail", monkeypatch, tmp_path).run_metadata["measurements"]
    assert len(live["requests"]) == len(recovered["requests"]) == requests
    assert recovered["coverage"] == live["coverage"]
    assert recovered["usage"]["value"] == live["usage"]["value"]
    assert ("interrupted_observation_line" in recovered["usage"]["reasons"]) == tail_cut


def test_a_runner_that_died_before_a_newline_leaves_its_request_unfinished(
    served, tmp_path, monkeypatch
):
    opts = model_server_run(served, tmp_path)
    run_dir = interrupted_run(opts, "died")
    events = run_dir / "observations.events.jsonl"
    # The runner died between the event's last two writes: the line parses but never ended.
    events.write_bytes(events.read_bytes().removesuffix(b"\n"))
    assert json.loads(events.read_text().splitlines()[-1])["kind"] == "response"
    measurements = recover(opts, "died", monkeypatch, tmp_path).run_metadata["measurements"]
    assert measurements["requests"] == []
    assert measurements["coverage"]["unfinished_requests"] == 1
    assert "interrupted_observation_line" in measurements["usage"]["reasons"]


@pytest.mark.parametrize("alias", ["gpt-6-sol", "qwen3.8-27b"])
def test_a_local_model_is_never_priced_as_a_hosted_one(served, tmp_path, alias):
    spec = model_server_spec(
        runtime(
            spec_document(model={"file": "model.gguf", "sha256": served.spec.model_sha256}),
            CONSTRUCT_MODEL=alias,
        )
    )
    run_dir = tmp_path / "run"
    with ModelRelayCollector(run_dir, plan=plan_model_server(spec, served.host, served.state)) as c:
        ask(c, "done")
        measurements = c.finalize(exit_kind="completed")
    assert measurements["requests"][0]["model"] == alias
    _, replay = replayed(run_dir, "completed")
    for summary in (measurements, replay):
        assert [row["usd"] for row in summary["request_prices"]] == [None]
        assert summary["request_prices"][0]["reasons"] == ["model_price_unavailable"]
        assert summary["estimated_cost"]["value"] is None
        assert "model_price_unavailable" in summary["estimated_cost"]["reasons"]
        assert summary["cost_breakdown"]["value"] is None
        assert summary["price_table"]["models"] == {}
        # No Reported Cost and no price: the Run Cost is the missing estimate, never zero.
        assert summary["run_cost"]["source"] == "estimated"
        assert summary["run_cost"]["value"] is None
        assert summary["run_cost"]["completeness"] == "missing"
        assert "model_price_unavailable" in summary["run_cost"]["reasons"]
        assert summary["cost_verification"] is None
        assert summary["cost_warnings"] == []
        cost, source = monitor_run_cost(summary)
        assert (cost["value"], source) == (None, "estimated")


def assert_unpriced(measurements):
    """A local model's run has no cost, never a zero one, and readers agree (ADR-023)."""
    for name in ("estimated_cost", "run_cost"):
        assert measurements[name]["value"] is None
        assert measurements[name]["completeness"] == "missing"
        assert "model_price_unavailable" in measurements[name]["reasons"]
    assert measurements["run_cost"]["source"] == "estimated"
    assert measurements["cost_breakdown"]["value"] is None
    assert measurements["cost_verification"] is None
    assert measurements["cost_warnings"] == []
    cost, source = monitor_run_cost(measurements)
    assert (cost["value"], source) == (None, "estimated")


FAILED = {
    "id": "f",
    "kind": "response",
    "response_id": "f",
    "status": 502,
    "model": None,
    "error": "upstream_failed:OSError",
    "usage": None,
    "timestamp_ms": 2,
    "tool_calls": 0,
}


@pytest.mark.parametrize(
    ("events", "exit_kind"),
    [
        ([], "completed"),
        ([], "interrupted"),
        ([{"id": "f", "kind": "request_started", "timestamp_ms": 1}, FAILED], "completed"),
        ([{"id": "u", "kind": "request_started", "timestamp_ms": 1}], "deadline"),
    ],
    ids=["no-requests", "interrupted-empty", "only-failed", "only-unfinished"],
)
def test_a_local_run_without_a_successful_request_is_never_priced(events, exit_kind):
    live = summarize_model_events(events, exit_kind=exit_kind)
    replay = summarize_events(events, exit_kind=exit_kind, adapter="model_server")
    for measurements in (live, replay):
        assert_unpriced(measurements)
    assert live["run_cost"] == replay["run_cost"]
    if events == [] and exit_kind == "completed":
        # Confirmed no requests: turns and usage are a true zero, only the cost is unknown.
        assert live["agent_turns"]["total"]["value"] == 0
        assert live["usage"]["completeness"] == "complete"


def test_a_local_run_that_asked_nothing_finalizes_and_replays_unpriced(served, tmp_path):
    run_dir = tmp_path / "run"
    plan = plan_model_server(served.spec, served.host, served.state)
    with ModelRelayCollector(run_dir, plan=plan) as collector:
        measurements = collector.finalize(exit_kind="completed")
    _, replay = replayed(run_dir, "completed")
    for summary in (measurements, replay):
        assert_unpriced(summary)


@pytest.mark.parametrize("kept", ["nothing", "starts-only"])
def test_a_recovered_local_run_without_a_response_is_unpriced(served, tmp_path, monkeypatch, kept):
    opts = model_server_run(served, tmp_path)
    run_dir = interrupted_run(opts, kept)
    events = run_dir / "observations.events.jsonl"
    # The runner died before asking anything, or before any request it started settled.
    lines = events.read_text().splitlines(keepends=True)
    starts = [line for line in lines if json.loads(line)["kind"] == "request_started"]
    assert starts
    events.write_text("".join(starts if kept == "starts-only" else []))
    measurements = recover(opts, kept, monkeypatch, tmp_path).run_metadata["measurements"]
    assert measurements["requests"] == []
    assert measurements["coverage"]["unfinished_requests"] == len(
        starts if kept == "starts-only" else []
    )
    assert_unpriced(measurements)


# The recipe owns the server's flags, files, environment and timeouts (#271).

RECIPE_Q8 = (
    '{"engine":"llama.cpp","build":"b12182","model":{"file":"Qwen3.8-27B-UD-Q8_K_XL.gguf",'
    '"sha256":"' + "a" * 64 + '"},"arguments":["-c","262144","-np","1","-ngl","999","-fa","on",'
    '"-ctk","f16","-ctv","f16","--fit","off","--jinja","--temp","1.0","--top-p","0.95",'
    '"--top-k","20","--min-p","0"]}'
)


def test_a_recipe_written_before_files_records_exactly_what_it_did():
    spec = model_server_spec(
        {
            "environment": {
                "CONSTRUCT_MODEL": "qwen3.8-27b",
                "CONSTRUCT_PI_BASE_URL": MODEL_SERVER_URL,
                MODEL_SERVER_ENV: RECIPE_Q8,
            },
            "network": {"mode": "restricted", "https_hosts": []},
        }
    )
    assert spec.to_dict() == {
        "engine": "llama.cpp",
        "build": "b12182",
        "model": {"file": "Qwen3.8-27B-UD-Q8_K_XL.gguf", "sha256": "a" * 64},
        "arguments": json.loads(RECIPE_Q8)["arguments"],
        "served_model": "qwen3.8-27b",
    }
    assert spec.ready_timeout == 900 and spec.request_timeout == 1800


def test_an_unlisted_flag_passes_and_is_kept_with_the_arguments():
    arguments = ["--spec-type", "ngram-simple", "--spec-default", "--cors-origins", "x"]
    spec = model_server_spec(runtime(spec_document(arguments=arguments)))
    assert spec.arguments == tuple(arguments)


def test_a_debug_variable_that_writes_nothing_passes():
    document = spec_document(environment={"CUBLASLT_LOG_LEVEL": "1", "GGML_SCHED_DEBUG": "1"})
    assert model_server_spec(runtime(document)) is not None


def with_files(*files, **overrides):
    document = spec_document(**overrides)
    del document["model"]
    document["files"] = list(files)
    return document


@pytest.mark.parametrize(
    ("files", "reason"),
    [
        ([{"file": "a.gguf", "sha256": "0" * 64}], "model_server_files_need_one_model"),
        (
            [
                {"file": "a.gguf", "sha256": "0" * 64, "flag": "--model"},
                {"file": "b.gguf", "sha256": "0" * 64, "flag": "--model"},
            ],
            "model_server_files_need_one_model",
        ),
        ([{"file": "../a.gguf", "sha256": "0" * 64, "flag": "--model"}], "files_invalid"),
        ([{"file": "/etc/passwd", "sha256": "0" * 64, "flag": "--model"}], "files_invalid"),
        ([{"file": "a.gguf", "sha256": "0" * 64, "flag": "-m"}], "file_flag_not_allowed:-m"),
        (
            [
                {"file": "a.gguf", "sha256": "0" * 64, "flag": "--model"},
                {"file": "k.pem", "sha256": "0" * 64, "flag": "--ssl-key-file"},
            ],
            "file_flag_not_allowed:--ssl-key-file",
        ),
        (
            [{"file": "Q-00001-of-00002.gguf", "sha256": "0" * 64, "flag": "--model"}],
            "model_server_split_model_incomplete:Q",
        ),
    ],
)
def test_declared_files_are_refused_when_they_cannot_all_be_verified(files, reason):
    with pytest.raises(KarnError, match=reason):
        model_server_spec(runtime(with_files(*files)))


def test_both_model_and_files_is_refused():
    document = with_files({"file": "a.gguf", "sha256": "0" * 64, "flag": "--model"})
    document["model"] = {"file": "a.gguf", "sha256": "0" * 64}
    with pytest.raises(KarnError, match="model_server_spec_invalid"):
        model_server_spec(runtime(document))


@pytest.fixture
def drafted(served):
    """A recipe with a split model, a draft model and a chat template, all verified."""
    models = served.host.models_dir
    contents = {
        "Q-00001-of-00002.gguf": b"part one",
        "Q-00002-of-00002.gguf": b"part two",
        "draft.gguf": b"draft weights",
        "chat.jinja": b"{{ messages }}",
    }
    for name, content in contents.items():
        (models / name).write_bytes(content)
    files = [
        {"file": "Q-00001-of-00002.gguf", "sha256": "", "flag": "--model"},
        {"file": "Q-00002-of-00002.gguf", "sha256": ""},
        {"file": "draft.gguf", "sha256": "", "flag": "-md"},
        {"file": "chat.jinja", "sha256": "", "flag": "--chat-template-file"},
    ]
    for entry in files:
        entry["sha256"] = file_sha256(models / entry["file"])
    document = with_files(
        *files,
        arguments=["--spec-type", "draft-simple", "--jinja"],
        environment={"GGML_CUDA_GRAPH_OPT": "1"},
        ready_timeout_seconds=60,
        request_timeout_seconds=7200,
    )
    return SimpleNamespace(served=served, files=files, spec=model_server_spec(runtime(document)))


def test_declared_files_are_verified_passed_and_recorded(drafted, tmp_path):
    served = drafted.served
    host = ModelServerHost(served.host.models_dir, served.host.llama_cpp, {"LD_LIBRARY_PATH": "/x"})
    plan = plan_model_server(drafted.spec, host, served.state)
    with ModelRelayCollector(tmp_path / "run", plan=plan) as collector:
        argv = json.loads(Path(str(served.binary) + ".argv").read_text())
        models = served.host.models_dir.resolve()
        assert argv[argv.index("--model") + 1] == str(models / "Q-00001-of-00002.gguf")
        assert argv[argv.index("-md") + 1] == str(models / "draft.gguf")
        assert argv[argv.index("--chat-template-file") + 1] == str(models / "chat.jinja")
        assert "Q-00002-of-00002.gguf" not in " ".join(argv)
        facts = collector.facts
        assert facts["model_sha256_verified"] is True
        assert set(facts["file_bytes"]) == {entry["file"] for entry in drafted.files}
        assert facts["files"] == drafted.files
        assert facts["environment"] == {"GGML_CUDA_GRAPH_OPT": "1"}
        assert facts["ready_timeout_seconds"] == 60 and collector.llama.ready_seconds == 60
        assert facts["ready_seconds"] < 60
        assert facts["request_timeout_seconds"] == 7200
        assert facts["host"] == {
            "environment": {"LD_LIBRARY_PATH": "/x"},
            "binary_sha256": hashlib.sha256(served.binary.read_bytes()).hexdigest(),
        }


def test_any_declared_file_that_changed_is_refused_before_the_server_starts(drafted, tmp_path):
    served = drafted.served
    plan = plan_model_server(drafted.spec, served.host, served.state)
    (served.host.models_dir / "Q-00002-of-00002.gguf").write_bytes(b"other part")
    with pytest.raises(KarnError, match="model_file_digest_mismatch:Q-00002-of-00002.gguf"):
        ModelRelayCollector(tmp_path / "run", plan=plan).__enter__()
    assert not Path(str(served.binary) + ".argv").exists()


def test_a_missing_declared_file_is_refused_before_any_evidence(drafted):
    (drafted.served.host.models_dir / "draft.gguf").unlink()
    with pytest.raises(KarnError, match="model_file_unavailable:draft.gguf"):
        plan_model_server(drafted.spec, drafted.served.host, drafted.served.state)


def test_the_server_never_inherits_the_runners_environment(served, tmp_path, monkeypatch):
    monkeypatch.setenv("LLAMA_ARG_CTX_SIZE", "4096")
    monkeypatch.setenv("LD_LIBRARY_PATH", "/opt/old-llama")
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "3")
    monkeypatch.delenv("CUDA_DEVICE_ORDER", raising=False)
    document = spec_document(
        model=served.spec.to_dict()["model"], environment={"GGML_CUDA_GRAPH_OPT": "1"}
    )
    spec = model_server_spec(runtime(document))
    host = ModelServerHost(served.host.models_dir, served.host.llama_cpp, {"HOST_ONLY": "yes"})
    with ModelRelayCollector(tmp_path / "run", plan=plan_model_server(spec, host, served.state)):
        environment = json.loads(Path(str(served.binary) + ".env").read_text())
    assert "LLAMA_ARG_CTX_SIZE" not in environment
    assert "LD_LIBRARY_PATH" not in environment
    # Without GPU Slots only the runner's own GPU selection passes, exactly as set.
    assert environment["CUDA_VISIBLE_DEVICES"] == "3"
    assert "CUDA_DEVICE_ORDER" not in environment
    assert environment["PATH"] == os.environ["PATH"]
    assert environment["HOST_ONLY"] == "yes"
    assert environment["GGML_CUDA_GRAPH_OPT"] == "1"
    # An empty bench-owned home: llama.cpp finds no user-level config.ini.
    home = tmp_path / "run" / "model-server-home"
    assert environment["HOME"] == str(home)
    assert environment["XDG_CONFIG_HOME"] == str(home / ".config")
    assert list(home.iterdir()) == []


def test_the_version_probe_runs_in_the_servers_environment(served, monkeypatch):
    monkeypatch.setenv("CUDA_DEVICE_ORDER", "FASTEST_FIRST")
    monkeypatch.setenv("LLAMA_ARG_CTX_SIZE", "4096")
    monkeypatch.setenv("LD_LIBRARY_PATH", "/opt/old-llama")
    host = ModelServerHost(
        served.host.models_dir, served.host.llama_cpp, {"LD_LIBRARY_PATH": "/opt/cuda/lib64"}
    )
    plan_model_server(served.spec, host, served.state)
    environment = json.loads(Path(str(served.binary) + ".version-env").read_text())
    assert environment["LD_LIBRARY_PATH"] == "/opt/cuda/lib64"
    assert "LLAMA_ARG_CTX_SIZE" not in environment
    assert environment["HOME"] != os.environ.get("HOME")
    assert environment["XDG_CONFIG_HOME"].startswith(environment["HOME"])
    assert environment["CUDA_DEVICE_ORDER"] == "FASTEST_FIRST"


def test_a_system_config_file_llama_cpp_would_read_refuses_the_run(served, tmp_path, monkeypatch):
    from silverquillm.karn import model_server

    config = tmp_path / "etc" / "llama.cpp" / "config.ini"
    config.parent.mkdir(parents=True)
    config.write_text("[*]\nctx-size = 4096\n")
    monkeypatch.setattr(model_server, "SYSTEM_CONFIG_FILES", (config,))
    with pytest.raises(KarnError, match="model_server_config_file_present:" + str(config)):
        plan_model_server(served.spec, served.host, served.state)


def test_setpriv_is_found_on_the_runners_path_or_the_run_is_refused(served, monkeypatch):
    from silverquillm.karn import model_server

    plan = plan_model_server(served.spec, served.host, served.state)
    command = model_server.LlamaServer(plan, Path("/unused")).command(1234)
    assert Path(command[0]).is_absolute() and Path(command[0]).name == "setpriv"
    monkeypatch.setattr(model_server.shutil, "which", lambda name: None)
    with pytest.raises(KarnError, match="model_server_setpriv_unavailable"):
        plan_model_server(served.spec, served.host, served.state)


def test_a_linked_file_is_passed_by_its_declared_name_inside_the_models_directory(served, tmp_path):
    models = served.host.models_dir
    (models / "store").mkdir()
    for number in (1, 2):
        (models / "store" / f"blob{number}").write_bytes(b"part %d" % number)
        (models / f"Q-0000{number}-of-00002.gguf").symlink_to(models / "store" / f"blob{number}")
    files = [
        {"file": "Q-00001-of-00002.gguf", "sha256": "", "flag": "--model"},
        {"file": "Q-00002-of-00002.gguf", "sha256": ""},
    ]
    for entry in files:
        entry["sha256"] = file_sha256(models / entry["file"])
    spec = model_server_spec(runtime(with_files(*files)))
    plan = plan_model_server(spec, served.host, served.state)
    with ModelRelayCollector(tmp_path / "run", plan=plan):
        argv = json.loads(Path(str(served.binary) + ".argv").read_text())
    assert argv[argv.index("--model") + 1] == str(models.resolve() / "Q-00001-of-00002.gguf")
    outside = tmp_path / "outside.gguf"
    outside.write_bytes(b"elsewhere")
    (models / "escape.gguf").symlink_to(outside)
    escape = [{"file": "escape.gguf", "sha256": file_sha256(outside), "flag": "--model"}]
    with pytest.raises(KarnError, match="model_file_unavailable:escape.gguf"):
        plan_model_server(
            model_server_spec(runtime(with_files(*escape))), served.host, served.state
        )


@pytest.mark.parametrize(
    ("token", "normalized"),
    [
        ("--hf_repo", "--hf-repo"),
        ("--model_url", "--model-url"),
        ("--api_key", "--api-key"),
        ("--log_file", "--log-file"),
        ("--slot_save_path", "--slot-save-path"),
        ("--media_path", "--media-path"),
        ("--model_draft", "--model-draft"),
        ("--chat_template_file", "--chat-template-file"),
        ("--lora_scaled", "--lora-scaled"),
        ("--mcp_servers_json", "--mcp-servers-json"),
        ("--webui_mcp_proxy", "--webui-mcp-proxy"),
        ("--connect_code", "--connect-code"),
        ("--reuse_port", "--reuse-port"),
        ("--binary_file", "--binary-file"),
        ("--gpt_oss_20b_default", "--gpt-oss-20b-default"),
        ("--host_name_is=not-a-flag", None),
    ],
)
def test_a_flag_spelled_with_underscores_is_the_flag_llama_cpp_reads(token, normalized):
    document = spec_document(arguments=[token, "value"])
    if normalized is None:
        assert model_server_spec(runtime(document)) is not None
        return
    with pytest.raises(KarnError, match="model_server_flag_not_allowed:" + normalized):
        model_server_spec(runtime(document))


def test_a_value_spelled_as_a_refused_flag_is_refused():
    with pytest.raises(KarnError, match="model_server_flag_not_allowed:--hf-repo"):
        model_server_spec(runtime(spec_document(arguments=["--temp", "--hf_repo"])))


def test_the_recipe_environment_overrides_the_hosts():
    from silverquillm.karn.model_server import server_environment

    spec = model_server_spec(runtime(spec_document(environment={"SHARED": "recipe"})))
    inherited = {"PATH": "/bin", "HOME": "/h", "OTHER": "x"}
    assert server_environment(spec, {"SHARED": "host"}, Path("/run/home"), inherited) == {
        "PATH": "/bin",
        "HOME": "/run/home",
        "XDG_CONFIG_HOME": "/run/home/.config",
        "SHARED": "recipe",
    }


@pytest.mark.parametrize(
    ("environment", "reason"),
    [
        ({"LLAMA_ARG_CTX_SIZE": "4096"}, "model_server_environment_refused:LLAMA_ARG_CTX_SIZE"),
        *(
            ({name: "x"}, "model_server_environment_refused:" + name)
            for name in (
                *("LLAMA_API_KEY", "LLAMA_CACHE", "LLAMA_SERVER_ROUTER_PORT"),
                *("LLAMACPP_TEST_MODELFILE", "AIP_HTTP_PORT", "AIP_PREDICT_ROUTE"),
                *("GGML_BACKEND_PATH", "GGML_ET_KERNELS_PATH", "GGML_OPENCL_KERNEL_CACHE_DIR"),
                *("LD_PRELOAD", "LD_LIBRARY_PATH", "PATH", "HOME", "XDG_CONFIG_HOME"),
                *("HF_TOKEN", "HF_ENDPOINT", "HUGGING_FACE_HUB_TOKEN", "MODEL_ENDPOINT"),
                *("MTMD_BACKEND_DEVICE", "http_proxy", "HTTPS_PROXY", "All_Proxy", "no_proxy"),
                "__LLAMA_X",
                *("CUDA_INJECTION64_PATH", "CUDA_AMODEL_DLL", "CUDA_FORCE_PRELOAD_LIBRARIES"),
                *("CUDA_DEVCODE_PATH", "CUDA_MPS_PIPE_DIRECTORY", "CUDA_CACHE_PATH"),
                *("CUDA_LOG_FILE", "CUDA_COREDUMP_FILE", "CUBLASLT_LOG_FILE", "CUBLAS_LOGDEST_DBG"),
                *("CUDA_ENABLE_COREDUMP_ON_EXCEPTION", "MTMD_DEBUG_EMBEDDINGS"),
                *("HUGGINGFACE_HUB_CACHE", "OPENSSL_CONF", "OPENSSL_MODULES", "SSL_CERT_FILE"),
                *("SSL_CERT_DIR", "GGML_ET_PROFILE", "ET_TOOLCHAIN", "GCONV_PATH"),
            )
        ),
        ({"CUDA_VISIBLE_DEVICES": "0"}, "model_server_environment_refused:CUDA_VISIBLE"),
        ({"CUDA_DEVICE_ORDER": "FASTEST_FIRST"}, "model_server_environment_refused:CUDA_DEVICE"),
        ({"BAD NAME": "x"}, "model_server_environment_invalid"),
        ({"X": 1}, "model_server_environment_invalid"),
        ({"X": "a\0b"}, "model_server_environment_invalid"),
        (["X=1"], "model_server_environment_invalid"),
    ],
)
def test_a_recipe_environment_that_would_change_the_record_is_refused(environment, reason):
    with pytest.raises(KarnError, match=reason):
        model_server_spec(runtime(spec_document(environment=environment)))


@pytest.mark.parametrize(
    ("key", "value"),
    [("ready_timeout_seconds", 0), ("ready_timeout_seconds", "60")]
    + [("request_timeout_seconds", True)]
    + [("request_timeout_seconds", 86401)],
)
def test_a_timeout_must_be_a_bounded_number_of_seconds(key, value):
    with pytest.raises(KarnError, match="model_server_timeout_invalid:" + key):
        model_server_spec(runtime(spec_document(**{key: value})))


def test_the_host_config_names_an_environment_only_this_host_needs(tmp_path):
    from silverquillm.host_config import HostConfigError, load_host_config

    path = tmp_path / "config.toml"
    path.write_text('[model_server.environment]\nLD_LIBRARY_PATH = "/opt/cuda/lib64"\n')
    assert load_host_config(path).model_server_environment == {"LD_LIBRARY_PATH": "/opt/cuda/lib64"}
    path.write_text('[model_server.environment]\nLLAMA_ARG_N_GPU_LAYERS = "0"\n')
    with pytest.raises(HostConfigError, match="refused:LLAMA_ARG_N_GPU_LAYERS"):
        load_host_config(path)
    for name in ("LD_PRELOAD", "PATH", "LLAMA_CACHE", "https_proxy", "CUDA_INJECTION64_PATH"):
        path.write_text(f'[model_server.environment]\n{name} = "x"\n')
        with pytest.raises(HostConfigError, match="refused:" + name):
            load_host_config(path)
    with pytest.raises(KarnError, match="model_server_host_environment_refused:CUDA"):
        plan_model_server(
            model_server_spec(runtime()),
            ModelServerHost(tmp_path, {}, {"CUDA_VISIBLE_DEVICES": "0"}),
            tmp_path,
        )


# The recipe's request timeout governs every hop of a model request (#275 review).


def test_the_recipe_request_timeout_reaches_the_sidecar_launch(served, tmp_path):
    from silverquillm.karn.execution import run_benchmark

    seen = {}

    class TimedHost(RelayHost):
        def run(self, *args, model_timeout_seconds, **kwargs):
            seen["timeout"] = model_timeout_seconds
            return super().run(*args, **kwargs)

    for document, expected in (
        (spec_document(model=served.spec.to_dict()["model"], request_timeout_seconds=7200), 7200),
        (spec_document(model=served.spec.to_dict()["model"]), 1800),
    ):
        opts = model_server_run(served, tmp_path / str(expected))
        candidate_dir = tmp_path / str(expected) / "recipe"
        definition = next(candidate_dir.rglob("definition.json"))
        data = json.loads(definition.read_text())
        data["runtime"]["environment"][MODEL_SERVER_ENV] = json.dumps(document)
        definition.write_text(json.dumps(data))
        opts["host"] = TimedHost()
        try:
            run_benchmark(**opts, run_id="timed")
        except KarnError:
            pass
        assert seen.pop("timeout", None) == expected
    docker = NetworkDocker()
    policy = {"mode": "restricted", "https_hosts": []}
    with Network(
        docker,
        "r1",
        policy,
        "sha256:" + "1" * 64,
        tmp_path,
        model_endpoint="http://h:1/model/x",
        model_timeout_seconds=7200,
    ):
        create = next(command for command in docker.commands if command[0] == "create")
        assert "SILVERQUILLM_MODEL_TIMEOUT=7200" in create


def test_the_sidecar_waits_on_the_relay_as_long_as_it_was_configured(monkeypatch):
    from silverquillm.karn import proxy

    forward = proxy.model_forward_from_environment(
        {
            "SILVERQUILLM_MODEL_ENDPOINT": "http://127.0.0.1:9/model/x",
            "SILVERQUILLM_MODEL_CLIENTS": "127.0.0.0/8",
            "SILVERQUILLM_MODEL_TIMEOUT": "7200",
        },
        ("127.0.0.1", 0),
    )
    timeouts, real_connect = [], socket.create_connection

    def connect(address, timeout):
        if address != ("127.0.0.1", 9):
            return real_connect(address, timeout=timeout)
        timeouts.append(timeout)
        raise OSError("relay unreachable in this test")

    monkeypatch.setattr(proxy.socket, "create_connection", connect)
    thread = threading.Thread(target=forward.serve_forever, daemon=True)
    thread.start()
    try:
        with real_connect(forward.server_address, timeout=5) as client:
            client.sendall(b"POST /v1/chat/completions HTTP/1.1\r\nContent-Length: 0\r\n\r\n")
            assert b"403" in client.recv(4096)
    finally:
        forward.shutdown()
        forward.server_close()
        thread.join()
    assert timeouts == [7200]
    assert proxy.model_forward_from_environment({}) is None
    default = proxy.model_forward_from_environment(
        {"SILVERQUILLM_MODEL_ENDPOINT": "http://h:1/x", "SILVERQUILLM_MODEL_CLIENTS": "10.0.0.0/8"},
        ("127.0.0.1", 0),
    )
    assert default.model_timeout == 1800
    default.server_close()


def delayed_request(served, tmp_path, *, recipe_timeout, sidecar_timeout, delay):
    """One non-streaming request that the fake server answers after *delay* seconds, sent
    through a real sidecar route and relay; returns the client's outcome and measurements."""
    document = spec_document(
        model=served.spec.to_dict()["model"], request_timeout_seconds=recipe_timeout
    )
    plan = plan_model_server(model_server_spec(runtime(document)), served.host, served.state)
    with ModelRelayCollector(tmp_path / "run", plan=plan) as collector:
        forward = ModelForwardServer(
            ("127.0.0.1", 0), collector.endpoint, model_timeout=sidecar_timeout
        )
        thread = threading.Thread(target=forward.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{forward.server_address[1]}/v1/chat/completions"
            try:
                status, body = post(
                    url, {"stream": False, "messages": [{"role": "user", "content": delay}]}
                )
                outcome = (status, json.loads(body)["choices"][0]["finish_reason"])
            except (urllib.error.HTTPError, urllib.error.URLError, ConnectionError) as error:
                outcome = (getattr(error, "code", None), type(error).__name__)
            time.sleep(0.2)
        finally:
            forward.shutdown()
            forward.server_close()
            thread.join()
        measurements = collector.finalize(exit_kind="completed")
    return outcome, measurements


def test_a_request_slower_than_the_old_limit_succeeds_within_the_recipes(
    served, tmp_path, monkeypatch
):
    from silverquillm.karn import proxy

    # The old fixed limit, scaled down to 1 s: the recipe's 15 s limit must win on every hop,
    # with a wide margin either side of the 2 s answer for a loaded machine.
    monkeypatch.setattr(proxy, "DEFAULT_MODEL_TIMEOUT_SECONDS", 1)
    outcome, measurements = delayed_request(
        served, tmp_path, recipe_timeout=15, sidecar_timeout=15, delay="delay:2"
    )
    assert outcome == (200, "stop")
    assert measurements["coverage"]["relayed_requests"] == 1
    assert measurements["coverage"]["failed_requests"] == 0
    assert measurements["requests"][0]["finish_reason"] == "stop"


# Each hop's limit is tested alone, the other's set far above the delay, so exactly one hop
# can give up and the outcome does not depend on which gives up first.


def test_a_request_past_the_relays_limit_fails_and_is_counted_failed(served, tmp_path):
    outcome, measurements = delayed_request(
        served, tmp_path, recipe_timeout=1, sidecar_timeout=60, delay="delay:6"
    )
    # The relay gave up on the server and answered; the sidecar passed the answer on.
    assert outcome == (502, "HTTPError")
    coverage = measurements["coverage"]
    assert coverage["relayed_requests"] == 1
    assert coverage["failed_requests"] == 1
    assert coverage["unfinished_requests"] == 0
    assert measurements["requests"] == []
    assert "relayed_request_incomplete" in measurements["usage"]["reasons"]


def test_a_request_past_the_sidecars_limit_fails_there(served, tmp_path):
    started = time.monotonic()
    outcome, measurements = delayed_request(
        served, tmp_path, recipe_timeout=60, sidecar_timeout=1, delay="delay:6"
    )
    # The sidecar gave up while the relay still waited; the run's end cancels the request.
    assert outcome == (403, "HTTPError")
    assert time.monotonic() - started < 6
    coverage = measurements["coverage"]
    assert coverage["relayed_requests"] == 1
    assert coverage["failed_requests"] == 1
    assert coverage["unfinished_requests"] == 0
    assert "relayed_request_incomplete" in measurements["usage"]["reasons"]


@pytest.mark.parametrize("flag", ["--lora-scaled", "--control-vector-scaled"])
@pytest.mark.parametrize("spelling", ["dash", "underscore"])
def test_scaled_adapters_are_refused_since_files_cannot_carry_a_scale(flag, spelling):
    written = flag.replace("-", "_").replace("__", "--", 1) if spelling == "underscore" else flag
    with pytest.raises(KarnError, match="model_server_flag_not_allowed:" + flag):
        model_server_spec(runtime(spec_document(arguments=[written, "a.gguf:0.5"])))
    files = [
        {"file": "m.gguf", "sha256": "0" * 64, "flag": "--model"},
        {"file": "a.gguf", "sha256": "0" * 64, "flag": written},
    ]
    with pytest.raises(KarnError, match="model_server_file_flag_not_allowed"):
        model_server_spec(runtime(with_files(*files)))


def test_unscaled_adapters_are_verified_and_passed(served, tmp_path):
    models = served.host.models_dir
    (models / "adapter.gguf").write_bytes(b"lora")
    (models / "vector.gguf").write_bytes(b"control")
    files = [
        {"file": "model.gguf", "sha256": served.spec.model_sha256, "flag": "--model"},
        {"file": "adapter.gguf", "sha256": file_sha256(models / "adapter.gguf"), "flag": "--lora"},
        {
            "file": "vector.gguf",
            "sha256": file_sha256(models / "vector.gguf"),
            "flag": "--control-vector",
        },
    ]
    plan = plan_model_server(
        model_server_spec(runtime(with_files(*files))), served.host, served.state
    )
    with ModelRelayCollector(tmp_path / "run", plan=plan):
        argv = json.loads(Path(str(served.binary) + ".argv").read_text())
    assert argv[argv.index("--lora") + 1] == str(models.resolve() / "adapter.gguf")
    assert argv[argv.index("--control-vector") + 1] == str(models.resolve() / "vector.gguf")


def anthropic_key(state_root: Path, key: str = "sk-ant-host-key-0123456789", mode=0o600) -> Path:
    path = state_root / ANTHROPIC_KEY_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(key + "\n")
    path.chmod(mode)
    return path


def anthropic_runtime(**document):
    return runtime(
        {"engine": "anthropic", **document},
        CONSTRUCT_MODEL="claude-haiku-5-5",
        CONSTRUCT_PI_BASE_URL="http://model-server:8080",
    )


def test_the_anthropic_engine_declares_no_server_and_serves_the_construct_model():
    spec = model_server_spec(anthropic_runtime(request_timeout_seconds=600))
    assert spec.relays_to_anthropic and spec.served_model == "claude-haiku-5-5"
    assert spec.request_timeout == 600
    assert spec.to_dict() == {
        "engine": "anthropic",
        "upstream": "https://api.anthropic.com",
        "served_model": "claude-haiku-5-5",
        "request_timeout_seconds": 600,
    }
    for extra in ({"build": "b12182"}, {"arguments": []}, {"model": {}}):
        with pytest.raises(KarnError, match="model_server_spec_invalid"):
            model_server_spec(anthropic_runtime(**extra))
    with pytest.raises(KarnError, match="model_server_requires_restricted_network"):
        model_server_spec(runtime({"engine": "anthropic"}, mode="open"))


def test_the_anthropic_engine_needs_a_private_key_file_of_this_users(tmp_path):
    spec = model_server_spec(anthropic_runtime())
    with pytest.raises(KarnError, match="model_relay_api_key_unavailable"):
        plan_anthropic_relay(spec, tmp_path)
    anthropic_key(tmp_path, mode=0o644)
    with pytest.raises(KarnError, match="model_relay_api_key_permissions"):
        plan_anthropic_relay(spec, tmp_path)
    anthropic_key(tmp_path, key="not a key")
    with pytest.raises(KarnError, match="model_relay_api_key_invalid"):
        plan_anthropic_relay(spec, tmp_path)
    key = anthropic_key(tmp_path)
    plan = plan_anthropic_relay(spec, tmp_path)
    assert plan.key_file == key.resolve() and plan.claim is None
    # The record says where the key came from, never what it is.
    assert plan.to_dict()["host"] == {"api_key": "host_secret", "api_key_name": "default"}
    assert "sk-ant" not in json.dumps(plan.to_dict())


@pytest.fixture
def anthropic_upstream(served, tmp_path, monkeypatch):
    """The fake server standing in for api.anthropic.com, which the collector reaches over
    plain HTTP here."""
    port = socket.socket()
    port.bind(("127.0.0.1", 0))
    number = port.getsockname()[1]
    port.close()
    process = subprocess.Popen(
        [str(served.binary), "--port", str(number), "--alias", "claude-haiku-4-5-20251001"]
    )
    deadline = time.monotonic() + 30
    while True:
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{number}/health", timeout=1).close()
            break
        except OSError:
            if time.monotonic() > deadline:
                raise
            time.sleep(0.1)
    monkeypatch.setattr(
        AnthropicRelayCollector,
        "_connection",
        lambda self: http.client.HTTPConnection("127.0.0.1", number, timeout=30),
    )
    yield served
    process.terminate()
    process.wait(timeout=10)


def test_the_anthropic_relay_adds_the_hosts_key_and_records_the_run(anthropic_upstream, tmp_path):
    served = anthropic_upstream
    anthropic_key(tmp_path / "state")
    plan = plan_anthropic_relay(model_server_spec(anthropic_runtime()), tmp_path / "state")
    run_dir = tmp_path / "run"
    with AnthropicRelayCollector(run_dir, plan=plan) as collector:
        assert collector.llama is None
        assert collector.facts["host"] == {"api_key": "host_secret", "api_key_name": "default"}
        forward = ModelForwardServer(("127.0.0.1", 0), collector.endpoint)
        thread = threading.Thread(target=forward.serve_forever, daemon=True)
        thread.start()
        try:
            address = f"http://127.0.0.1:{forward.server_address[1]}"
            request = urllib.request.Request(
                address + "/v1/messages?beta=true",
                data=json.dumps(
                    {
                        "model": "claude-haiku-5-5",
                        "stream": True,
                        "max_tokens": 128000,
                        "messages": [{"role": "user", "content": "task"}],
                    }
                ).encode(),
                headers={
                    "Content-Type": "application/json",
                    "x-api-key": "local",
                    "anthropic-version": "2023-06-01",
                    "anthropic-beta": "interleaved-thinking-2025-05-14",
                    "anthropic-dangerous-direct-browser-access": "true",
                },
            )
            with urllib.request.urlopen(request, timeout=30) as response:
                assert response.status == 200 and b"message_stop" in response.read()
            split = json.loads(request.data)
            split["messages"] = [{"role": "user", "content": "cache-split"}]
            request.data = json.dumps(split).encode()
            with urllib.request.urlopen(request, timeout=30) as response:
                assert response.status == 200 and b"message_stop" in response.read()
            # pi's own API is not Anthropic's; the relay refuses it.
            with pytest.raises(urllib.error.HTTPError) as refused:
                post(collector.endpoint + "/v1/chat/completions", {"messages": []})
            assert refused.value.code == 404
        finally:
            forward.shutdown()
            forward.server_close()
            thread.join()
        measurements = collector.finalize(exit_kind="completed")
    sent, _ = [
        json.loads(line) for line in Path(str(served.binary) + ".headers").read_text().splitlines()
    ]
    # The host's key replaces the workload's placeholder; only the API's own headers pass.
    assert sent["x-api-key"] == "sk-ant-host-key-0123456789"
    assert sent["anthropic-version"] == "2023-06-01"
    assert sent["anthropic-beta"] == "interleaved-thinking-2025-05-14"
    assert "anthropic-dangerous-direct-browser-access" not in sent
    assert Path(str(served.binary) + ".paths").read_text().split() == ["/v1/messages"] * 2
    plain, split = measurements["requests"]
    assert plain["model"] == "claude-haiku-4-5-20251001" and plain["finish_reason"] == "tool_use"
    assert plain["usage"]["input_tokens"] == 100 and plain["usage"]["cached_input_tokens"] == 60
    assert split["usage"]["cache_write_input_tokens"] == 30
    assert split["usage"]["cache_write_1h_input_tokens"] == 10
    # Anthropic's requests are priced from the standard table, writes by cache lifetime:
    # 10 uncached at $1, 200 reads at $0.10, 20 5-minute writes at $1.25, 10 1-hour writes
    # at $2 and 5 output at $5 per million tokens.
    prices = {row["response_id"]: row for row in measurements["request_prices"]}
    assert prices[split["response_id"]]["usd"] == "0.0001"
    assert prices[plain["response_id"]]["usd"] is not None
    events = [json.loads(line) for line in (run_dir / "observations.events.jsonl").open()]
    response_event, _ = [event for event in events if event["kind"] == "response"]
    assert response_event["upstream"] == "anthropic"
    assert response_event["anthropic_beta"] == ["interleaved-thinking-2025-05-14"]
    assert "sk-ant" not in (run_dir / "observations.events.jsonl").read_text()
    assert "sk-ant" not in (run_dir / "model-transcript.jsonl").read_text()
    assert summarize_events(events, exit_kind="completed", adapter="model_server") == measurements


SPLIT = {"ephemeral_5m_input_tokens": 20, "ephemeral_1h_input_tokens": 10}
ONLY_5M = {"ephemeral_5m_input_tokens": 30, "ephemeral_1h_input_tokens": 0}
DISAGREES = {"ephemeral_5m_input_tokens": 5, "ephemeral_1h_input_tokens": 10}


@pytest.mark.parametrize(
    ("usage", "written", "written_1h"),
    [
        # llama.cpp: no writes and no split, so zero of both.
        ({}, 0, 0),
        ({"cache_creation_input_tokens": 0}, 0, 0),
        ({"cache_creation_input_tokens": 30, "cache_creation": SPLIT}, 30, 10),
        ({"cache_creation_input_tokens": 30, "cache_creation": ONLY_5M}, 30, 0),
        # Writes with no split, or a split that disagrees, leave the lifetime unknown.
        ({"cache_creation_input_tokens": 30}, 30, None),
        ({"cache_creation_input_tokens": 30, "cache_creation": DISAGREES}, 30, None),
        ({"cache_creation_input_tokens": 30, "cache_creation": "x"}, 30, None),
    ],
)
def test_messages_usage_keeps_cache_writes_and_their_lifetime(usage, written, written_1h):
    from silverquillm.karn.model_server import _messages_usage

    row = _messages_usage(
        {"input_tokens": 10, "cache_read_input_tokens": 200, "output_tokens": 5, **usage}
    )
    assert row["input_tokens"] == 210 + written and row["cached_input_tokens"] == 200
    assert row["cache_write_input_tokens"] == written
    assert row["cache_write_1h_input_tokens"] == written_1h
    assert row["total_tokens"] == 215 + written


def _priced(usage):
    from silverquillm.karn.pricing import price_requests

    request = {"response_id": "r", "model": "claude-haiku-4-5", "usage": usage}
    return price_requests([request])[0]


def _whole(usage):
    from silverquillm.karn.model_server import MESSAGES, _Response

    response = _Response(MESSAGES)
    document = {"id": "m", "content": [], "stop_reason": "end_turn", "usage": usage}
    response.ingest(document, delta=False)
    return response


def test_whole_and_streamed_messages_usage_price_alike():
    from silverquillm.karn.model_server import MESSAGES, _Response

    usage = {
        "input_tokens": 10,
        "cache_read_input_tokens": 200,
        "cache_creation_input_tokens": 30,
        "cache_creation": SPLIT,
        "output_tokens": 5,
    }
    whole = _whole(usage)
    stream = _Response(MESSAGES)
    events = [
        {"type": "message_start", "message": {"id": "m", "usage": {**usage, "output_tokens": 0}}},
        {
            "type": "message_delta",
            "delta": {"stop_reason": "end_turn"},
            "usage": {"output_tokens": 5},
        },
        {"type": "message_stop"},
    ]
    for event in events:
        stream.feed_stream(b"data: " + json.dumps(event).encode() + b"\n\n")
    assert whole.usage_row() == stream.usage_row()
    assert whole.usage_reports == stream.usage_reports == 1
    priced = _priced(whole.usage_row())
    assert priced["usd"] == "0.0001" and priced["reasons"] == []
    # Without the split the writes cannot be priced, and the request says why.
    del usage["cache_creation"]
    priced = _priced(_whole(usage).usage_row())
    assert priced["usd"] is None and "cache_write_split_missing_or_invalid" in priced["reasons"]


def test_a_key_file_that_is_a_fifo_is_refused_at_once(tmp_path):
    path = tmp_path / ANTHROPIC_KEY_FILE
    path.parent.mkdir(parents=True)
    os.mkfifo(path, 0o600)
    # In a child, so a regression that blocks in open() fails the test instead of hanging it.
    script = (
        "import sys\n"
        "from pathlib import Path\n"
        "from silverquillm.karn.definition import KarnError\n"
        "from silverquillm.karn.model_server import _read_api_key\n"
        "try:\n"
        "    _read_api_key(Path(sys.argv[1]))\n"
        "except KarnError as error:\n"
        "    print(error)\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script, str(path)],
        capture_output=True,
        text=True,
        timeout=20,
        check=True,
    )
    assert result.stdout.strip() == "model_relay_api_key_permissions"


@pytest.mark.parametrize(
    "content",
    [
        "sk-ant-valid-key-0123456789" + " " * 4096 + "\nsk-ant-second-key-0123456789\n",
        "sk-ant-valid-key-0123456789\nsk-ant-second-key-0123456789\n",
        "sk-ant-valid-key-0123456789\n\n",
        " sk-ant-valid-key-0123456789\n",
        "k" * 258,
    ],
)
def test_a_key_file_holding_more_than_one_key_is_refused(tmp_path, content):
    spec = model_server_spec(anthropic_runtime())
    path = anthropic_key(tmp_path)
    path.write_text(content)
    with pytest.raises(KarnError, match="model_relay_api_key_invalid"):
        plan_anthropic_relay(spec, tmp_path)
    # Replacing it with a good key lets the next run plan again.
    anthropic_key(tmp_path, key="sk-ant-valid-key-0123456789")
    assert plan_anthropic_relay(spec, tmp_path).key_file == path.resolve()


def test_a_key_file_that_is_a_link_is_refused(tmp_path):
    target = anthropic_key(tmp_path / "elsewhere")
    path = tmp_path / ANTHROPIC_KEY_FILE
    path.parent.mkdir(parents=True)
    path.symlink_to(target)
    with pytest.raises(KarnError, match="model_relay_api_key_unavailable"):
        plan_anthropic_relay(model_server_spec(anthropic_runtime()), tmp_path)


class MessagesRelayHost(RelayHost):
    def run(self, candidate, workspace, evidence_dir, prompt, *, model_endpoint, **kwargs):
        post(
            model_endpoint + "/v1/messages",
            {"model": "claude-haiku-5-5", "messages": [{"role": "user", "content": "cache-split"}]},
        )
        return self.inner.run(candidate, workspace, evidence_dir, prompt, **kwargs)


def anthropic_run(tmp_path):
    from .test_karn_execution import options
    from .test_karn_host import make_candidate

    candidate = make_candidate(
        tmp_path / "recipe",
        network={"mode": "restricted", "https_hosts": []},
        environment={
            "CONSTRUCT_MODEL": "claude-haiku-5-5",
            "CONSTRUCT_PI_BASE_URL": "http://model-server:8080",
            MODEL_SERVER_ENV: json.dumps({"engine": "anthropic"}),
        },
    )
    return options(
        tmp_path,
        build_output=candidate.build_output,
        host=MessagesRelayHost(),
        model_server_host=ModelServerHost(),
        collector_host="127.0.0.1",
    )


def test_a_run_without_its_key_is_refused_before_any_evidence(tmp_path):
    from silverquillm.karn.execution import run_benchmark

    opts = anthropic_run(tmp_path)
    launched = []
    with pytest.raises(KarnError, match="model_relay_api_key_unavailable"):
        run_benchmark(**opts, run_id="refused", on_launch=lambda: launched.append(1))
    assert not launched and not (opts["results_dir"] / "refused").exists()


def test_an_anthropic_run_claims_no_gpu_slot_and_recovers_as_recorded(
    anthropic_upstream, tmp_path, monkeypatch
):
    from silverquillm.karn.execution import run_benchmark

    opts = anthropic_run(tmp_path)
    anthropic_key(opts["state_root"])
    selected = []
    slots = []
    # The one-argument slot hook of before the OpenAI engine still works.
    record = run_benchmark(
        **opts,
        run_id="whole",
        on_gpu_slot_selected=selected.append,
        on_relay_slot_selected=slots.append,
    )
    assert slots == [0]
    assert selected == []
    server = record.run_metadata["model_server"]
    assert server == {
        "engine": "anthropic",
        "upstream": "https://api.anthropic.com",
        "served_model": "claude-haiku-5-5",
        "host": {"api_key": "host_secret", "api_key_name": "default", "relay_slot": 0},
    }
    (row,) = record.run_metadata["measurements"]["requests"]
    assert row["usage"]["cache_write_1h_input_tokens"] == 10
    run_dir = interrupted_run(opts, "cut")
    inputs = json.loads((run_dir / "run-input.json").read_text())
    recovered = recover(opts, "cut", monkeypatch, tmp_path)
    assert recovered.run_metadata["model_server"] == inputs["model_server"] == server
    events = [json.loads(line) for line in (run_dir / "observations.events.jsonl").open()]
    summary = summarize_events(events, exit_kind="interrupted", adapter="model_server")
    assert recovered.run_metadata["measurements"]["requests"] == summary["requests"]
    for name in ("run-input.json", "observations.events.jsonl", "model-transcript.jsonl"):
        assert "sk-ant" not in (run_dir / name).read_text()


def test_the_host_config_sets_how_many_anthropic_runs_may_be_live(tmp_path):
    from silverquillm.host_config import HostConfigError, load_host_config

    path = tmp_path / "config.toml"
    assert load_host_config(path).anthropic_concurrency is None
    assert ModelServerHost().anthropic_concurrency == 5
    path.write_text("[model_server]\nanthropic_concurrency = 3\n")
    assert load_host_config(path).anthropic_concurrency == 3
    for value in ("0", "65", '"3"', "true", "2.5"):
        path.write_text(f"[model_server]\nanthropic_concurrency = {value}\n")
        with pytest.raises(HostConfigError, match="anthropic_concurrency must be an integer"):
            load_host_config(path)


def test_relay_slots_admit_as_many_runs_as_the_host_allows(tmp_path):
    from silverquillm.karn.model_server import (
        AnthropicRelayBusyError,
        claim_relay_slot,
        relay_slot_availability,
    )

    first = claim_relay_slot(tmp_path, 2)
    second = claim_relay_slot(tmp_path, 2)
    assert (first.slot.index, second.slot.index) == (0, 1)
    assert relay_slot_availability(tmp_path, 2) is False
    with pytest.raises(AnthropicRelayBusyError, match="anthropic_relay_busy"):
        claim_relay_slot(tmp_path, 2)
    # A larger limit on the same host only adds slots; the held ones stay held.
    assert relay_slot_availability(tmp_path, 3) is True
    first.release()
    first.release()
    assert relay_slot_availability(tmp_path, 2) is True
    assert claim_relay_slot(tmp_path, 2).slot.index == 0
    second.release()


def test_relay_slots_spread_runs_across_a_directory_of_keys(tmp_path):
    from silverquillm.karn.model_server import RelaySlot, RelaySlotClaim, anthropic_keys

    spec = model_server_spec(anthropic_runtime())
    keys = tmp_path / ANTHROPIC_KEY_FILE
    keys.mkdir(parents=True, mode=0o700)
    with pytest.raises(KarnError, match="model_relay_api_key_unavailable"):
        plan_anthropic_relay(spec, tmp_path)
    for name in ("org-b", "org-a"):
        (keys / name).write_text(f"sk-ant-{name}-0123456789\n")
        (keys / name).chmod(0o600)
    # Names that are not key files are left out, never read.
    (keys / ".hidden").write_text("x")
    assert [name for name, _ in anthropic_keys(tmp_path)] == ["org-a", "org-b"]

    def slot(index):
        return RelaySlotClaim(RelaySlot(index, tmp_path / f"{index}.lock"), None)

    names = [plan_anthropic_relay(spec, tmp_path, slot(i)).key_name for i in range(5)]
    assert names == ["org-a", "org-b", "org-a", "org-b", "org-a"]
    plan = plan_anthropic_relay(spec, tmp_path, slot(1))
    assert plan.to_dict()["host"] == {
        "api_key": "host_secret",
        "api_key_name": "org-b",
        "relay_slot": 1,
    }
    assert "sk-ant" not in json.dumps(plan.to_dict())
    # A bad key in the directory refuses the runs that would use it.
    (keys / "org-b").chmod(0o644)
    with pytest.raises(KarnError, match="model_relay_api_key_permissions"):
        plan_anthropic_relay(spec, tmp_path, slot(1))
    assert plan_anthropic_relay(spec, tmp_path, slot(0)).key_name == "org-a"


def test_an_anthropic_run_holds_its_relay_slot_only_until_its_relay_stops(
    anthropic_upstream, tmp_path
):
    from silverquillm.karn.model_server import claim_relay_slot, relay_slot_availability

    state = tmp_path / "state"
    anthropic_key(state)
    claim = claim_relay_slot(state, 1)
    plan = plan_anthropic_relay(model_server_spec(anthropic_runtime()), state, claim)
    with AnthropicRelayCollector(tmp_path / "run", plan=plan):
        assert relay_slot_availability(state, 1) is False
    assert relay_slot_availability(state, 1) is True


def test_key_file_names_are_one_to_sixty_four_characters(tmp_path):
    from silverquillm.karn.model_server import anthropic_keys

    keys = tmp_path / ANTHROPIC_KEY_FILE
    keys.mkdir(parents=True, mode=0o700)
    for name in ("k", "k" * 64, "k" * 65, "-leading", ".dot", "a b"):
        (keys / name).write_text("sk-ant-valid-key-0123456789\n")
        (keys / name).chmod(0o600)
    assert [name for name, _ in anthropic_keys(tmp_path)] == ["k", "k" * 64]


# The OpenAI engine (#322): a construct's Responses and Chat Completions requests relayed to
# OpenAI with a host-held key, as the Anthropic engine relays Messages requests.

OPENAI_HOST_KEY = "sk-proj-host-key-0123456789"


def openai_key(state_root: Path, key: str = OPENAI_HOST_KEY, mode=0o600) -> Path:
    path = state_root / "api-keys" / "openai"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(key + "\n")
    path.chmod(mode)
    return path


def openai_runtime(**document):
    return runtime(
        {"engine": "openai", **document},
        CONSTRUCT_MODEL="gpt-6.2-sol",
        CONSTRUCT_PI_BASE_URL="http://model-server:8080/v1",
    )


@pytest.fixture
def openai_upstream(served, monkeypatch):
    """The fake server standing in for api.openai.com, reached over plain HTTP here."""
    from silverquillm.karn.model_server import OpenAIRelayCollector

    port = socket.socket()
    port.bind(("127.0.0.1", 0))
    number = port.getsockname()[1]
    port.close()
    process = subprocess.Popen(
        [str(served.binary), "--port", str(number), "--alias", "gpt-6.2-sol"]
    )
    deadline = time.monotonic() + 30
    while True:
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{number}/health", timeout=1).close()
            break
        except OSError:
            if time.monotonic() > deadline:
                raise
            time.sleep(0.1)
    monkeypatch.setattr(
        OpenAIRelayCollector,
        "_connection",
        lambda self: http.client.HTTPConnection("127.0.0.1", number, timeout=30),
    )
    yield served
    process.terminate()
    process.wait(timeout=10)


def test_the_openai_engine_declares_no_server_and_serves_the_construct_model():
    spec = model_server_spec(openai_runtime(request_timeout_seconds=600))
    assert spec.hosted_api.engine == "openai" and not spec.relays_to_anthropic
    assert spec.served_model == "gpt-6.2-sol" and spec.request_timeout == 600
    assert spec.to_dict() == {
        "engine": "openai",
        "upstream": "openai",
        "served_model": "gpt-6.2-sol",
        "request_timeout_seconds": 600,
    }
    for extra in ({"build": "b12182"}, {"arguments": []}, {"model": {}}):
        with pytest.raises(KarnError, match="model_server_spec_invalid"):
            model_server_spec(openai_runtime(**extra))
    with pytest.raises(KarnError, match="model_server_requires_restricted_network"):
        model_server_spec(runtime({"engine": "openai"}, mode="open"))


def test_each_engine_reads_only_its_own_key(tmp_path):
    from silverquillm.karn.model_server import plan_hosted_relay

    spec = model_server_spec(openai_runtime())
    anthropic_key(tmp_path)
    # An Anthropic key never serves an OpenAI run.
    with pytest.raises(KarnError, match="model_relay_api_key_unavailable"):
        plan_hosted_relay(spec, tmp_path)
    openai_key(tmp_path, mode=0o640)
    with pytest.raises(KarnError, match="model_relay_api_key_permissions"):
        plan_hosted_relay(spec, tmp_path)
    key = openai_key(tmp_path)
    plan = plan_hosted_relay(spec, tmp_path)
    assert plan.key_file == key.resolve()
    assert plan.to_dict()["host"] == {"api_key": "host_secret", "api_key_name": "default"}
    # The provider, as #322 names it; the Anthropic engine keeps its URL.
    assert plan.to_dict()["upstream"] == "openai"
    assert "sk-" not in json.dumps(plan.to_dict())
    anthropic = plan_hosted_relay(model_server_spec(anthropic_runtime()), tmp_path)
    assert anthropic.key_file == (tmp_path / ANTHROPIC_KEY_FILE).resolve()


def relay_through(collector, requests):
    """Sends each (path, document, headers) through a sidecar to the collector's relay and
    returns each (status, body)."""
    forward = ModelForwardServer(("127.0.0.1", 0), collector.endpoint)
    thread = threading.Thread(target=forward.serve_forever, daemon=True)
    thread.start()
    outcomes = []
    try:
        address = f"http://127.0.0.1:{forward.server_address[1]}"
        for path, document, headers in requests:
            request = urllib.request.Request(
                address + path,
                data=json.dumps(document).encode(),
                headers={"Content-Type": "application/json", **headers},
            )
            try:
                with urllib.request.urlopen(request, timeout=30) as response:
                    outcomes.append((response.status, response.read()))
            except urllib.error.HTTPError as error:
                outcomes.append((error.code, error.read()))
    finally:
        forward.shutdown()
        forward.server_close()
        thread.join()
    return outcomes


def test_the_openai_relay_adds_the_hosts_key_and_records_the_run(openai_upstream, tmp_path):
    from silverquillm.karn.model_server import OpenAIRelayCollector, plan_hosted_relay

    served = openai_upstream
    openai_key(tmp_path / "state")
    plan = plan_hosted_relay(model_server_spec(openai_runtime()), tmp_path / "state")
    run_dir = tmp_path / "run"
    workload = {
        "Authorization": "Bearer sk-workload-placeholder",
        "OpenAI-Organization": "org-workload",
        "OpenAI-Beta": "responses=v1",
        "x-api-key": "sk-ant-workload",
    }
    streamed = {
        "model": "gpt-6.2-sol",
        "stream": True,
        "store": False,
        "instructions": "You are a coding agent.",
        "reasoning": {"effort": "low"},
        "include": ["reasoning.encrypted_content"],
        "tools": [{"type": "function", "name": "shell", "parameters": {}}],
        "input": [{"role": "user", "content": "task"}],
    }
    with OpenAIRelayCollector(run_dir, plan=plan) as collector:
        assert collector.llama is None
        outcomes = relay_through(
            collector,
            [
                ("/v1/responses", streamed, workload),
                (
                    "/v1/responses",
                    {
                        "model": "gpt-6.2-sol",
                        "input": [
                            {"role": "user", "content": "task"},
                            {
                                "type": "function_call",
                                "call_id": "call_1",
                                "name": "shell",
                                "arguments": "{}",
                            },
                            {"type": "function_call_output", "call_id": "call_1", "output": "ok"},
                        ],
                    },
                    workload,
                ),
                (
                    "/v1/chat/completions",
                    {
                        "model": "gpt-6.2-sol",
                        "stream": True,
                        "stream_options": {"include_usage": True},
                        "messages": [{"role": "user", "content": "go"}],
                    },
                    workload,
                ),
                # State kept at OpenAI cannot be recorded, so the relay refuses it.
                ("/v1/responses", {**streamed, "previous_response_id": "resp_0"}, workload),
                (
                    "/v1/responses",
                    {**streamed, "input": [{"type": "item_reference", "id": "msg_0"}]},
                    workload,
                ),
                # A tool OpenAI runs itself would reach the internet the run is denied.
                ("/v1/responses", {**streamed, "tools": [{"type": "web_search"}]}, workload),
                (
                    "/v1/chat/completions",
                    {
                        "model": "gpt-6.2-sol",
                        "messages": [{"role": "user", "content": "go"}],
                        "web_search_options": {},
                    },
                    workload,
                ),
                # Anthropic's API is not OpenAI's; the relay refuses it.
                ("/v1/messages", {"messages": []}, workload),
            ],
        )
        measurements = collector.finalize(exit_kind="completed")
    statuses = [status for status, _ in outcomes]
    assert statuses == [200, 200, 200, 400, 400, 400, 400, 404]
    assert b"response.completed" in outcomes[0][1]
    refusal = json.loads(outcomes[3][1])["error"]
    assert refusal["code"] == "relay_refused_server_state"
    assert refusal["param"] == "previous_response_id"
    assert json.loads(outcomes[5][1])["error"]["code"] == "relay_refused_hosted_tool"
    paths = Path(str(served.binary) + ".paths").read_text().split()
    assert paths == ["/v1/responses", "/v1/responses", "/v1/chat/completions"]
    for line in Path(str(served.binary) + ".headers").read_text().splitlines():
        sent = json.loads(line)
        # The host's key replaces the workload's; no header of the workload's passes.
        assert sent["authorization"] == "Bearer " + OPENAI_HOST_KEY
        for name in ("openai-organization", "openai-beta", "x-api-key"):
            assert name not in sent
    streamed_row, whole_row, chat_row = measurements["requests"]
    assert streamed_row["model"] == "gpt-6.2-sol"
    assert streamed_row["finish_reason"] == "completed"
    assert streamed_row["usage"] == {
        "input_tokens": 100,
        "cached_input_tokens": 60,
        "cache_write_input_tokens": 0,
        "output_tokens": 7,
        "reasoning_output_tokens": 4,
        "total_tokens": 107,
    }
    assert whole_row["usage"] == streamed_row["usage"]
    assert chat_row["finish_reason"] == "tool_calls"
    assert chat_row["usage"]["cached_input_tokens"] == 60
    # Priced from the standard table: 40 uncached at $2, 60 cached at $0.10 and 7 output at
    # $10 per million tokens.
    prices = {row["response_id"]: row for row in measurements["request_prices"]}
    assert prices[streamed_row["response_id"]]["usd"] == "0.000156"
    # Refused requests never reached OpenAI and cost nothing: they are counted apart and leave
    # the run's usage and cost complete.
    assert measurements["coverage"]["relayed_requests"] == 3
    assert measurements["coverage"]["failed_requests"] == 0
    assert measurements["coverage"]["refused_requests"] == 4
    assert "relayed_request_incomplete" not in measurements["usage"]["reasons"]
    assert measurements["run_cost"]["completeness"] == "complete"
    events = [json.loads(line) for line in (run_dir / "observations.events.jsonl").open()]
    responses = [event for event in events if event["kind"] == "response"]
    assert {event["upstream"] for event in responses} == {"openai"}
    assert all("anthropic_beta" not in event for event in responses)
    first = responses[0]
    # The effort passes as an ordinary key, and the event keeps what it asked for.
    assert first["request_parameters"] == {}
    assert first["reasoning_effort"] == "low"
    assert responses[1]["reasoning_effort"] is None
    assert first["tool_calls"] == 1 and first["request_messages"] == 1
    refused = [event for event in responses if event["status"] == 400]
    assert [event["error"] for event in refused] == [
        "request_uses_server_state:previous_response_id",
        "request_uses_server_state:item_reference",
        "request_uses_hosted_tool:web_search",
        "request_uses_hosted_tool:web_search_options",
    ]
    transcript = [json.loads(line) for line in (run_dir / "model-transcript.jsonl").open()]
    assert transcript[0]["system"] == "You are a coding agent."
    assert transcript[0]["response"]["reasoning"] == "think"
    assert transcript[0]["response"]["tool_calls"] == [
        {"id": "call_1", "name": "shell", "arguments": '{"command":"ls"}'}
    ]
    # Only what the agent added after the model's last output item.
    assert transcript[1]["new_messages"] == [
        {"type": "function_call_output", "call_id": "call_1", "output": "ok"}
    ]
    assert "system" not in transcript[1]
    for name in ("observations.events.jsonl", "model-transcript.jsonl"):
        assert OPENAI_HOST_KEY not in (run_dir / name).read_text()
    assert summarize_events(events, exit_kind="completed", adapter="model_server") == measurements


@pytest.mark.parametrize(
    ("last", "stream", "error", "finish"),
    [
        ("fail", True, "upstream_response_failed", "failed"),
        ("fail", False, "upstream_response_failed", "failed"),
        ("cut", True, None, "max_output_tokens"),
        ("eof-stream", True, "upstream_response_incomplete", None),
    ],
)
def test_a_responses_result_counts_only_when_openai_finished_it(
    openai_upstream, tmp_path, last, stream, error, finish
):
    from silverquillm.karn.model_server import OpenAIRelayCollector, plan_hosted_relay

    openai_key(tmp_path / "state")
    plan = plan_hosted_relay(model_server_spec(openai_runtime()), tmp_path / "state")
    with OpenAIRelayCollector(tmp_path / "run", plan=plan) as collector:
        relay_through(
            collector,
            [
                (
                    "/v1/responses",
                    {
                        "model": "gpt-6.2-sol",
                        "stream": stream,
                        "input": [{"role": "user", "content": last}],
                    },
                    {},
                )
            ],
        )
        measurements = collector.finalize(exit_kind="completed")
    (event,) = [
        json.loads(line)
        for line in (tmp_path / "run" / "observations.events.jsonl").open()
        if json.loads(line)["kind"] == "response"
    ]
    assert event["error"] == error and event["finish_reason"] == finish
    assert measurements["coverage"]["failed_requests"] == (error is not None)


def test_openai_and_anthropic_runs_hold_relay_slots_of_their_own(tmp_path):
    from silverquillm.karn.model_server import (
        OpenAIRelayBusyError,
        claim_relay_slot,
        relay_slot_availability,
    )

    anthropic = claim_relay_slot(tmp_path, 1)
    assert relay_slot_availability(tmp_path, 1) is False
    # Every Anthropic slot held leaves the OpenAI slots free.
    assert relay_slot_availability(tmp_path, 1, engine="openai") is True
    openai = claim_relay_slot(tmp_path, 1, "openai")
    assert openai.slot.lock_path.name == "openai-relay-0.lock"
    assert anthropic.slot.lock_path.name == "anthropic-relay-0.lock"
    with pytest.raises(OpenAIRelayBusyError, match="openai_relay_busy"):
        claim_relay_slot(tmp_path, 1, "openai")
    openai.release()
    anthropic.release()


def test_the_host_config_sets_how_many_openai_runs_may_be_live(tmp_path):
    from silverquillm.host_config import HostConfigError, load_host_config

    path = tmp_path / "config.toml"
    assert load_host_config(path).openai_concurrency is None
    assert ModelServerHost().relay_concurrency("openai") == 5
    path.write_text("[model_server]\nopenai_concurrency = 3\nanthropic_concurrency = 2\n")
    config = load_host_config(path)
    assert (config.openai_concurrency, config.anthropic_concurrency) == (3, 2)
    host = ModelServerHost(openai_concurrency=3, anthropic_concurrency=2)
    assert (host.relay_concurrency("openai"), host.relay_concurrency("anthropic")) == (3, 2)
    for value in ("0", "65", '"3"', "true", "2.5"):
        path.write_text(f"[model_server]\nopenai_concurrency = {value}\n")
        with pytest.raises(HostConfigError, match="openai_concurrency must be an integer"):
            load_host_config(path)


class ResponsesRelayHost(RelayHost):
    def run(self, candidate, workspace, evidence_dir, prompt, *, model_endpoint, **kwargs):
        post(
            model_endpoint + "/v1/responses",
            {"model": "gpt-6.2-sol", "input": [{"role": "user", "content": "task"}]},
        )
        return self.inner.run(candidate, workspace, evidence_dir, prompt, **kwargs)


def openai_run(tmp_path):
    from .test_karn_execution import options
    from .test_karn_host import make_candidate

    candidate = make_candidate(
        tmp_path / "recipe",
        network={"mode": "restricted", "https_hosts": []},
        environment={
            "CONSTRUCT_MODEL": "gpt-6.2-sol",
            "CONSTRUCT_PI_BASE_URL": "http://model-server:8080/v1",
            MODEL_SERVER_ENV: json.dumps({"engine": "openai"}),
        },
    )
    return options(
        tmp_path,
        build_output=candidate.build_output,
        host=ResponsesRelayHost(),
        model_server_host=ModelServerHost(),
        collector_host="127.0.0.1",
    )


def test_an_openai_run_claims_its_own_relay_slot_and_recovers_as_recorded(
    openai_upstream, tmp_path, monkeypatch
):
    from silverquillm.karn.execution import run_benchmark

    opts = openai_run(tmp_path)
    with pytest.raises(KarnError, match="model_relay_api_key_unavailable"):
        run_benchmark(**opts, run_id="refused")
    assert not (opts["results_dir"] / "refused").exists()
    openai_key(opts["state_root"])
    gpu, relay, pools = [], [], []
    record = run_benchmark(
        **opts,
        run_id="whole",
        on_gpu_slot_selected=gpu.append,
        # A one-argument slot hook, as before the OpenAI engine, still works.
        on_relay_slot_selected=relay.append,
        on_relay_pool_selected=pools.append,
    )
    assert gpu == [] and relay == [0] and pools == ["openai"]
    server = record.run_metadata["model_server"]
    assert server == {
        "engine": "openai",
        "upstream": "openai",
        "served_model": "gpt-6.2-sol",
        "host": {"api_key": "host_secret", "api_key_name": "default", "relay_slot": 0},
    }
    (row,) = record.run_metadata["measurements"]["requests"]
    assert row["usage"]["reasoning_output_tokens"] == 4
    assert record.run_metadata["measurements"]["run_cost"]["value"] is not None
    run_dir = interrupted_run(opts, "cut")
    inputs = json.loads((run_dir / "run-input.json").read_text())
    recovered = recover(opts, "cut", monkeypatch, tmp_path)
    assert recovered.run_metadata["model_server"] == inputs["model_server"] == server
    for name in ("run-input.json", "observations.events.jsonl", "model-transcript.jsonl"):
        assert OPENAI_HOST_KEY not in (run_dir / name).read_text()


def test_responses_input_as_text_is_one_user_turn():
    from silverquillm.karn.model_server import RESPONSES, _new_messages, _opens_conversation

    request = {"input": "task"}
    assert _new_messages(request, RESPONSES) == [{"role": "user", "content": "task"}]
    assert _opens_conversation([{"role": "user", "content": "task"}])
    assert not _opens_conversation([{"type": "reasoning", "summary": []}])


SOL = "gpt-6.2-sol"
HTTPS_IMAGE = "https://example.com/x.png"
DATA_IMAGE = "data:image/png;base64,AAAA"


def responses_with(*content):
    return {"input": [{"role": "user", "content": list(content)}]}


def chat_with(*content):
    return {"messages": [{"role": "user", "content": list(content)}]}


@pytest.mark.parametrize(
    ("request_document", "target", "refusal"),
    [
        # What passes: the construct's model, client tools, inline content, no stored state.
        ({"input": "task"}, "/v1/responses", None),
        ({"tools": [{"type": "function", "name": "shell"}]}, "/v1/responses", None),
        ({"tools": [{"type": "custom", "name": "apply_patch"}]}, "/v1/responses", None),
        ({"background": False, "previous_response_id": None}, "/v1/responses", None),
        ({"input": [{"role": "user", "content": "x"}]}, "/v1/responses", None),
        (responses_with({"type": "input_image", "image_url": DATA_IMAGE}), "/v1/responses", None),
        (
            responses_with({"type": "input_file", "filename": "a.pdf", "file_data": DATA_IMAGE}),
            "/v1/responses",
            None,
        ),
        (
            {
                "input": [
                    {"type": "reasoning", "id": "rs_1", "encrypted_content": "e", "summary": []}
                ]
            },
            "/v1/responses",
            None,
        ),
        (
            chat_with({"type": "image_url", "image_url": {"url": DATA_IMAGE}}),
            "/v1/chat/completions",
            None,
        ),
        ({"tool_choice": "auto"}, "/v1/responses", None),
        ({"tool_choice": {"type": "function", "name": "shell"}}, "/v1/responses", None),
        (
            {
                "tool_choice": {
                    "type": "allowed_tools",
                    "mode": "auto",
                    "tools": [{"type": "function"}],
                }
            },
            "/v1/responses",
            None,
        ),
        # A key the API does not have is refused, never passed on for OpenAI to read.
        ({"prompt": "x"}, "/v1/chat/completions", ("unknown_parameter", "prompt")),
        # Another model than the construct's: a search model, or any other spend.
        (
            {"model": "gpt-4o-search-preview"},
            "/v1/chat/completions",
            ("other_model", "gpt-4o-search-preview"),
        ),
        ({"model": None}, "/v1/responses", ("other_model", "NoneType")),
        # State kept at OpenAI.
        ({"conversation": "conv_1"}, "/v1/responses", ("server_state", "conversation")),
        ({"prompt": {"id": "pmpt_1"}}, "/v1/responses", ("server_state", "prompt")),
        ({"background": True}, "/v1/responses", ("server_state", "background")),
        ({"background": 0}, "/v1/responses", ("server_state", "background")),
        (
            responses_with({"type": "input_file", "file_id": "file-1"}),
            "/v1/responses",
            ("server_state", "file_id"),
        ),
        (
            responses_with({"type": "input_image", "file_id": "file-1"}),
            "/v1/responses",
            ("server_state", "file_id"),
        ),
        (
            chat_with({"type": "file", "file": {"file_id": "file-1"}}),
            "/v1/chat/completions",
            ("server_state", "file_id"),
        ),
        (
            {"input": [{"type": "reasoning", "id": "rs_other", "summary": []}]},
            "/v1/responses",
            ("server_state", "reasoning_without_encrypted_content"),
        ),
        # Nothing is stored at OpenAI: only false, or none, which the relay then sends.
        ({"store": True}, "/v1/responses", ("server_state", "store")),
        ({"store": None}, "/v1/responses", ("server_state", "store")),
        ({"store": True}, "/v1/chat/completions", ("server_state", "store")),
        ({"store": False}, "/v1/responses", None),
        (
            {"messages": [{"role": "assistant", "audio": {"id": "audio_1"}}]},
            "/v1/chat/completions",
            ("server_state", "audio"),
        ),
        ({"input": [{"id": "msg_1"}]}, "/v1/responses", ("server_state", "untyped_item")),
        (
            {"input": [{"type": None, "role": "user"}]},
            "/v1/responses",
            ("server_state", "untyped_item"),
        ),
        ({"input": [{"type": 1}]}, "/v1/responses", ("server_state", "untyped_item")),
        (
            {"input": [{"type": "item_reference", "id": "m"}]},
            "/v1/responses",
            ("server_state", "item_reference"),
        ),
        # Content OpenAI would fetch from the internet.
        (
            responses_with({"type": "input_image", "image_url": HTTPS_IMAGE}),
            "/v1/responses",
            ("remote_content", "input_image"),
        ),
        (
            responses_with({"type": "input_file", "file_url": "https://example.com/a.pdf"}),
            "/v1/responses",
            ("unknown_content", "file_url"),
        ),
        (
            {
                "input": [
                    {
                        "type": "function_call_output",
                        "call_id": "c",
                        "output": [{"type": "input_image", "image_url": HTTPS_IMAGE}],
                    }
                ]
            },
            "/v1/responses",
            ("remote_content", "input_image"),
        ),
        (
            chat_with({"type": "image_url", "image_url": {"url": HTTPS_IMAGE}}),
            "/v1/chat/completions",
            ("remote_content", "image_url"),
        ),
        # Content or items the relay does not know are refused until they are.
        (
            chat_with({"type": "input_audio", "input_audio": {"data": "AA", "format": "wav"}}),
            "/v1/chat/completions",
            ("unknown_content", "input_audio"),
        ),
        (
            {"input": [{"type": "web_search_call", "id": "ws_1"}]},
            "/v1/responses",
            ("unknown_content", "web_search_call"),
        ),
        # Tools OpenAI runs itself, offered or chosen.
        ({"tools": [{"type": "mcp"}]}, "/v1/responses", ("hosted_tool", "mcp")),
        ({"tools": [{"type": "file_search"}]}, "/v1/responses", ("hosted_tool", "file_search")),
        ({"tools": [{"type": "Function"}]}, "/v1/responses", ("hosted_tool", "Function")),
        ({"tools": ["web_search"]}, "/v1/responses", ("hosted_tool", "NoneType")),
        ({"tools": {"type": "web_search"}}, "/v1/responses", ("hosted_tool", "tools")),
        ({"web_search_options": {}}, "/v1/chat/completions", ("hosted_tool", "web_search_options")),
        (
            {"tool_choice": {"type": "web_search_preview"}},
            "/v1/responses",
            ("hosted_tool", "web_search_preview"),
        ),
        ({"tool_choice": "web_search"}, "/v1/responses", ("hosted_tool", "web_search")),
        (
            {"tool_choice": {"type": "allowed_tools", "tools": [{"type": "web_search"}]}},
            "/v1/responses",
            ("hosted_tool", "web_search"),
        ),
        (
            {
                "tool_choice": {
                    "type": "allowed_tools",
                    "allowed_tools": {"tools": [{"type": "mcp"}]},
                }
            },
            "/v1/chat/completions",
            ("hosted_tool", "mcp"),
        ),
    ],
)
def test_the_openai_engine_refuses_what_it_cannot_observe_or_would_reach_the_internet(
    request_document, target, refusal
):
    from silverquillm.karn.model_server import _openai_refusal

    # A Chat Completions request carries its messages; the cases add what they test.
    messages = {"messages": []} if target == "/v1/chat/completions" else {}
    request = {"model": SOL, **messages, **request_document}
    assert _openai_refusal(request, target, SOL) == refusal


def test_a_body_that_is_not_one_json_object_is_refused():
    from silverquillm.karn.model_server import _openai_refusal

    for body in ([{"model": SOL}], "x", 1, None):
        assert _openai_refusal(body, "/v1/responses", SOL) == ("invalid_body", "not_an_object")


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        # Python and OpenAI could read these differently, so OpenAI never sees them.
        (
            b'{"model": "gpt-6.2-sol", "input": "task", "tools": [], "tools": [{"type": "x"}]}',
            "invalid_body:duplicate_key",
        ),
        (
            b'{"model": "gpt-6.2-sol", "input": "x", "tools": [{"type": "function", "type": "x"}]}',
            "invalid_body:duplicate_key",
        ),
        (
            b'{"model": "gpt-6.2-sol", "input": "x", "temperature": NaN}',
            "invalid_body:non_standard_constant",
        ),
        (
            b"\xef\xbb\xbf" + json.dumps({"model": SOL, "input": "x"}).encode(),
            "invalid_body:not_json",
        ),
        # ASCII as UTF-16 decodes as UTF-8 with NULs, which is not JSON.
        (json.dumps({"model": SOL, "input": "x"}).encode("utf-16-le"), "invalid_body:not_json"),
        (b'{"model": "gpt-6.2-sol", "input": "\xff"}', "invalid_body:not_utf8"),
        # A lone surrogate, sent with or without store, which no UTF-8 can carry on.
        (b'{"model": "gpt-6.2-sol", "input": "\\ud800"}', "invalid_body:lone_surrogate"),
        (
            b'{"model": "gpt-6.2-sol", "input": "\\ud800", "store": false}',
            "invalid_body:lone_surrogate",
        ),
        # A number too large to be finite, which would go on as Infinity.
        (
            b'{"model": "gpt-6.2-sol", "input": "x", "temperature": 1e400}',
            "invalid_body:non_standard_constant",
        ),
        # A key in another case than the API's is no key the API has.
        (
            b'{"model": "gpt-6.2-sol", "input": "x", "store": false, "Store": true}',
            "unknown_parameter:Store",
        ),
        (
            b'{"model": "gpt-6.2-sol", "input": "x", "metadata": '
            + b'{"a": ' * 100
            + b"1"
            + b"}" * 100
            + b"}",
            "invalid_body:too_deep",
        ),
        (
            b'{"model": "gpt-6.2-sol", "input": "x", "t\\u006fols": [{"type": "web_search"}]}',
            "hosted_tool:web_search",
        ),
        (json.dumps([{"model": SOL}]).encode(), "invalid_body:not_an_object"),
        (json.dumps({"model": SOL, "messages": [], "n": True}).encode(), "unsupported_parameter:n"),
        # A discriminator that is not text is refused, never raised.
        (
            json.dumps({"model": SOL, "input": "x", "tools": [{"type": {}}]}).encode(),
            "hosted_tool:dict",
        ),
        (
            json.dumps({"model": SOL, "input": "x", "tool_choice": {"type": []}}).encode(),
            "hosted_tool:list",
        ),
        (
            json.dumps(
                {"model": SOL, "input": [{"role": "user", "content": [{"type": {}}]}]}
            ).encode(),
            "unknown_content:dict",
        ),
    ],
)
def test_every_openai_request_the_relay_will_not_forward_is_recorded(
    openai_upstream, tmp_path, monkeypatch, body, reason
):
    from silverquillm.karn.model_server import OpenAIRelayCollector, plan_hosted_relay

    openai_key(tmp_path / "state")
    plan = plan_hosted_relay(model_server_spec(openai_runtime()), tmp_path / "state")
    path = "/v1/chat/completions" if b'"messages"' in body else "/v1/responses"
    run_dir = tmp_path / "run"
    with OpenAIRelayCollector(run_dir, plan=plan) as collector:
        request = urllib.request.Request(
            collector.endpoint + path, data=body, headers={"Content-Type": "application/json"}
        )
        with pytest.raises(urllib.error.HTTPError) as refused:
            urllib.request.urlopen(request, timeout=10)
        assert refused.value.code == 400
        # A retry the relay forwards never hides the refused attempt.
        assert post(collector.endpoint + "/v1/responses", {"model": SOL, "input": "x"})[0] == 200
        measurements = collector.finalize(exit_kind="completed")
    assert Path(str(openai_upstream.binary) + ".paths").read_text().split() == ["/v1/responses"]
    events = [json.loads(line) for line in (run_dir / "observations.events.jsonl").open()]
    (refusal,) = [event for event in events if event.get("refused")]
    assert refusal["error"] == "request_uses_" + reason
    assert "reasoning_effort" in refusal
    # The record names why, never the body.
    assert b'gpt-6.2-sol", "input' not in (run_dir / "observations.events.jsonl").read_bytes()
    assert measurements["coverage"]["refused_requests"] == 1
    assert measurements["coverage"]["relayed_requests"] == 1
    assert measurements["coverage"]["failed_requests"] == 0
    # Recovery reads the same events, so it counts the same.
    assert summarize_events(events, exit_kind="completed", adapter="model_server") == measurements


@pytest.mark.parametrize("engine", [["openai"], {"openai": 1}, 7])
def test_a_malformed_engine_is_refused_not_raised(engine):
    with pytest.raises(KarnError, match="model_server_spec_invalid"):
        model_server_spec(runtime({"engine": engine}))


def chat_completion(message, *, stream):
    from silverquillm.karn.model_server import CHAT_COMPLETIONS, _Response

    response = _Response(CHAT_COMPLETIONS)
    if not stream:
        response.ingest(
            {"choices": [{"finish_reason": "tool_calls", "message": message}]}, delta=False
        )
        return response.message()
    # Each field arrives in pieces, as a stream sends it.
    for chunk in message:
        document = {"choices": [{"delta": chunk}]}
        response.feed_stream(b"data: " + json.dumps(document).encode() + b"\n\n")
    return response.message()


def test_chat_completions_keep_custom_and_legacy_tool_calls_and_refusals():
    function = {"id": "c1", "type": "function", "function": {"name": "shell", "arguments": "{}"}}
    custom = {"id": "c2", "type": "custom", "custom": {"name": "apply_patch", "input": "*** Begin"}}
    whole = chat_completion({"content": None, "tool_calls": [function, custom]}, stream=False)
    assert whole["tool_calls"] == [
        {"id": "c1", "name": "shell", "arguments": "{}"},
        {"id": "c2", "name": "apply_patch", "arguments": "*** Begin"},
    ]
    legacy = chat_completion({"function_call": {"name": "shell", "arguments": "{}"}}, stream=False)
    assert legacy["tool_calls"] == [{"id": None, "name": "shell", "arguments": "{}"}]
    assert chat_completion({"refusal": "I can't."}, stream=False)["content"] == "I can't."
    pieces = [
        {"tool_calls": [{"index": 0, "id": "c2", "type": "custom", "custom": {"name": "apply"}}]},
        {"tool_calls": [{"index": 0, "custom": {"name": "_patch", "input": "*** "}}]},
        {"tool_calls": [{"index": 0, "custom": {"input": "Begin"}}]},
        {"function_call": {"name": "she"}},
        {"function_call": {"name": "ll", "arguments": "{}"}},
    ]
    streamed = chat_completion(pieces, stream=True)
    assert streamed["tool_calls"] == [
        {"id": None, "name": "shell", "arguments": "{}"},
        {"id": "c2", "name": "apply_patch", "arguments": "*** Begin"},
    ]


def test_a_cut_responses_stream_keeps_what_it_had_sent():
    from silverquillm.karn.model_server import RESPONSES, _Response

    response = _Response(RESPONSES)
    events = [
        {"type": "response.reasoning_summary_text.delta", "delta": "think"},
        {"type": "response.output_text.delta", "delta": "partial"},
        {
            "type": "response.output_item.done",
            "item": {"type": "function_call", "call_id": "c1", "name": "shell", "arguments": "{}"},
        },
    ]
    for event in events:
        response.feed_stream(b"data: " + json.dumps(event).encode() + b"\n\n")
    assert not response.complete
    assert response.message() == {
        "content": "partial",
        "reasoning": "think",
        "tool_calls": [{"id": "c1", "name": "shell", "arguments": "{}"}],
    }
    # The final response, when it comes, is the authoritative one.
    final = {"id": "r", "status": "completed", "output": [], "usage": None}
    final["output"] = [{"type": "message", "content": [{"type": "output_text", "text": "whole"}]}]
    response.feed_stream(
        b"data: " + json.dumps({"type": "response.completed", "response": final}).encode() + b"\n\n"
    )
    assert response.complete and response.message()["content"] == "whole"
    assert response.message()["tool_calls"] == []


def test_a_directory_named_like_a_key_is_refused_not_raised(tmp_path):
    from silverquillm.karn.model_server import RelaySlot, RelaySlotClaim, plan_hosted_relay

    keys = tmp_path / "api-keys" / "openai"
    (keys / "org-a").mkdir(parents=True)
    spec = model_server_spec(openai_runtime())
    claim = RelaySlotClaim(RelaySlot(0, tmp_path / "0.lock"), None)
    with pytest.raises(KarnError, match="model_relay_api_key_permissions"):
        plan_hosted_relay(spec, tmp_path, claim)


def test_a_search_model_is_refused_even_as_the_constructs_own():
    from silverquillm.karn.model_server import _openai_refusal

    search = "gpt-4o-search-preview"
    request = {"model": search, "messages": [{"role": "user", "content": "x"}]}
    assert _openai_refusal(request, "/v1/chat/completions", search) == (
        "hosted_tool",
        "search_model",
    )
    # A name that only contains the word elsewhere is no search model.
    assert _openai_refusal({"model": "researcher-1"}, "/v1/responses", "researcher-1") is None


def test_a_responses_request_is_sent_stateless_and_a_refusal_only_run_costs_nothing(
    openai_upstream, tmp_path, monkeypatch
):
    from silverquillm.karn.model_server import OpenAIRelayCollector, plan_hosted_relay

    openai_key(tmp_path / "state")
    plan = plan_hosted_relay(model_server_spec(openai_runtime()), tmp_path / "state")
    replay = {
        "model": SOL,
        "store": False,
        "input": [
            {"type": "reasoning", "id": "rs_1", "encrypted_content": "e", "summary": []},
            {"role": "user", "content": "go on"},
        ],
    }
    with OpenAIRelayCollector(tmp_path / "run", plan=plan) as collector:
        post(collector.endpoint + "/v1/responses", {"model": SOL, "input": "task"})
        post(collector.endpoint + "/v1/responses", replay)
        collector.finalize(exit_kind="completed")
    bodies = Path(str(openai_upstream.binary) + ".bodies").read_text().splitlines()
    sent = [json.loads(line) for line in bodies]
    # An omitted store is sent as false; an explicit false and encrypted reasoning pass as is.
    assert sent == [{"model": SOL, "input": "task", "store": False}, replay]

    with OpenAIRelayCollector(tmp_path / "refused", plan=plan) as collector:
        with pytest.raises(urllib.error.HTTPError):
            post(collector.endpoint + "/v1/responses", {"model": SOL, "store": True})
        measurements = collector.finalize(exit_kind="completed")
    # Only refusals: nothing was billed, so the cost is a known zero, not a missing one.
    assert measurements["coverage"]["refused_requests"] == 1
    assert measurements["run_cost"]["completeness"] == "complete"
    assert measurements["run_cost"]["value"] is not None
    events = [json.loads(line) for line in (tmp_path / "refused/observations.events.jsonl").open()]
    assert summarize_events(events, exit_kind="completed", adapter="model_server") == measurements

    # A refusal that cannot be written still refuses, and the run says one went unrecorded.
    with OpenAIRelayCollector(tmp_path / "unwritten", plan=plan) as collector:
        monkeypatch.setattr(collector, "record", lambda *args: False)
        with pytest.raises(urllib.error.HTTPError) as refused:
            post(collector.endpoint + "/v1/responses", {"model": SOL, "store": True})
        assert refused.value.code == 400
        measurements = collector.finalize(exit_kind="completed")
    assert "relay_refusal_unrecorded" in measurements["usage"]["reasons"]


@pytest.mark.parametrize(
    ("request_document", "target", "refusal"),
    [
        # Keys the API does not have, in any case, are refused, never passed on.
        ({"Tools": [{"type": "web_search"}]}, "/v1/responses", ("unknown_parameter", "Tools")),
        (
            {"Previous_response_id": "r"},
            "/v1/responses",
            ("unknown_parameter", "Previous_response_id"),
        ),
        ({"context_management": []}, "/v1/responses", ("unknown_parameter", "context_management")),
        # The cache of the run's own prompts, kept a while, is never read by another request.
        ({"prompt_cache_retention": "24h"}, "/v1/responses", None),
        (
            {"prompt_cache_retention": "forever"},
            "/v1/responses",
            ("unknown_content", "prompt_cache_retention"),
        ),
        # A predicted output is text carried in the request.
        ({"prediction": {"type": "content", "content": "x"}}, "/v1/chat/completions", None),
        (
            {"prediction": {"type": "file"}},
            "/v1/chat/completions",
            ("unknown_content", "prediction"),
        ),
        # Within a tool, an item or a part, only the keys its type has.
        (
            {"tools": [{"type": "custom", "name": "t", "server_url": "https://x"}]},
            "/v1/responses",
            ("unknown_content", "server_url"),
        ),
        (
            {"tools": [{"type": "function", "function": {"name": "f", "server_url": "https://x"}}]},
            "/v1/chat/completions",
            ("unknown_content", "server_url"),
        ),
        (
            responses_with({"type": "input_text", "text": "x", "image_url": HTTPS_IMAGE}),
            "/v1/responses",
            ("unknown_content", "image_url"),
        ),
        (
            {"messages": [{"role": "user", "content": "x", "cache_control": {}}]},
            "/v1/chat/completions",
            ("unknown_content", "cache_control"),
        ),
        # A JSON schema that names another document.
        (
            {"text": {"format": {"type": "json_schema", "schema": {"$ref": "https://x/s.json"}}}},
            "/v1/responses",
            ("remote_content", "$ref"),
        ),
        (
            {"tools": [{"type": "function", "name": "f", "parameters": {"$ref": "#/$defs/a"}}]},
            "/v1/responses",
            None,
        ),
        # Content that is neither text nor a list of parts, wherever it is.
        (
            {"input": [{"role": "user", "content": {"type": "input_text"}}]},
            "/v1/responses",
            ("unknown_content", "content"),
        ),
        (
            {"input": [{"type": "function_call_output", "call_id": "c", "output": {"x": 1}}]},
            "/v1/responses",
            ("unknown_content", "content"),
        ),
        ({"messages": {"role": "user"}}, "/v1/chat/completions", ("unknown_content", "messages")),
        (
            {"messages": [{"role": "user", "content": 7}]},
            "/v1/chat/completions",
            ("unknown_content", "content"),
        ),
        # A reasoning item's summary holds only its own text.
        (
            {
                "input": [
                    {
                        "type": "reasoning",
                        "encrypted_content": "e",
                        "summary": [{"type": "input_image", "image_url": HTTPS_IMAGE}],
                    }
                ]
            },
            "/v1/responses",
            ("unknown_content", "summary"),
        ),
        # An item that names its id but carries no content can only name a stored one.
        (
            {"input": [{"type": "message", "id": "msg_1"}]},
            "/v1/responses",
            ("server_state", "message_without_content"),
        ),
        (
            {"input": [{"role": "user", "id": "msg_1"}]},
            "/v1/responses",
            ("server_state", "message_without_content"),
        ),
        (
            {"input": [{"type": "function_call_output", "id": "fco_1", "call_id": "c"}]},
            "/v1/responses",
            ("server_state", "function_call_output_without_content"),
        ),
        # What OpenAI would include from its own storage or fetches.
        (
            {"include": ["file_search_call.results"]},
            "/v1/responses",
            ("unknown_content", "include:file_search_call.results"),
        ),
        ({"include": ["reasoning.encrypted_content"]}, "/v1/responses", None),
        # A file whose data is a URL, not the data.
        (
            responses_with({"type": "input_file", "file_data": "https://x/a.pdf", "filename": "a"}),
            "/v1/responses",
            ("remote_content", "input_file"),
        ),
        # A faster tier would cost more than the standard rates the record prices at.
        ({"service_tier": "priority"}, "/v1/responses", ("unsupported_parameter", "service_tier")),
        # Flex costs less than the standard rates the record prices at.
        ({"service_tier": "flex"}, "/v1/chat/completions", None),
        (
            {"service_tier": ["priority"]},
            "/v1/responses",
            ("unsupported_parameter", "service_tier"),
        ),
        (
            {"service_tier": {"a": 1}},
            "/v1/chat/completions",
            ("unsupported_parameter", "service_tier"),
        ),
        ({"service_tier": "auto"}, "/v1/responses", None),
        # Audio OpenAI generates is kept at OpenAI whatever store says.
        (
            {"modalities": ["text", "audio"]},
            "/v1/chat/completions",
            ("server_state", "audio_output"),
        ),
        (
            {"audio": {"voice": "alloy", "format": "wav"}},
            "/v1/chat/completions",
            ("server_state", "audio_output"),
        ),
        (
            {"messages": [{"role": "assistant", "audio": None, "content": "x"}]},
            "/v1/chat/completions",
            None,
        ),
    ],
)
def test_the_openai_engine_passes_only_the_keys_it_knows(request_document, target, refusal):
    from silverquillm.karn.model_server import _openai_refusal

    messages = {"messages": []} if target == "/v1/chat/completions" else {}
    request = {"model": SOL, **messages, **request_document}
    assert _openai_refusal(request, target, SOL) == refusal


def test_the_service_tier_is_recorded_beside_each_request(openai_upstream, tmp_path):
    from silverquillm.karn.model_server import OpenAIRelayCollector, plan_hosted_relay

    openai_key(tmp_path / "state")
    plan = plan_hosted_relay(model_server_spec(openai_runtime()), tmp_path / "state")
    run_dir = tmp_path / "run"
    with OpenAIRelayCollector(run_dir, plan=plan) as collector:
        post(
            collector.endpoint + "/v1/responses",
            {"model": SOL, "input": "x", "service_tier": "auto"},
        )
        post(collector.endpoint + "/v1/responses", {"model": SOL, "input": "x"})
        measurements = collector.finalize(exit_kind="completed")
    events = [json.loads(line) for line in (run_dir / "observations.events.jsonl").open()]
    asked, plain = [event for event in events if event["kind"] == "response"]
    assert asked["requested_service_tier"] == "auto" and "requested_service_tier" not in plain
    # The fake upstream names no tier, so none is recorded on the requests either.
    assert asked["service_tier"] is None
    assert all("service_tier" not in row for row in measurements["requests"])
    assert summarize_events(events, exit_kind="completed", adapter="model_server") == measurements


def test_a_tier_openai_reports_reaches_the_measurement_rows():
    from silverquillm.karn.model_server import RESPONSES, _Response

    response = _Response(RESPONSES)
    response.ingest(
        {"id": "r", "status": "completed", "output": [], "service_tier": "priority"}, delta=False
    )
    assert response.service_tier == "priority"
    usage = {"input_tokens": 10, "cached_input_tokens": 0, "cache_write_input_tokens": 0}
    usage |= {"output_tokens": 1, "reasoning_output_tokens": 0, "total_tokens": 11}
    row = {"id": "a", "kind": "response", "response_id": "r", "status": 200, "error": None}
    row |= {"model": SOL, "usage": usage, "upstream": "openai", "service_tier": "priority"}
    (request,) = summarize_model_events([row], exit_kind="completed")["requests"]
    assert request["service_tier"] == "priority"


SCHEMA = {"type": "object", "properties": {"path": {"type": "string"}}}
FUNCTION = {"type": "function", "name": "read", "parameters": SCHEMA}
ENCRYPTED = {"type": "reasoning", "id": "rs_1", "encrypted_content": "e", "summary": []}


@pytest.mark.parametrize(
    ("request_document", "target"),
    [
        # Copilot CLI marks every input_text with a cache breakpoint and cannot turn it off.
        (
            responses_with(
                {"type": "input_text", "text": "x", "prompt_cache_breakpoint": {"mode": "explicit"}}
            ),
            "/v1/responses",
        ),
        (
            {"input": [{"type": "function_call_output", "call_id": "c", "output": None}]},
            "/v1/responses",
        ),
        (
            responses_with(
                {"type": "input_file", "filename": "a.pdf", "file_data": "JVBERi0xLjQK"}
            ),
            "/v1/responses",
        ),
        (
            chat_with({"type": "file", "file": {"filename": "a.pdf", "file_data": "JVBERi0xLjQK"}}),
            "/v1/chat/completions",
        ),
        ({"prompt_cache_retention": "in-memory"}, "/v1/chat/completions"),
        # A property named like a schema keyword is a name, not a reference.
        (
            {
                "tools": [
                    {
                        **FUNCTION,
                        "parameters": {
                            "type": "object",
                            "properties": {"$ref": {"type": "string"}},
                        },
                    }
                ]
            },
            "/v1/responses",
        ),
        # Names that differ only in case, in a schema or an environment, are the agent's own.
        (
            {
                "tools": [
                    {
                        **FUNCTION,
                        "parameters": {"type": "object", "properties": {"url": {}, "URL": {}}},
                    }
                ]
            },
            "/v1/responses",
        ),
        (
            {
                "input": [
                    {
                        "type": "local_shell_call",
                        "call_id": "c",
                        "action": {
                            "type": "exec",
                            "command": ["ls"],
                            "env": {"PATH": "/bin", "Path": "/x"},
                        },
                    }
                ]
            },
            "/v1/responses",
        ),
        # A meta-schema is no document a model fetches.
        (
            {
                "tools": [
                    {
                        **FUNCTION,
                        "parameters": {
                            **SCHEMA,
                            "$schema": "http://json-schema.org/draft-07/schema#",
                        },
                    }
                ]
            },
            "/v1/responses",
        ),
        (
            {
                "text": {
                    "format": {"type": "json_schema", "name": "s", "schema": SCHEMA},
                    "verbosity": "low",
                }
            },
            "/v1/responses",
        ),
        ({"reasoning": {"effort": "low", "summary": "auto"}}, "/v1/responses"),
        (
            {
                "tools": [FUNCTION],
                "tool_choice": {
                    "type": "allowed_tools",
                    "mode": "auto",
                    "tools": [{"type": "function", "name": "read"}],
                },
            },
            "/v1/responses",
        ),
        (
            {
                "messages": [
                    {
                        "role": "assistant",
                        "tool_calls": [
                            {
                                "id": "c",
                                "type": "function",
                                "function": {"name": "read", "arguments": "{}"},
                            }
                        ],
                    }
                ]
            },
            "/v1/chat/completions",
        ),
        (
            {
                "input": [
                    {
                        "role": "assistant",
                        "content": [
                            {
                                "type": "output_text",
                                "text": "a",
                                "annotations": [
                                    {
                                        "type": "url_citation",
                                        "url": "https://x",
                                        "start_index": 0,
                                        "end_index": 1,
                                        "title": "t",
                                    }
                                ],
                            }
                        ],
                    }
                ]
            },
            "/v1/responses",
        ),
    ],
)
def test_harmless_shapes_harnesses_send_pass(request_document, target):
    from silverquillm.karn.model_server import _openai_refusal

    messages = {"messages": []} if target == "/v1/chat/completions" else {}
    request = {"model": SOL, **messages, **request_document}
    assert _openai_refusal(request, target, SOL) is None


@pytest.mark.parametrize(
    ("request_document", "target", "refusal"),
    [
        (
            responses_with(
                {"type": "input_text", "text": "x", "prompt_cache_breakpoint": {"mode": "x"}}
            ),
            "/v1/responses",
            ("unknown_content", "prompt_cache_breakpoint"),
        ),
        # The Responses API's own field is checked, and Chat's shape is not taken for it.
        (
            {
                "tool_choice": {
                    "type": "allowed_tools",
                    "allowed_tools": {"tools": [{"type": "function", "name": "read"}]},
                    "tools": [{"type": "web_search"}],
                }
            },
            "/v1/responses",
            ("unknown_content", "allowed_tools"),
        ),
        (
            {
                "tool_choice": {
                    "type": "allowed_tools",
                    "mode": "auto",
                    "tools": [{"type": "web_search"}],
                }
            },
            "/v1/responses",
            ("hosted_tool", "web_search"),
        ),
        (
            {"tool_choice": {"type": "function", "name": "read", "server_url": "https://x"}},
            "/v1/responses",
            ("unknown_content", "server_url"),
        ),
        (
            {"text": {"format": {"type": "text"}, "file_search": {}}},
            "/v1/responses",
            ("unknown_content", "file_search"),
        ),
        ({"reasoning": {"effort": "high", "x": 1}}, "/v1/responses", ("unknown_content", "x")),
        (
            {
                "input": [
                    {
                        "type": "local_shell_call",
                        "call_id": "c",
                        "action": {"type": "fetch", "url": "https://x"},
                    }
                ]
            },
            "/v1/responses",
            ("unknown_content", "action"),
        ),
        (
            {
                "input": [
                    {
                        "type": "function_call",
                        "call_id": "c",
                        "name": "f",
                        "arguments": [{"type": "input_image"}],
                    }
                ]
            },
            "/v1/responses",
            ("unknown_content", "arguments"),
        ),
        (
            {
                "input": [
                    {
                        "type": "custom_tool_call",
                        "call_id": "c",
                        "name": "f",
                        "input": {"file_url": "https://x"},
                    }
                ]
            },
            "/v1/responses",
            ("unknown_content", "input"),
        ),
        (
            {
                "messages": [
                    {"role": "assistant", "tool_calls": [{"id": "x", "type": "web_search_call"}]}
                ]
            },
            "/v1/chat/completions",
            ("hosted_tool", "web_search_call"),
        ),
        ({"modalities": "audio"}, "/v1/chat/completions", ("server_state", "audio_output")),
        (
            {
                "input": [
                    {
                        "role": "assistant",
                        "content": [
                            {
                                "type": "output_text",
                                "text": "a",
                                "annotations": [
                                    {"type": "file_citation", "file_id": "f", "index": 0}
                                ],
                            }
                        ],
                    }
                ]
            },
            "/v1/responses",
            ("server_state", "annotation:file_citation"),
        ),
        (
            {"tools": [{**FUNCTION, "parameters": {**SCHEMA, "$dynamicRef": "https://x/s"}}]},
            "/v1/responses",
            ("remote_content", "$dynamicRef"),
        ),
        (
            {"tools": [{**FUNCTION, "parameters": {**SCHEMA, "$id": "https://x/s"}}]},
            "/v1/responses",
            ("remote_content", "$id"),
        ),
        (
            {"tools": [{**FUNCTION, "parameters": {**SCHEMA, "$schema": "https://x/meta"}}]},
            "/v1/responses",
            ("remote_content", "$schema"),
        ),
        (
            {"input": [{**ENCRYPTED, "encrypted_content": ""}]},
            "/v1/responses",
            ("server_state", "reasoning_without_encrypted_content"),
        ),
    ],
)
def test_the_openai_engine_checks_every_subtree(request_document, target, refusal):
    from silverquillm.karn.model_server import _openai_refusal

    messages = {"messages": []} if target == "/v1/chat/completions" else {}
    request = {"model": SOL, **messages, **request_document}
    assert _openai_refusal(request, target, SOL) == refusal


def test_a_check_that_fails_refuses_and_records_instead_of_crashing(
    openai_upstream, tmp_path, monkeypatch
):
    from silverquillm.karn import model_server
    from silverquillm.karn.model_server import OpenAIRelayCollector, plan_hosted_relay

    openai_key(tmp_path / "state")
    plan = plan_hosted_relay(model_server_spec(openai_runtime()), tmp_path / "state")

    def broken(*args):
        raise TypeError("unhashable type: 'list'")

    monkeypatch.setattr(model_server, "_openai_refusal", broken)
    with OpenAIRelayCollector(tmp_path / "run", plan=plan) as collector:
        with pytest.raises(urllib.error.HTTPError) as refused:
            post(collector.endpoint + "/v1/responses", {"model": SOL, "input": "x"})
        assert refused.value.code == 400
        measurements = collector.finalize(exit_kind="completed")
    assert not Path(str(openai_upstream.binary) + ".paths").exists()
    events = [json.loads(line) for line in (tmp_path / "run/observations.events.jsonl").open()]
    assert [event["error"] for event in events] == ["request_uses_invalid_body:check_failed"]
    assert measurements["coverage"]["refused_requests"] == 1
