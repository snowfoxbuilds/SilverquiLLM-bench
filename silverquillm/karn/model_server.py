"""A local model server for pi and Claude Code constructs (issues #262, #287).

A recipe that declares ``SILVERQUILLM_MODEL_SERVER`` in its runtime environment is served by
a llama.cpp ``llama-server`` the bench starts on the host, bound to loopback. The workload
reaches it only as ``http://model-server:8080/v1``: the per-run proxy sidecar forwards that
address to a host-side relay, and the relay forwards to the server and records every request.
The relay speaks the server's chat-completions API, which pi uses, and its Anthropic Messages
API, which Claude Code uses.
The recipe's server settings are part of its definition, so each configuration is its own
candidate; the host config only says where this host keeps the builds and the model files.

A recipe may instead declare the engine ``anthropic`` (#289): no server starts and no GPU Slot
is claimed, and the relay forwards the Messages API to Anthropic's own API, adding the host's
API key. The workload never holds the key, and the run is recorded exactly as a local one.
"""

from __future__ import annotations

import contextlib
import fcntl
import functools
import hashlib
import http.client
import json
import logging
import math
import os
import re
import secrets
import shutil
import socket
import ssl
import stat
import subprocess
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Literal

from .claude_observations import claude_usage
from .cooldowns import drop_ended, ending_cooldown, extend_ending, read_schedule
from .definition import KarnError
from .observations import TOKEN_KEYS, _measurements
from .pricing import MODEL_PRICES

MODEL_SERVER_ENV = "SILVERQUILLM_MODEL_SERVER"
MODEL_SERVER_HOST = "model-server"
MODEL_SERVER_PORT = 8080
MODEL_SERVER_URL = f"http://{MODEL_SERVER_HOST}:{MODEL_SERVER_PORT}/v1"
TELEMETRY_ADAPTER = "model_server"
THREAD_ID = "main"
EVENTS_FILE = "observations.events.jsonl"
TRANSCRIPT_FILE = "model-transcript.jsonl"
SERVER_LOG = "model-server.log"

# Flags the bench owns or that would defeat the record, refused anywhere in a recipe. A
# token is refused alone or as ``--flag=value``; every other flag passes, and is recorded
# with the rest of the recipe's arguments.
REFUSED_FLAGS = frozenset(
    {
        # The bench owns the address and the API surface the relay understands.
        *("--host", "--port", "--path", "--api-prefix", "--api-key", "--api-key-file"),
        *("--ui", "--webui", "--no-ui", "--no-webui", "--ui-config", "--webui-config"),
        *("--ui-config-file", "--webui-config-file", "--ssl-key-file", "--ssl-cert-file"),
        # The model's identity is the verified files and the bench's alias.
        *("-mu", "--model-url", "-dr", "--docker-repo", "-hf", "-hfr", "--hf-repo"),
        *("-hff", "--hf-file", "-hft", "--hf-token", "-hfd", "-hfrd", "--hf-repo-draft"),
        *("--spec-draft-hf", "-mmu", "--mmproj-url", "-a", "--alias"),
        *("--models-dir", "--models-preset"),
        # The server reaches no other host and runs nothing on this one for a request.
        *("--rpc", "--tools", "--tools-runtime", "--mcp-servers-config", "--mcp-servers-json"),
        *("--ui-mcp-proxy", "--webui-mcp-proxy", "--no-ui-mcp-proxy", "--no-webui-mcp-proxy"),
        # The server writes, and reads on a request's behalf, only where the bench puts it.
        *("--log-file", "--slot-save-path", "--log-prompts-dir", "--media-path"),
        *("--video-ffmpeg-dir", "-lcd", "--lookup-cache-dynamic"),
        # An agent mode, a tunnel, and a shared port all change who reaches the server.
        *("-ag", "--agent", "-no-ag", "--no-agent", "--connect", "--connect-code"),
        "--reuse-port",
        # b12182's presets download a model from Hugging Face and move the port.
        *("--embd-gemma-default", "--fim-qwen-1.5b-default", "--fim-qwen-3b-default"),
        *("--fim-qwen-7b-default", "--fim-qwen-7b-spec", "--fim-qwen-14b-spec"),
        *("--fim-qwen-30b-default", "--gpt-oss-20b-default", "--gpt-oss-120b-default"),
        *("--vision-gemma-4b-default", "--vision-gemma-12b-default"),
        # They take ``FNAME:SCALE``, which a ``files`` entry has no way to say.
        *("--lora-scaled", "--control-vector-scaled"),
    }
)
# llama.cpp b12182's flags naming an input file: refused among the arguments, since a file
# must be declared in ``files`` to be verified and recorded.
FILE_FLAGS = frozenset(
    {
        *("-m", "--model", "-md", "--model-draft", "--spec-draft-model", "-mm", "--mmproj"),
        *("--chat-template-file", "--grammar-file", "-jf", "--json-schema-file"),
        *("-lcs", "--lookup-cache-static", "--lora", "--control-vector"),
        *("-f", "--file", "-bf", "--binary-file"),
    }
)
MODEL_FLAG = "--model"
# Variables llama.cpp b12182 reads as options, a port, a route, a config, cache or download
# location, or a library path, and the ones the bench itself sets: the GPU Slot owns which
# GPUs the server sees, and the bench owns PATH, HOME and the XDG directories.
# libcuda, cuBLAS and the TLS library read some as code to load or a file to write.
REFUSED_ENVIRONMENT_PREFIXES = (
    *("LLAMA_", "LLAMACPP_", "AIP_", "LD_", "XDG_", "HF_", "HUGGING_FACE_", "HUGGINGFACE_"),
    *("OPENSSL_", "SSL_CERT_", "__"),
)
REFUSED_ENVIRONMENT = frozenset(
    {
        *("CUDA_VISIBLE_DEVICES", "CUDA_DEVICE_ORDER", "PATH", "HOME"),
        # Other backends' GPU selection: GPU Slots pin CUDA builds only.
        *("GGML_VK_VISIBLE_DEVICES", "HIP_VISIBLE_DEVICES", "ROCR_VISIBLE_DEVICES"),
        *("GGML_BACKEND_PATH", "GGML_ET_KERNELS_PATH", "GGML_OPENCL_KERNEL_CACHE_DIR"),
        *("GGML_ET_PROFILE", "ET_TOOLCHAIN", "TOOLCHAIN_ROOT"),
        *("MODEL_ENDPOINT", "MTMD_BACKEND_DEVICE", "MTMD_DEBUG_EMBEDDINGS"),
        *("CUDA_INJECTION64_PATH", "CUDA_INJECTION32_PATH", "CUDA_AMODEL_DLL"),
        *("CUDA_FORCE_PRELOAD_LIBRARIES", "CUDA_DEVCODE_PATH", "CUDA_CACHE_PATH"),
        *("CUDA_MPS_PIPE_DIRECTORY", "CUDA_MPS_LOG_DIRECTORY", "GCONV_PATH"),
    }
)
# Any log file, log destination or core dump is a write to a host path.
REFUSED_ENVIRONMENT_PATTERN = re.compile(r".*(_LOG_FILE|LOGDEST|COREDUMP).*")
REFUSED_ENVIRONMENT_ANY_CASE = frozenset({"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"})
# A dynamically linked build may need this one on its host; a recipe never sets it.
HOST_ONLY_ENVIRONMENT = frozenset({"LD_LIBRARY_PATH"})
# llama.cpp reads these whatever the environment says; the bench cannot point them elsewhere.
SYSTEM_CONFIG_FILES = (Path("/etc/llama.cpp/config.ini"),)
DEFAULT_READY_SECONDS = 900
DEFAULT_REQUEST_TIMEOUT_SECONDS = 1800
# The engine that relays to Anthropic's API instead of starting a server (#289).
ANTHROPIC_ENGINE = "anthropic"
ANTHROPIC_HOST = "api.anthropic.com"
# The host's Anthropic API key, under ``state_root``, which is never published or backed up.
ANTHROPIC_KEY_FILE = Path("api-keys") / "anthropic"
# One key and its newline; a larger file is refused, never read by its prefix.
MAX_KEY_FILE_BYTES = 257
# How many Anthropic-engine runs a host keeps live without ``[model_server]
# anthropic_concurrency`` (#291).
DEFAULT_ANTHROPIC_CONCURRENCY = 5
# The same for OpenAI-engine runs, which hold relay slots of their own (#322).
DEFAULT_OPENAI_CONCURRENCY = 5
# A key file's name in a directory of keys, 1 to 64 characters, since the record holds it; the
# single-file form is the key ``default``.
_KEY_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
# The engine that relays to OpenAI's API, built like the Anthropic one (#322).
OPENAI_ENGINE = "openai"
OPENAI_HOST = "api.openai.com"
# Sent when the workload names no API version; pi and Claude Code both send this one.
ANTHROPIC_VERSION = "2023-06-01"
# Request headers the relay passes on to Anthropic; every other header, the workload's key
# among them, stops at the sidecar.
ANTHROPIC_HEADERS = ("anthropic-version", "anthropic-beta")
ANTHROPIC_HEADER_VALUE = re.compile(r"[A-Za-z0-9._,-]{1,256}")
MAX_TIMEOUT_SECONDS = 86400
_BUILD = re.compile(r"b([0-9]{1,8})")
_VERSION = re.compile(r"build ([0-9]{1,8}), commit ([0-9a-f]{7,40})")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_FILE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,200}")
_SHARD = re.compile(r"(.+)-([0-9]{5})-of-([0-9]{5})\.gguf")
_ENVIRONMENT_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")
# A request at the largest context is a few MiB; the cap also bounds the parse here and the
# sidecar's copy, which runs in 128 MiB.
MAX_REQUEST_BYTES = 16 * 1024 * 1024
# What the relay keeps of workload-controlled request content, per field and per request.
MAX_KEPT_FIELD_CHARS = 4096
MAX_KEPT_MESSAGES_CHARS = 1024 * 1024
CHAT_COMPLETIONS = "/v1/chat/completions"
MESSAGES = "/v1/messages"
RESPONSES = "/v1/responses"
# Request keys that shape a request without choosing how the server samples, per API: pi's,
# the Messages API's and the Responses API's. Any other is a per-request override of the
# recipe's server settings, kept as ``request_parameters``, as Messages' ``thinking`` is.
# Responses' ``reasoning`` is how every OpenAI agent asks for its effort, so it is ordinary;
# an OpenAI-engine event records the effort it asked for as ``reasoning_effort`` (#322).
ORDINARY_REQUEST_KEYS = {
    CHAT_COMPLETIONS: frozenset(
        {"model", "messages", "tools", "stream", "stream_options", "store", "max_completion_tokens"}
    ),
    MESSAGES: frozenset(
        {"model", "messages", "system", "tools", "tool_choice", "stream", "max_tokens", "metadata"}
    ),
    RESPONSES: frozenset(
        {
            *("model", "input", "instructions", "tools", "tool_choice", "parallel_tool_calls"),
            *("stream", "stream_options", "store", "include", "prompt_cache_key", "metadata"),
            "max_output_tokens",
            "reasoning",
        }
    ),
}
# The request key that caps one response's output tokens, per API.
OUTPUT_LIMIT_KEYS = {
    CHAT_COMPLETIONS: "max_completion_tokens",
    MESSAGES: "max_tokens",
    RESPONSES: "max_output_tokens",
}
# Responses request keys that make a response depend on, or leave, state kept at OpenAI that
# the relay never sees, so neither the transcript nor the record would show what the model was
# given: a stored response or conversation to continue, a stored prompt, or a response run in
# the background and fetched later (#322). The relay refuses such a request.
SERVER_STATE_KEYS = ("previous_response_id", "conversation", "prompt", "background")
# An input item that names a stored item by id instead of carrying it.
SERVER_STATE_ITEM = "item_reference"
# Tools the agent runs itself. Any other tool type is one OpenAI runs on its own servers, as
# web search, file search, a code interpreter, image generation or a remote MCP server do,
# which would reach the internet the run's restricted network denies it (#322).
CLIENT_TOOL_TYPES = frozenset({"function", "custom", "local_shell"})
# A Chat Completions key that has OpenAI search the web for the answer.
HOSTED_SEARCH_KEY = "web_search_options"
# A model that searches the web on every request, such as ``gpt-4o-search-preview``.
SEARCH_MODEL = re.compile(r"(^|-)search(-|$)")
# A ``tool_choice`` given as text: none of these names a tool.
TOOL_CHOICE_MODES = frozenset({"auto", "none", "required"})
# What the OpenAI engine passes, as allowlists of keys (#322): anything else is refused, so a
# key, item, part or tool OpenAI adds later is refused until it is known to carry what it says.
# Top-level request keys, per API. Keys that are refused for a reason of their own
# (``SERVER_STATE_KEYS``, ``store``, ``web_search_options``, ``modalities``, ``audio``,
# ``service_tier``, ``n``) are checked before these.
REQUEST_KEYS = {
    RESPONSES: frozenset(
        {
            *("model", "input", "instructions", "tools", "tool_choice", "parallel_tool_calls"),
            *("stream", "stream_options", "store", "include", "prompt_cache_key", "metadata"),
            *("max_output_tokens", "max_tool_calls", "reasoning", "text", "temperature"),
            *("top_p", "top_logprobs", "truncation", "user", "safety_identifier"),
            *("service_tier", "background", "previous_response_id", "conversation", "prompt"),
            "prompt_cache_retention",
        }
    ),
    CHAT_COMPLETIONS: frozenset(
        {
            *("model", "messages", "tools", "tool_choice", "parallel_tool_calls", "stream"),
            *("stream_options", "store", "max_completion_tokens", "max_tokens", "metadata"),
            *("reasoning_effort", "verbosity", "response_format", "temperature", "top_p"),
            *("stop", "seed", "user", "safety_identifier", "prompt_cache_key", "logprobs"),
            *("top_logprobs", "frequency_penalty", "presence_penalty", "logit_bias", "n"),
            *("service_tier", "web_search_options", "modalities", "audio"),
            *("prompt_cache_retention", "prediction"),
        }
    ),
}
# ``include`` values that add nothing OpenAI keeps or fetches.
INCLUDE_VALUES = frozenset({"reasoning.encrypted_content", "message.output_text.logprobs"})
# Service tiers billed at most at the standard rates the record prices at; ``flex`` costs less,
# so a flex run's recorded cost is an upper bound.
SERVICE_TIERS = frozenset({"auto", "default", "flex"})
# How long OpenAI may keep a prompt's cache: a cache of this run's own prompts, never read
# back into another request than one this run sends.
PROMPT_CACHE_RETENTIONS = frozenset({"in-memory", "in_memory", "24h"})
# A content part's cache breakpoint, as Copilot CLI sends on every ``input_text``.
CACHE_BREAKPOINT_MODES = frozenset({"explicit", "implicit", "auto"})
# The ``text`` and ``reasoning`` request objects, and ``text.format``.
TEXT_KEYS = frozenset({"format", "verbosity"})
TEXT_FORMAT_KEYS = {
    "text": {"type"},
    "json_object": {"type"},
    "json_schema": {"type", "name", "schema", "strict", "description"},
}
REASONING_KEYS = frozenset({"effort", "summary", "generate_summary"})
# A Chat Completions predicted output: text the model may reuse, carried inline.
PREDICTION_KEYS = frozenset({"type", "content"})
# A local shell call's action: a command the agent ran itself.
SHELL_ACTION_KEYS = frozenset({"type", "command", "env", "timeout_ms", "user", "working_directory"})
# Annotations an assistant's replayed text may carry: a citation of a web page it quoted,
# which OpenAI only reads back as text. Citations of OpenAI's files name stored state.
ANNOTATION_KEYS = {"url_citation": {"type", "url", "start_index", "end_index", "title"}}
# JSON schema keywords that name another document unless their value is a local reference,
# and the meta-schemas ``$schema`` may name, which no model fetches.
SCHEMA_REFERENCE_KEYWORDS = frozenset({"$ref", "$dynamicRef", "$id", "$schema"})
META_SCHEMA = re.compile(r"https?://json-schema\.org/[A-Za-z0-9/_.-]*#?")
# Schema keywords whose value maps names to schemas, so its keys are names, not keywords.
SCHEMA_NAME_MAPS = frozenset(
    {"properties", "patternProperties", "$defs", "definitions", "dependentSchemas"}
)
# Raw base64, as a file's ``file_data`` may carry it without a ``data:`` prefix.
BASE64 = re.compile(r"[A-Za-z0-9+/=\s]+")
# How deep a request may nest; JSON schemas nest a few levels, nothing an agent sends nests 64.
MAX_REQUEST_DEPTH = 64
# Responses input items, by type: the keys each may carry and the key that holds its
# content, without which an item could only name a stored one by its id. A message may leave
# its type out; an item with neither a type nor a role could be read as a reference.
INPUT_ITEMS = {
    "message": ({"type", "id", "role", "content", "status", "phase"}, "content"),
    "reasoning": ({"type", "id", "summary", "encrypted_content", "content", "status"}, None),
    "function_call": ({"type", "id", "call_id", "name", "arguments", "status"}, "arguments"),
    "function_call_output": ({"type", "id", "call_id", "output", "status"}, "output"),
    "custom_tool_call": ({"type", "id", "call_id", "name", "input", "status"}, "input"),
    "custom_tool_call_output": ({"type", "id", "call_id", "output", "status"}, "output"),
    "local_shell_call": ({"type", "id", "call_id", "action", "status"}, "action"),
    "local_shell_call_output": ({"type", "id", "output", "status"}, "output"),
}
# Content parts, per API, by type, with the keys each may carry: text, or an image or file
# carried inline, never one OpenAI would fetch from a URL or read from its storage. A
# Responses part may also carry a cache breakpoint.
CONTENT_PARTS = {
    RESPONSES: {
        "input_text": {"type", "text", "prompt_cache_breakpoint"},
        "output_text": {"type", "text", "annotations", "logprobs", "prompt_cache_breakpoint"},
        "refusal": {"type", "refusal"},
        "input_image": {"type", "image_url", "detail", "prompt_cache_breakpoint"},
        "input_file": {"type", "file_data", "filename", "prompt_cache_breakpoint"},
    },
    CHAT_COMPLETIONS: {
        "text": {"type", "text"},
        "refusal": {"type", "refusal"},
        "image_url": {"type", "image_url"},
        "file": {"type", "file"},
    },
}
# A reasoning item's own parts: its summary, and its reasoning text.
REASONING_PARTS = {"summary": "summary_text", "content": "reasoning_text"}
# Chat Completions message keys.
CHAT_MESSAGE_KEYS = frozenset(
    {"role", "content", "name", "tool_calls", "tool_call_id", "refusal", "function_call", "audio"}
)
# Tools the agent runs itself, per API, by type, with the keys each may carry; Chat
# Completions nest the definition under the type's own key.
TOOL_KEYS = {
    RESPONSES: {
        "function": {"type", "name", "description", "parameters", "strict"},
        "custom": {"type", "name", "description", "format"},
        "local_shell": {"type"},
    },
    CHAT_COMPLETIONS: {"function": {"type", "function"}, "custom": {"type", "custom"}},
}
CHAT_TOOL_DEFINITION_KEYS = {
    "function": {"name", "description", "parameters", "strict"},
    "custom": {"name", "description", "format"},
}
# Responses stream events that carry a piece of the model's text or reasoning.
RESPONSE_TEXT_DELTAS = frozenset(
    {
        *("response.output_text.delta", "response.refusal.delta"),
        *("response.reasoning_summary_text.delta", "response.reasoning_text.delta"),
    }
)
# Responses output items the model wrote, as opposed to input the agent added.
RESPONSE_OUTPUT_ITEMS = frozenset(
    {"reasoning", "function_call", "custom_tool_call", "local_shell_call", "web_search_call"}
)
# How long finalizing waits for cancelled requests to write their terminal records. A request
# still unsettled after it is counted from its start record as unfinished.
SETTLE_SECONDS = 10
REQUEST_STARTED = "request_started"
TRANSCRIPT_LOST = "transcript_lost"
# Completions the relay records, and requests it passes on without recording: the model list,
# and the Messages API's token count, which generates nothing.
COMPLETION_PATHS = frozenset({CHAT_COMPLETIONS, MESSAGES, RESPONSES})
RELAYED_PATHS = frozenset(
    {
        ("POST", CHAT_COMPLETIONS),
        ("POST", MESSAGES),
        ("POST", MESSAGES + "/count_tokens"),
        ("GET", "/v1/models"),
    }
)


@dataclass(frozen=True)
class HostedApi:
    """A provider's API the relay forwards to with a host-held key instead of starting a
    server: where it is, what it passes on, and the host's key file and relay slots for it."""

    engine: str
    host: str
    relayed_paths: frozenset[tuple[str, str]]

    @property
    def key_file(self) -> Path:
        """Under ``state_root``, which is never published or backed up."""
        return Path("api-keys") / self.engine

    @property
    def busy_reason(self) -> str:
        return self.engine + "_relay_busy"

    @property
    def recorded_upstream(self) -> str:
        """``run_metadata.model_server.upstream``: the provider, as the response events name
        it (#322); the Anthropic engine keeps the URL its records have always held."""
        return "https://" + self.host if self.engine == ANTHROPIC_ENGINE else self.engine


HOSTED_APIS = {
    ANTHROPIC_ENGINE: HostedApi(
        ANTHROPIC_ENGINE,
        ANTHROPIC_HOST,
        frozenset({("POST", MESSAGES), ("POST", MESSAGES + "/count_tokens")}),
    ),
    OPENAI_ENGINE: HostedApi(
        OPENAI_ENGINE,
        OPENAI_HOST,
        frozenset({("POST", RESPONSES), ("POST", CHAT_COMPLETIONS)}),
    ),
}
# A GPU with more memory in use than this runs someone's job, even when ``nvidia-smi`` lists
# no process to this user; an idle card uses tens of MiB.
BUSY_MEMORY_MIB = 1024
GPU_SLOTS_DIR = "gpu-slots"
GPU_SLOT_VALUE = re.compile(r"(?:0|[1-9][0-9]*)(?:,(?:0|[1-9][0-9]*))*")
"""A ``CUDA_VISIBLE_DEVICES`` value of GPU indices, as ``[model_server] gpu_slots`` takes."""
"""Under the state root, one directory per GPU Slot value holding its Cooldown Schedule."""
NVIDIA_SMI_SECONDS = 10
GPU_QUERY = "index,uuid,name,memory.used,memory.total,power.limit,driver_version"
# The runner's GPU selection, which a host without GPU Slots passes on to its server.
GPU_SELECTION = ("CUDA_VISIBLE_DEVICES", "CUDA_DEVICE_ORDER")


@dataclass(frozen=True)
class ServerFile:
    """One input file the server reads, verified by its digest; passed after ``flag``, if any."""

    file: str
    sha256: str
    flag: str | None = None

    def to_dict(self) -> dict[str, Any]:
        entry = {"file": self.file, "sha256": self.sha256}
        return entry if self.flag is None else {**entry, "flag": self.flag}


@dataclass(frozen=True)
class ModelServerSpec:
    """The recipe's server: an engine build, its files, the server flags and settings.

    A setting the recipe leaves out is absent from :meth:`to_dict`, so a recipe written before
    it existed records exactly what it always did.
    """

    engine: str
    build: str
    model_file: str
    model_sha256: str
    arguments: tuple[str, ...]
    served_model: str
    files: tuple[ServerFile, ...] = ()
    """The declared ``files``, the model among them; empty for a recipe naming one ``model``."""
    environment: tuple[tuple[str, str], ...] | None = None
    ready_timeout_seconds: int | None = None
    request_timeout_seconds: int | None = None

    @property
    def server_files(self) -> tuple[ServerFile, ...]:
        """Every file the server reads, the model first."""
        if not self.files:
            return (ServerFile(self.model_file, self.model_sha256, MODEL_FLAG),)
        model = next(entry for entry in self.files if entry.flag == MODEL_FLAG)
        return (model, *(entry for entry in self.files if entry is not model))

    @property
    def relays_to_anthropic(self) -> bool:
        """No server starts: the relay forwards to Anthropic's API (#289)."""
        return self.engine == ANTHROPIC_ENGINE

    @property
    def hosted_api(self) -> HostedApi | None:
        """The provider's API the relay forwards to, starting no server (#289, #322); None for
        a local server."""
        return HOSTED_APIS.get(self.engine)

    @property
    def ready_timeout(self) -> int:
        if self.ready_timeout_seconds is None:
            return DEFAULT_READY_SECONDS
        return self.ready_timeout_seconds

    @property
    def request_timeout(self) -> int:
        if self.request_timeout_seconds is None:
            return DEFAULT_REQUEST_TIMEOUT_SECONDS
        return self.request_timeout_seconds

    def to_dict(self) -> dict[str, Any]:
        if self.hosted_api is not None:
            document = {
                "engine": self.engine,
                "upstream": self.hosted_api.recorded_upstream,
                "served_model": self.served_model,
            }
            if self.request_timeout_seconds is not None:
                document["request_timeout_seconds"] = self.request_timeout_seconds
            return document
        document = {
            "engine": self.engine,
            "build": self.build,
            "model": {"file": self.model_file, "sha256": self.model_sha256},
            "arguments": list(self.arguments),
            "served_model": self.served_model,
        }
        if self.files:
            document["files"] = [entry.to_dict() for entry in self.files]
        if self.environment is not None:
            document["environment"] = dict(self.environment)
        if self.ready_timeout_seconds is not None:
            document["ready_timeout_seconds"] = self.ready_timeout_seconds
        if self.request_timeout_seconds is not None:
            document["request_timeout_seconds"] = self.request_timeout_seconds
        return document


def _flag_name(token: str) -> str:
    """The flag llama.cpp looks *token* up as: it rewrites ``_`` to ``-`` in every ``--``
    token (b12182 ``common/arg.cpp``), so ``--hf_repo`` is ``--hf-repo``."""
    name = token.split("=", 1)[0]
    return name.replace("_", "-") if name.startswith("--") else name


def _refused_flag(token: str) -> bool:
    return _flag_name(token) in REFUSED_FLAGS


def environment_refusal(environment, *, host: bool = False) -> str | None:
    """Why *environment* cannot be given to the server, or None when it can; the host config
    may also set :data:`HOST_ONLY_ENVIRONMENT`."""
    if not isinstance(environment, dict):
        return "invalid"
    for name, value in environment.items():
        if (
            not isinstance(name, str)
            or not _ENVIRONMENT_NAME.fullmatch(name)
            or not isinstance(value, str)
            or "\0" in value
        ):
            return "invalid"
        if host and name in HOST_ONLY_ENVIRONMENT:
            continue
        if (
            name in REFUSED_ENVIRONMENT
            or name.startswith(REFUSED_ENVIRONMENT_PREFIXES)
            or name.upper() in REFUSED_ENVIRONMENT_ANY_CASE
            or REFUSED_ENVIRONMENT_PATTERN.fullmatch(name)
        ):
            return "refused:" + name
    return None


def _setpriv() -> str:
    """``setpriv`` from the runner's PATH, before the server's own environment exists."""
    found = shutil.which("setpriv")
    if found is None:
        raise KarnError("model_server_setpriv_unavailable")
    return found


def _timeout(document: dict, key: str) -> int | None:
    if key not in document:
        return None
    value = document[key]
    if type(value) is not int or not 0 < value <= MAX_TIMEOUT_SECONDS:
        raise KarnError("model_server_timeout_invalid:" + key)
    return value


def _legacy_model(model) -> ServerFile:
    if (
        not isinstance(model, dict)
        or set(model) != {"file", "sha256"}
        or not isinstance(model["file"], str)
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,200}\.gguf", model["file"])
        # Only the named file is verified, so a split model's other parts would load unchecked.
        or re.search(r"-[0-9]{5}-of-[0-9]{5}\.gguf$", model["file"])
        or not isinstance(model["sha256"], str)
        or not _SHA256.fullmatch(model["sha256"])
    ):
        raise KarnError("model_server_model_invalid")
    return ServerFile(model["file"], model["sha256"], MODEL_FLAG)


def _declared_files(files) -> tuple[ServerFile, ...]:
    if not isinstance(files, list) or not files:
        raise KarnError("model_server_files_invalid")
    entries = []
    for entry in files:
        if (
            not isinstance(entry, dict)
            or not {"file", "sha256"} <= set(entry) <= {"file", "sha256", "flag"}
            or not isinstance(entry["file"], str)
            or not _FILE_NAME.fullmatch(entry["file"])
            or not isinstance(entry["sha256"], str)
            or not _SHA256.fullmatch(entry["sha256"])
        ):
            raise KarnError("model_server_files_invalid")
        flag = entry.get("flag")
        if flag is not None and (
            not isinstance(flag, str)
            or not re.fullmatch(r"--?[A-Za-z0-9][A-Za-z0-9-]{0,63}", flag)
            or flag == "-m"
            or _refused_flag(flag)
        ):
            raise KarnError("model_server_file_flag_not_allowed:" + str(flag)[:64])
        entries.append(ServerFile(entry["file"], entry["sha256"], flag))
    names = [entry.file for entry in entries]
    if len(set(names)) != len(names):
        raise KarnError("model_server_files_invalid")
    if sum(entry.flag == MODEL_FLAG for entry in entries) != 1:
        raise KarnError("model_server_files_need_one_model")
    # llama.cpp loads a split model's other parts by name, so every part must be declared.
    for name in names:
        shard = _SHARD.fullmatch(name)
        if shard:
            stem, total = shard.group(1), int(shard.group(3))
            parts = {f"{stem}-{n:05d}-of-{total:05d}.gguf" for n in range(1, total + 1)}
            if not parts <= set(names):
                raise KarnError("model_server_split_model_incomplete:" + stem[:64])
    return tuple(entries)


def model_server_spec(runtime: dict) -> ModelServerSpec | None:
    """The definition's model server, or None; a malformed one refuses the candidate."""
    environment = runtime["environment"]
    if MODEL_SERVER_ENV not in environment:
        return None
    try:
        document = json.loads(environment[MODEL_SERVER_ENV])
    except ValueError:
        raise KarnError("model_server_spec_invalid") from None
    engine = document.get("engine") if isinstance(document, dict) else None
    if isinstance(engine, str) and engine in HOSTED_APIS:
        return _hosted_spec(document, runtime)
    optional = {"environment", "ready_timeout_seconds", "request_timeout_seconds"}
    if (
        not isinstance(document, dict)
        or not {"engine", "build", "arguments"} <= set(document)
        or set(document) - {"engine", "build", "arguments", "model", "files", *optional}
        or ("model" in document) == ("files" in document)
    ):
        raise KarnError("model_server_spec_invalid")
    arguments = document["arguments"]
    if document["engine"] != "llama.cpp":
        raise KarnError("model_server_engine_unsupported")
    if not isinstance(document["build"], str) or not _BUILD.fullmatch(document["build"]):
        raise KarnError("model_server_build_invalid")
    if "files" in document:
        files = _declared_files(document["files"])
        model = next(entry for entry in files if entry.flag == MODEL_FLAG)
    else:
        files, model = (), _legacy_model(document["model"])
    if not isinstance(arguments, list) or not all(isinstance(a, str) for a in arguments):
        raise KarnError("model_server_arguments_invalid")
    if any("\0" in argument for argument in arguments):
        raise KarnError("model_server_arguments_invalid")
    for token in arguments:
        if _refused_flag(token) or _flag_name(token) in FILE_FLAGS:
            raise KarnError("model_server_flag_not_allowed:" + _flag_name(token)[:64])
    server_environment = None
    if "environment" in document:
        refusal = environment_refusal(document["environment"])
        if refusal is not None:
            raise KarnError("model_server_environment_" + refusal[:96])
        server_environment = tuple(sorted(document["environment"].items()))
    ready = _timeout(document, "ready_timeout_seconds")
    request = _timeout(document, "request_timeout_seconds")
    served = _served_model(runtime)
    return ModelServerSpec(
        "llama.cpp",
        document["build"],
        model.file,
        model.sha256,
        tuple(arguments),
        served,
        files,
        server_environment,
        ready,
        request,
    )


def _served_model(runtime: dict) -> str:
    served = runtime["environment"].get("CONSTRUCT_MODEL", "")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}", served):
        raise KarnError("model_server_requires_construct_model")
    if runtime["network"]["mode"] != "restricted":
        raise KarnError("model_server_requires_restricted_network")
    return served


def _hosted_spec(document: dict, runtime: dict) -> ModelServerSpec:
    """A provider's API engine, Anthropic's or OpenAI's: the recipe names only the engine and,
    optionally, how long one request may stay silent; the model is the construct's own."""
    if set(document) - {"engine", "request_timeout_seconds"}:
        raise KarnError("model_server_spec_invalid")
    request = _timeout(document, "request_timeout_seconds")
    return ModelServerSpec(
        document["engine"], "", "", "", (), _served_model(runtime), request_timeout_seconds=request
    )


@dataclass(frozen=True)
class ModelServerHost:
    """Where this host keeps llama.cpp builds and model files (host config ``[model_server]``)."""

    models_dir: Path | None = None
    llama_cpp: dict[str, Path] = field(default_factory=dict)
    environment: dict[str, str] = field(default_factory=dict)
    """``[model_server] environment``: variables only this host's builds need."""
    gpu_slots: tuple[str, ...] | None = None
    """``[model_server] gpu_slots``; None for the host's one unpinned GPU Slot."""
    anthropic_concurrency: int = DEFAULT_ANTHROPIC_CONCURRENCY
    """``[model_server] anthropic_concurrency``: how many Anthropic-engine runs may be live."""
    openai_concurrency: int = DEFAULT_OPENAI_CONCURRENCY
    """``[model_server] openai_concurrency``: how many OpenAI-engine runs may be live."""

    def relay_concurrency(self, engine: str) -> int:
        """How many runs of a hosted API's engine may be live; each engine has its own."""
        return self.openai_concurrency if engine == OPENAI_ENGINE else self.anthropic_concurrency


class RelayBusyError(KarnError):
    """Every relay slot of the host for one engine is held by a live run of it (#291)."""

    engine = ANTHROPIC_ENGINE

    def __init__(self):
        super().__init__(HOSTED_APIS[self.engine].busy_reason)


class AnthropicRelayBusyError(RelayBusyError):
    engine = ANTHROPIC_ENGINE


class OpenAIRelayBusyError(RelayBusyError):
    engine = OPENAI_ENGINE


RELAY_BUSY_ERRORS = {ANTHROPIC_ENGINE: AnthropicRelayBusyError, OPENAI_ENGINE: OpenAIRelayBusyError}


class ModelServerBusyError(KarnError):
    """Every GPU Slot of the host is locked, unusable, or has another job on its GPUs.

    ``unusable`` names the slots whose lock file could not be opened, and why."""

    def __init__(self, unusable: tuple[str, ...] = (), reason: str | None = None):
        super().__init__(reason or "model_server_busy")
        self.unusable = unusable

    def explained(self) -> str:
        """The refusal and every unusable slot behind it, for an operator to read."""
        return "; ".join((str(self), *self.unusable))


@dataclass(frozen=True)
class GpuReading:
    """What ``nvidia-smi`` reports of this host's GPUs, or why it reported nothing."""

    gpus: tuple[dict[str, Any], ...] | None
    compute_uuids: frozenset[str] = frozenset()
    reason: str | None = None
    compute_pids: tuple[tuple[str, int | None], ...] = ()
    """Each compute process as ``(gpu_uuid, pid)``; a PID ``nvidia-smi`` does not give is None."""


_GPU_INDEX = re.compile(r"0|[1-9][0-9]*")


_GPU_NUMBER = re.compile(r"[0-9]+(?:\.[0-9]+)?")


def _gpu_number(text: str):
    """A reported number in plain ASCII digits, None for a bracketed ``[N/A]``; anything else
    makes the reading unreadable."""
    if text.startswith("[") and text.endswith("]"):
        return None
    if not _GPU_NUMBER.fullmatch(text):
        raise ValueError("nvidia_smi_unreadable")
    number = float(text)
    return int(number) if number.is_integer() else number


# One nvidia-smi in flight per process: one the kernel will not let die (D state) is kept here
# and no other starts until it is gone, so a stuck driver leaks one process, not one per read.
_NVIDIA_SMI = threading.Lock()
_abandoned: list[subprocess.Popen] = []
PROBE_RECORD = "nvidia-smi-probe.json"
PROBE_LOCK = ".nvidia-smi-probe.lock"


def _process_start(pid: int) -> int | None:
    """A live process's start time, which a reused PID cannot share; None once it is gone."""
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    except (OSError, IndexError):
        return None
    if len(fields) < 20 or fields[0] in ("Z", "X") or not fields[19].isdigit():
        return None
    return int(fields[19])


# The stand-in a recorded probe starts as: it waits for the word to go, and only then becomes
# nvidia-smi. End of input, from a parent that failed or died before authorising it, makes
# ``read`` fail, so the driver is never touched by a probe the host has no record of.
_GATE = 'read go && exec "$0" "$@"'


class HostProbes:
    """The host's one in-flight ``nvidia-smi``, recorded under the state root before it may
    touch the driver and until it is gone, so a probe outlives the process that started it:
    every worker, the scheduler and a direct run start none while a recorded one lives. A
    reader that must not write, as the monitor, honours the record but keeps none of its own."""

    def __init__(self, state_root: Path, *, record: bool = True):
        self.root, self.record = Path(state_root), record

    def _identity(self) -> tuple[int, int] | None:
        """The recorded probe's PID and start time; None when there is no well-formed one."""
        try:
            document = json.loads((self.root / PROBE_RECORD).read_text())
            pid, started = document["pid"], document["start"]
        except (OSError, ValueError, KeyError, TypeError):
            return None
        if type(pid) is not int or type(started) is not int:
            return None
        return pid, started

    def _live(self) -> bool:
        identity = self._identity()
        return identity is not None and _process_start(identity[0]) == identity[1]

    def start(self, argv: list[str]) -> subprocess.Popen:
        """The probe, running: recorded, then authorised to become ``nvidia-smi``. Any failure
        before that ends the stand-in unexecuted, and raises."""
        if not self.record:
            if self._live():
                raise OSError("nvidia_smi_in_flight")
            return _spawn(argv)
        self.root.mkdir(parents=True, exist_ok=True)
        with (self.root / PROBE_LOCK).open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if self._live():
                raise OSError("nvidia_smi_in_flight")
            # A record naming no live probe, a malformed one included, is stale.
            with contextlib.suppress(FileNotFoundError):
                (self.root / PROBE_RECORD).unlink()
            process = subprocess.Popen(
                ["/bin/sh", "-c", _GATE, *argv],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
            authorised = False
            try:
                started = _process_start(process.pid)
                if started is None:
                    raise OSError("nvidia_smi_identity_unavailable")
                _write_record(self.root / PROBE_RECORD, {"pid": process.pid, "start": started})
                # From the first byte of the word to go the stand-in may become nvidia-smi, so
                # from here it is treated as a probe: recorded until it is confirmed gone.
                authorised = True
                process.stdin.write(b"go\n")
                process.stdin.close()
            except BaseException:
                self._end(process, authorised)
                raise
        return process

    def _end(self, process: subprocess.Popen, authorised: bool) -> None:
        """Stop a probe the parent cannot see through. Unauthorised, it is a stand-in that
        never touched the driver, and is reaped; authorised, it stays recorded until gone."""
        with contextlib.suppress(OSError):
            process.stdin.close()
        with contextlib.suppress(OSError):
            process.kill()
        with contextlib.suppress(OSError):
            process.stdout.close()
        if authorised:
            if process.poll() is None:
                _abandoned.append(process)
            return
        with contextlib.suppress(subprocess.TimeoutExpired):
            process.wait(timeout=5)
        self._clear(process.pid)

    def settle(self, process: subprocess.Popen) -> None:
        """Clear the record once its probe is gone; a probe still alive stays recorded."""
        if not self.record or process.poll() is None:
            return
        with contextlib.suppress(OSError), (self.root / PROBE_LOCK).open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self._clear(process.pid)

    def _clear(self, pid: int) -> None:
        path = self.root / PROBE_RECORD
        with contextlib.suppress(OSError, ValueError, AttributeError):
            if json.loads(path.read_text()).get("pid") == pid:
                path.unlink()


def _write_record(path: Path, document: dict) -> None:
    temporary = path.with_name(f".{path.name}.{os.getpid()}")
    try:
        temporary.write_text(json.dumps(document))
        os.replace(temporary, path)
    except BaseException:
        with contextlib.suppress(OSError):
            temporary.unlink()
        raise


def _spawn(argv: list[str]) -> subprocess.Popen:
    return subprocess.Popen(
        argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
    )


def _bounded(argv: list[str], probes: HostProbes | None = None) -> tuple[int, bytes]:
    """Run *argv* for at most :data:`NVIDIA_SMI_SECONDS`, never waiting on a process that
    will not die: an ``nvidia-smi`` stuck in the kernel is abandoned, not reaped, and while it
    lives, or another read is in flight, no other starts (``OSError``)."""
    if not _NVIDIA_SMI.acquire(blocking=False):
        raise OSError("nvidia_smi_in_flight")
    try:
        _abandoned[:] = [process for process in _abandoned if process.poll() is None]
        if _abandoned:
            raise OSError("nvidia_smi_in_flight")
        process = probes.start(argv) if probes is not None else _spawn(argv)
        try:
            output, _ = process.communicate(timeout=NVIDIA_SMI_SECONDS)
        except BaseException:
            # A timeout or an interruption: the probe is abandoned, and tracked while it lives.
            with contextlib.suppress(OSError):
                process.kill()
            with contextlib.suppress(OSError):
                process.stdout.close()
            if process.poll() is None:
                _abandoned.append(process)
            raise
        finally:
            if probes is not None:
                probes.settle(process)
        return process.returncode, output
    finally:
        _NVIDIA_SMI.release()


def _nvidia_smi(query: list[str], run) -> list[list[str]]:
    code, output = run(["nvidia-smi", *query, "--format=csv,noheader,nounits"])
    if code:
        raise ValueError("nvidia_smi_failed")
    try:
        text = output.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError("nvidia_smi_unreadable") from None
    return [
        [field.strip() for field in line.split(",")] for line in text.splitlines() if line.strip()
    ]


def read_gpus(run=None, *, state_root: Path | None = None, record: bool = True) -> GpuReading:
    """Every GPU's facts and the GPUs running a compute process; nothing, with a reason, when
    ``nvidia-smi`` is missing, fails, hangs or says something unreadable.

    Given the *state_root*, the probe is one of the host's (:class:`HostProbes`); a reader
    that must not write passes ``record=False``."""
    if run is None:
        probes = HostProbes(state_root, record=record) if state_root is not None else None
        run = functools.partial(_bounded, probes=probes)
    try:
        rows = _nvidia_smi(["--query-gpu=" + GPU_QUERY], run)
        apps = _nvidia_smi(["--query-compute-apps=gpu_uuid,pid,used_memory"], run)
        gpus = []
        for row in rows:
            if len(row) != 7 or not _GPU_INDEX.fullmatch(row[0]):
                raise ValueError("nvidia_smi_unreadable")
            index, uuid_, name, used, total, power, driver = row
            gpus.append(
                {
                    "index": int(index),
                    "uuid": uuid_,
                    "name": name,
                    "memory_total_mib": _gpu_number(total),
                    "memory_used_mib": _gpu_number(used),
                    "power_limit_w": _gpu_number(power),
                    "driver_version": driver,
                }
            )
    except (OSError, subprocess.TimeoutExpired):
        return GpuReading(None, reason="nvidia_smi_unavailable")
    except ValueError as error:
        return GpuReading(None, reason=str(error))
    pids = tuple(
        (row[0], int(row[1]) if len(row) > 1 and _GPU_INDEX.fullmatch(row[1]) else None)
        for row in apps
        if row[0]
    )
    return GpuReading(tuple(gpus), frozenset(row[0] for row in apps if row[0]), compute_pids=pids)


@dataclass(frozen=True)
class GpuSlot:
    """One GPU Slot: a ``CUDA_VISIBLE_DEVICES`` value and its lock, or, with no ``gpu_slots``,
    the host-wide lock on the GPUs the runner's own selection gives the server."""

    value: str | None
    lock_path: Path

    @property
    def indices(self) -> frozenset[int] | None:
        return None if self.value is None else frozenset(map(int, self.value.split(",")))

    def gpus(self, reading: GpuReading) -> list[dict[str, Any]] | None:
        """The slot's GPUs; without ``gpu_slots``, every GPU ``nvidia-smi`` lists, which the
        runner's recorded selection narrows."""
        if reading.gpus is None:
            return None
        if self.indices is None:
            return list(reading.gpus)
        return [gpu for gpu in reading.gpus if gpu["index"] in self.indices]

    def busy(self, reading: GpuReading) -> str | None:
        """Why another job keeps this GPU Slot busy, whatever its lock says; None when nothing
        does. Only a listed GPU Slot is checked: without ``gpu_slots`` a host's own display
        may hold GPU memory, and only the lock decides, as it does without a reading."""
        if self.value is None:
            return None
        for gpu in self.gpus(reading) or ():
            if gpu["uuid"] in reading.compute_uuids:
                return "compute_process"
            used = gpu["memory_used_mib"]
            if isinstance(used, (int, float)) and used > BUSY_MEMORY_MIB:
                return "memory_used"
        return None

    def used_outside(
        self, reading: GpuReading, holders: frozenset[int] | None
    ) -> str | Literal[False] | None:
        """Why the slot is used outside the bench; False when the reading shows it is not, and
        None when that cannot be told.

        ``holders`` are the PIDs holding the slot's lock. A compute process on its GPUs that is
        neither one of them nor their descendant is work outside the bench; so, with the lock
        free, is any compute process on them, or memory past ``BUSY_MEMORY_MIB``. With the lock
        held, unexplained memory may be the bench's own, and never counts. Any such use found
        is enough, but finding none tells only from a complete reading: every GPU of the slot
        listed, with the lock held each process on them known by its PID, and with it free each
        GPU's memory known."""
        if self.value is None or holders is None or reading.gpus is None:
            return None
        gpus = self.gpus(reading) or ()
        uuids = {gpu["uuid"] for gpu in gpus}
        if not holders:
            if (why := self.busy(reading)) is not None:
                return why
            unknown = any(not isinstance(gpu["memory_used_mib"], (int, float)) for gpu in gpus)
        else:
            processes = [(u, pid) for u, pid in reading.compute_pids if u in uuids]
            if any(pid is not None and not _descends(pid, holders) for _, pid in processes):
                return "compute_process"
            known = {u for u, pid in processes if pid is not None}
            unknown = not (uuids & reading.compute_uuids) <= known or any(
                pid is None for _, pid in processes
            )
        return None if unknown or self.unknown_gpus(reading) else False

    @property
    def schedule_dir(self) -> Path | None:
        """The directory of the slot's Cooldown Schedule, named by its value as its lock is,
        so reordering ``gpu_slots`` moves no Cooldown; None for the host-wide lock, and for a
        directory the writer would refuse."""
        if self.value is None:
            return None
        return readable_gpu_schedule_dir(self.lock_path.parent, self.value)

    def cooling_until(self, now: datetime | None = None) -> datetime | None:
        """When the slot's Cooldowns in force end; None when none holds it back. Every GPU
        Slot Cooldown holds back every run, whatever its scope, and an unreadable schedule
        holds back nothing."""
        directory = self.schedule_dir
        if directory is None:
            return None
        now = now or datetime.now(UTC)
        return max(
            (c.end for c in read_schedule(directory, now=now) if c.in_force(now)), default=None
        )

    def unknown_gpus(self, reading: GpuReading) -> bool:
        """Whether the slot names a GPU a readable ``nvidia-smi`` does not list."""
        if self.indices is None or reading.gpus is None:
            return False
        return not self.indices <= {gpu["index"] for gpu in reading.gpus}


MAX_ANCESTRY = 64


def _parent(pid: int) -> int | None:
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    except (OSError, IndexError):
        return None
    return int(fields[1]) if len(fields) > 1 and fields[1].isdigit() else None


def _descends(pid: int, ancestors: frozenset[int]) -> bool:
    """Whether ``pid`` is one of ``ancestors`` or below one, walking at most ``MAX_ANCESTRY``
    parents; a process whose ancestry cannot be read is not the bench's."""
    for _ in range(MAX_ANCESTRY):
        if pid in ancestors:
            return True
        parent = _parent(pid)
        if parent is None or parent <= 1 or parent == pid:
            return False
        pid = parent
    return False


EXTENSION_WAIT = 2.0
"""How long a claim or a scheduler pass waits for a schedule's write lock to extend it."""


def _lock_free(path: Path) -> bool:
    """Whether a non-blocking ``flock`` on the lock file is granted, released at once; a
    missing file is free, and one that cannot be opened is not known to be."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    finally:
        os.close(descriptor)
    return True


def _bench_holders(
    path: Path, before: frozenset[int] | None, after: frozenset[int] | None
) -> frozenset[int] | None:
    """Who held the slot's lock across a reading: everyone the lock table named before or
    after it, so a run releasing the slot meanwhile still counts as the bench. None when that
    cannot be told, including a lock the table names no holder for that is held all the same,
    as by a process the bench cannot see. Only the extension probes the lock: a claim taking
    it in that instant would find it busy and pass the slot over."""
    if before is None or after is None:
        return None
    holders = before | after
    if not holders and not _lock_free(path):
        return None
    return holders


def extend_gpu_cooldowns(
    slots: tuple[GpuSlot, ...],
    read=None,
    locks: Path | None = None,
    *,
    reading: GpuReading | None = None,
    now: datetime | None = None,
) -> tuple[str, ...]:
    """Extend each GPU Slot Cooldown that is ending while its slot is used outside the bench,
    returning the slots extended; never raises, since neither a claim nor a scheduler pass may
    fail for it. ``nvidia-smi`` is read only when some Cooldown is ending, between two reads of
    each slot's lock holders (a ``reading`` given is taken before both); nothing is extended
    when the holders cannot be told. A slot a reading shows not used outside the bench after
    its Cooldown ended has the Cooldown dropped, so later work never revives it; a reading that
    cannot tell, such as a failed ``nvidia-smi``, leaves the schedule as it was."""
    from silverquillm.monitor.locks import PROC_LOCKS, lock_holders

    log = logging.getLogger(__name__)
    now = now or datetime.now(UTC)
    locks = locks or PROC_LOCKS
    due = []
    for slot in slots:
        try:
            directory = slot.schedule_dir
            ending = None if directory is None else ending_cooldown(directory, now=now)
            if ending is not None:
                due.append((slot, directory, ending, lock_holders(slot.lock_path, locks)))
        except Exception as error:  # noqa: BLE001 - an extension never fails its caller
            log.warning("gpu %s: cooldown not extended (%s)", slot.value, _why(error))
    if not due:
        return ()
    try:
        if reading is None:
            reading = (read or _host_reader(slots))()
    except Exception as error:  # noqa: BLE001 - an extension never fails its caller
        log.warning("gpu cooldowns not extended (%s)", _why(error))
        return ()
    extended = []
    for slot, directory, ending, before in due:
        try:
            after = lock_holders(slot.lock_path, locks)
            holders = _bench_holders(slot.lock_path, before, after)
            use = slot.used_outside(reading, holders)
            if use:
                if extend_ending(directory, now=now, wait=EXTENSION_WAIT) is not None:
                    extended.append(slot.value)
            elif use is False and ending.end <= now:
                drop_ended(directory, now=now, wait=EXTENSION_WAIT)
        except Exception as error:  # noqa: BLE001 - an extension never fails its caller
            log.warning("gpu %s: cooldown not extended (%s)", slot.value, _why(error))
    return tuple(extended)


def _why(error: Exception) -> str:
    return str(error) or type(error).__name__


def gpu_schedule_dir(state_root: Path, value: str) -> Path:
    """Where the Cooldown Schedule of the GPU Slot ``value`` lives, listed in ``gpu_slots`` or
    not; ``value`` must be one ``gpu_slots`` could hold, so it never leaves the directory."""
    if not GPU_SLOT_VALUE.fullmatch(value):
        raise KarnError("invalid_gpu_slot_value")
    return Path(state_root).resolve() / GPU_SLOTS_DIR / value


def readable_gpu_schedule_dir(state_root: Path, value: str) -> Path | None:
    """The GPU Slot ``value``'s schedule directory, or None when there is none to read: one
    the writer refuses, a symlink or not a directory, is no schedule, so a hold only ever
    comes from a file the tooling can edit."""
    directory = gpu_schedule_dir(state_root, value)
    try:
        if any(path.is_symlink() or not path.is_dir() for path in (directory.parent, directory)):
            return None
    except OSError:
        return None
    return directory


def writable_gpu_schedule_dir(state_root: Path, value: str) -> Path:
    """The GPU Slot ``value``'s schedule directory, created private on first use; one that is
    a symlink, or not a directory, is refused rather than written through."""
    directory = gpu_schedule_dir(state_root, value)
    directory.parent.parent.mkdir(parents=True, exist_ok=True)
    for path in (directory.parent, directory):
        if path.is_symlink() or (path.exists() and not path.is_dir()):
            raise KarnError("gpu_slot_schedule_unusable")
        path.mkdir(mode=0o700, exist_ok=True)
    return directory


def scheduled_gpu_slot_values(state_root: Path) -> tuple[str, ...]:
    """Every GPU Slot value with a schedule directory under the state root, listed in
    ``gpu_slots`` or not, in GPU order; anything else there, and a symlinked directory of
    them, is ignored."""
    root = Path(state_root).resolve() / GPU_SLOTS_DIR
    try:
        if root.is_symlink():
            return ()
        names = [
            entry.name
            for entry in root.iterdir()
            if GPU_SLOT_VALUE.fullmatch(entry.name) and not entry.is_symlink() and entry.is_dir()
        ]
    except OSError:
        return ()
    return tuple(sorted(names, key=lambda name: tuple(map(int, name.split(",")))))


def gpu_slots(state_root: Path, configured: tuple[str, ...] | None) -> tuple[GpuSlot, ...]:
    """The host's GPU Slots in config order; a lock is named by its slot's value, so reordering
    the list never moves a held lock onto another GPU."""
    root = Path(state_root).resolve()
    if configured is None:
        return (GpuSlot(None, root / "model-server.lock"),)
    return tuple(GpuSlot(value, root / f"model-server-gpu-{value}.lock") for value in configured)


def gpu_environment(slot_value: str | None, inherited=None) -> dict[str, str]:
    """The server's GPU selection: a GPU Slot's GPUs in ``nvidia-smi``'s order, or, without
    ``gpu_slots``, the runner's own ``CUDA_VISIBLE_DEVICES`` and ``CUDA_DEVICE_ORDER`` exactly
    as set, empty or absent."""
    if slot_value is not None:
        return {"CUDA_DEVICE_ORDER": "PCI_BUS_ID", "CUDA_VISIBLE_DEVICES": slot_value}
    inherited = os.environ if inherited is None else inherited
    return {name: inherited[name] for name in GPU_SELECTION if name in inherited}


# Locks kept for this process's lifetime: a server that outlived its stop may still be on the
# GPUs, and dropping the last reference to a handle would release its flock.
_kept_locks: list = []


class GpuSlotClaim:
    """A held GPU Slot, the GPU selection its server gets, and what ``nvidia-smi`` said of its
    GPUs when it was claimed.

    Once a server is linked, every release checks it: the slot is released only once the
    server is confirmed stopped, else kept until this process exits."""

    def __init__(self, slot: GpuSlot, handle, reading: GpuReading, inherited=None):
        self.slot, self._handle = slot, handle
        self.gpus = slot.gpus(reading)
        self.gpus_reason = reading.reason
        self.environment = gpu_environment(slot.value, inherited)
        self._server = None

    def link(self, server) -> None:
        """Tie the claim to the server it holds the GPUs for (anything with ``stopped``)."""
        self._server = server

    def release(self) -> None:
        if self._handle is None:
            return
        if self._server is not None and not self._server.stopped:
            self.keep_until_exit()
            return
        self._handle.close()
        self._handle = None

    def keep_until_exit(self) -> None:
        """Hold the lock until this process exits: its server may still be on the GPUs."""
        if self._handle is not None:
            _kept_locks.append(self._handle)
            self._handle = None

    def facts(self) -> dict[str, Any]:
        facts: dict[str, Any] = {
            "gpu_slot": self.slot.value,
            "cuda_visible_devices": self.environment.get("CUDA_VISIBLE_DEVICES"),
            "cuda_device_order": self.environment.get("CUDA_DEVICE_ORDER"),
            "gpus": self.gpus,
        }
        if self.gpus is None:
            facts["gpus_reason"] = self.gpus_reason
        return facts


def _lock(slot: GpuSlot | RelaySlot):
    """The slot's lock, held; None when another process holds it. Raises ``OSError`` when the
    lock file cannot be created or opened."""
    slot.lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = slot.lock_path.open("a")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        return None
    except BaseException:
        handle.close()
        raise
    return handle


def _host_reader(slots: tuple[GpuSlot, ...]):
    """This host's reader, one of its recorded probes; looked up at call time."""
    return functools.partial(read_gpus, state_root=slots[0].lock_path.parent)


def _needs_reading(slots: tuple[GpuSlot, ...]) -> bool:
    return any(slot.value is not None for slot in slots)


def _unknown(slot: GpuSlot) -> str:
    return f"gpu_slot_unknown_gpu:{slot.value}: nvidia-smi lists no such GPU"


def _lock_unusable(path: Path, reason: str) -> str:
    return f"model_server_lock_unusable: {path}: {reason}"


def claim_gpu_slot(
    slots: tuple[GpuSlot, ...], read=None, inherited=None, *, now: datetime | None = None
) -> GpuSlotClaim:
    """The first free GPU Slot, held until released; ``model_server_busy`` when none is.

    A slot naming a GPU ``nvidia-smi`` does not list, or whose lock file cannot be opened, is
    unusable and skipped, never the end of the run; with no slot usable at all the error is
    ``gpu_slot_unknown_gpu:<values>`` when unknown GPUs are why. Either way it defers. A slot
    with a Cooldown in force is passed over like a busy one: the Cooldown gates only this
    claim, never a run already holding the slot."""
    readings = []

    def read_once() -> GpuReading:
        # An extension reads nvidia-smi between its two lock reads; the claim reuses it.
        if not readings:
            readings.append((read or _host_reader(slots))())
        return readings[0]

    extend_gpu_cooldowns(slots, read_once, now=now)
    reading = read_once()
    unusable, unknown = [], []
    for slot in slots:
        if slot.unknown_gpus(reading):
            unusable.append(_unknown(slot))
            unknown.append(slot.value)
            continue
        if slot.cooling_until(now) is not None or slot.busy(reading) is not None:
            continue
        try:
            handle = _lock(slot)
        except OSError as error:
            unusable.append(_lock_unusable(slot.lock_path, error.strerror or type(error).__name__))
            continue
        if handle is None:
            continue
        # A Cooldown set while the lock was being taken still holds the slot back.
        if slot.cooling_until(now) is not None:
            handle.close()
            continue
        return GpuSlotClaim(slot, handle, reading, inherited)
    raise ModelServerBusyError(
        tuple(unusable),
        "gpu_slot_unknown_gpu:" + ",".join(unknown)
        if len(unusable) == len(slots) and unknown
        else None,
    )


def gpu_slot_availability(
    slots: tuple[GpuSlot, ...],
    read=None,
    locks: Path | None = None,
    *,
    now: datetime | None = None,
) -> tuple[bool, tuple[str, ...]]:
    """Whether some GPU Slot looks claimable, and the slots whose lock file is unusable.

    An admission hint for the scheduler, read like the monitor reads it: from the kernel's lock
    table, never by taking a lock a run is about to claim. The claim stays authoritative."""
    from silverquillm.monitor.locks import PROC_LOCKS, held_locks, lock_held

    reading = (read or _host_reader(slots))() if _needs_reading(slots) else GpuReading(None)
    held = held_locks(locks or PROC_LOCKS)
    claimable, unusable = False, []
    for slot in slots:
        if (reason := slot_unusable(slot, reading)) is not None:
            unusable.append(reason)
        elif (
            slot.cooling_until(now) is None
            and slot.busy(reading) is None
            and lock_held(slot.lock_path, held, follow_symlinks=True) is not True
        ):
            claimable = True
    return claimable, tuple(unusable)


def slot_unusable(slot: GpuSlot, reading: GpuReading) -> str | None:
    """Why no run can use *slot*, judged without opening or locking anything: a GPU a readable
    ``nvidia-smi`` does not list, or a lock file this user cannot open. An unread ``nvidia-smi``
    alone never makes a slot unusable. Admission and the monitor share this judgement."""
    if slot.unknown_gpus(reading):
        return _unknown(slot)
    if _unusable(slot.lock_path):
        return _lock_unusable(slot.lock_path, "Permission denied")
    return None


def _unusable(path: Path) -> bool:
    """A lock file this process could not open for a claim, or could not create."""
    if path.exists():
        return not os.access(path, os.R_OK | os.W_OK)
    return path.parent.exists() and not os.access(path.parent, os.W_OK)


@dataclass(frozen=True)
class ModelServerPlan:
    """A spec resolved against this host before any evidence exists."""

    spec: ModelServerSpec
    binary: Path
    version: str
    commit: str
    model_path: Path
    state_root: Path
    files: tuple[tuple[ServerFile, Path], ...] = ()
    host_environment: dict[str, str] = field(default_factory=dict)
    gpu_slots: tuple[str, ...] | None = None
    binary_sha256: str | None = None
    claim: GpuSlotClaim | None = None
    """The GPU Slot the run holds, from its claim until its server stops."""

    @property
    def server_files(self) -> tuple[tuple[ServerFile, Path], ...]:
        """Every file the server reads with its resolved path, the model first."""
        return self.files or ((self.spec.server_files[0], self.model_path),)

    def to_dict(self) -> dict[str, Any]:
        facts = {
            **self.spec.to_dict(),
            "binary": str(self.binary),
            "binary_version": self.version,
            "binary_commit": self.commit,
            "model_path": str(self.model_path),
            "host": {
                "environment": dict(self.host_environment),
                "binary_sha256": self.binary_sha256,
                **(self.claim.facts() if self.claim is not None else {}),
            },
        }
        if self.spec.files:
            facts["file_paths"] = {entry.file: str(path) for entry, path in self.server_files}
        return facts


@dataclass(frozen=True)
class RelaySlot:
    """One of the host's relay slots for one engine, ``anthropic_concurrency`` or
    ``openai_concurrency`` of them, held by a lock file."""

    index: int
    lock_path: Path


def relay_slots(
    state_root: Path, concurrency: int, engine: str = ANTHROPIC_ENGINE
) -> tuple[RelaySlot, ...]:
    """The host's relay slots for *engine*; a lock is named by its engine and slot index, so
    the engines never share slots."""
    root = Path(state_root).resolve()
    return tuple(
        RelaySlot(index, root / f"{engine}-relay-{index}.lock") for index in range(concurrency)
    )


class RelaySlotClaim:
    """A held relay slot, released once the run's relay stops; releasing twice is harmless."""

    def __init__(self, slot: RelaySlot, handle):
        self.slot, self._handle = slot, handle

    def release(self) -> None:
        if self._handle is not None:
            self._handle.close()
            self._handle = None


def claim_relay_slot(
    state_root: Path, concurrency: int, engine: str = ANTHROPIC_ENGINE
) -> RelaySlotClaim:
    """The first free relay slot of *engine*; ``<engine>_relay_busy`` when every one is held."""
    for slot in relay_slots(state_root, concurrency, engine):
        try:
            handle = _lock(slot)
        except OSError:
            # A lock file this user cannot open is no free slot; the others may be.
            continue
        if handle is not None:
            return RelaySlotClaim(slot, handle)
    raise RELAY_BUSY_ERRORS[engine]()


def relay_slot_availability(
    state_root: Path,
    concurrency: int,
    locks: Path | None = None,
    engine: str = ANTHROPIC_ENGINE,
) -> bool:
    """Whether some relay slot looks free, read from the kernel's lock table without taking a
    lock: the scheduler's admission hint. The claim stays authoritative."""
    from silverquillm.monitor.locks import PROC_LOCKS, held_locks, lock_held

    held = held_locks(locks or PROC_LOCKS)
    return any(
        lock_held(slot.lock_path, held, follow_symlinks=True) is not True
        and not _unusable(slot.lock_path)
        for slot in relay_slots(state_root, concurrency, engine)
    )


def api_keys(state_root: Path, engine: str = ANTHROPIC_ENGINE) -> tuple[tuple[str, Path], ...]:
    """The host's keys for *engine* by name: each file of an ``api-keys/<engine>`` directory,
    in name order, or the one file there as ``default``. Each is checked when a run reads it."""
    path = Path(state_root).resolve() / HOSTED_APIS[engine].key_file
    try:
        status = os.lstat(path)
    except OSError:
        return ()
    if not stat.S_ISDIR(status.st_mode):
        return (("default", path),)
    return tuple(
        (name, path / name) for name in sorted(os.listdir(path)) if _KEY_NAME.fullmatch(name)
    )


def anthropic_keys(state_root: Path) -> tuple[tuple[str, Path], ...]:
    return api_keys(state_root, ANTHROPIC_ENGINE)


@dataclass(frozen=True)
class HostedRelayPlan:
    """A hosted API's engine resolved against this host: its relay slot and the key that slot
    uses. It claims no GPU Slot and starts no server."""

    spec: ModelServerSpec
    state_root: Path
    key_file: Path
    key_name: str = "default"
    claim: RelaySlotClaim | None = None

    def to_dict(self) -> dict[str, Any]:
        # The record names where the key came from, never the key.
        host: dict[str, Any] = {"api_key": "host_secret", "api_key_name": self.key_name}
        if self.claim is not None:
            host["relay_slot"] = self.claim.slot.index
        return {**self.spec.to_dict(), "host": host}


# The Anthropic engine's names from before the OpenAI engine, which callers still use.
AnthropicRelayPlan = HostedRelayPlan


def plan_hosted_relay(
    spec: ModelServerSpec, state_root: Path, claim: RelaySlotClaim | None = None
) -> HostedRelayPlan:
    """Refuse a run this host has no usable key for, before any evidence exists. Relay slot
    *i* uses the *i*-th key of the spec's engine modulo their number, so runs spread across the
    host's keys."""
    keys = api_keys(state_root, spec.engine)
    if not keys:
        raise KarnError("model_relay_api_key_unavailable")
    name, key_file = keys[(claim.slot.index if claim is not None else 0) % len(keys)]
    _read_api_key(key_file)
    return HostedRelayPlan(spec, Path(state_root).resolve(), key_file, name, claim)


plan_anthropic_relay = plan_hosted_relay


def _read_api_key(path: Path) -> str:
    """The key: a regular file of this user's that no one else may read, holding one key on
    one line. Opened without blocking and without following a link, so a FIFO or a device is
    refused at once instead of holding the run before it starts; read whole, never by a
    prefix, so a file holding more than one key is refused."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        raise KarnError("model_relay_api_key_unavailable") from None
    # Checked on the descriptor, before a file object exists: opening one on a directory
    # named like a key would raise before this check could refuse it.
    status = os.fstat(descriptor)
    if not stat.S_ISREG(status.st_mode) or status.st_uid != os.getuid() or status.st_mode & 0o077:
        os.close(descriptor)
        raise KarnError("model_relay_api_key_permissions")
    with os.fdopen(descriptor, "rb") as source:
        content = source.read(MAX_KEY_FILE_BYTES + 1)
    if len(content) > MAX_KEY_FILE_BYTES:
        raise KarnError("model_relay_api_key_invalid")
    text = content[:-1] if content.endswith(b"\n") else content
    if not re.fullmatch(rb"[A-Za-z0-9_-]{8,256}", text):
        raise KarnError("model_relay_api_key_invalid")
    return text.decode("ascii")


def claim_model_server(plan: ModelServerPlan, read=None, inherited=None) -> ModelServerPlan:
    """The plan holding the host's first free GPU Slot; ``model_server_busy`` when none is.

    The GPU selection is fixed at the claim, so the server gets the selection the run records
    before launch, whatever the runner's environment says later."""
    slots = gpu_slots(plan.state_root, plan.gpu_slots)
    return replace(plan, claim=claim_gpu_slot(slots, read, inherited))


def server_environment(
    spec: ModelServerSpec,
    host_environment: dict[str, str],
    home: Path,
    inherited: dict[str, str] | None = None,
    *,
    gpu: dict[str, str] | None = None,
) -> dict[str, str]:
    """The whole environment of the server and of its ``--version`` probe: never the runner's,
    where a stray ``LD_LIBRARY_PATH`` or ``LLAMA_ARG_*`` would change the server unseen.

    *home* is an empty directory the bench owns, so llama.cpp reads no user config file;
    *gpu* is the claimed GPU selection (:func:`gpu_environment`); without one, as for the
    ``--version`` probe, the runner's own CUDA selection passes.
    """
    inherited = os.environ if inherited is None else inherited
    environment = {"PATH": inherited["PATH"]} if "PATH" in inherited else {}
    environment.update(host_environment)
    environment.update(spec.environment or ())
    environment.update(HOME=str(home), XDG_CONFIG_HOME=str(home / ".config"))
    environment.update(gpu_environment(None, inherited) if gpu is None else gpu)
    return environment


def plan_model_server(
    spec: ModelServerSpec,
    host: ModelServerHost,
    state_root: Path,
    claim: GpuSlotClaim | None = None,
):
    """Refuse a server this host cannot start: a missing build or file, or the wrong build.

    Given the run's *claim*, the ``--version`` probe runs on the claimed GPU selection, so on a
    host with GPU Slots it never touches another slot's GPUs."""
    refusal = environment_refusal(host.environment, host=True)
    if refusal is not None:
        raise KarnError("model_server_host_environment_" + refusal[:96])
    for config in SYSTEM_CONFIG_FILES:
        if os.path.lexists(config):
            raise KarnError("model_server_config_file_present:" + str(config))
    _setpriv()
    binary = host.llama_cpp.get(spec.build)
    if binary is None:
        raise KarnError("model_server_build_unavailable:" + spec.build)
    if not binary.is_file() or not os.access(binary, os.X_OK):
        raise KarnError("model_server_binary_unavailable:" + spec.build)
    try:
        # The build verified is the build served: the same libraries, the same config.
        with tempfile.TemporaryDirectory(prefix="silverquillm-llama-home-") as home:
            result = subprocess.run(
                [str(binary), "--version"],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
                env=server_environment(
                    spec,
                    host.environment,
                    Path(home),
                    gpu=claim.environment if claim is not None else None,
                ),
            )
    except (OSError, subprocess.TimeoutExpired):
        raise KarnError("model_server_binary_unavailable:" + spec.build) from None
    found = _VERSION.search(result.stdout + result.stderr)
    if found is None or found.group(1) != _BUILD.fullmatch(spec.build).group(1):
        raise KarnError("model_server_build_mismatch:" + spec.build)
    if host.models_dir is None:
        raise KarnError("model_server_models_dir_unset")
    models_dir = host.models_dir.resolve()
    files = []
    for entry in spec.server_files:
        # The server gets the declared name, so llama.cpp derives a split model's other parts
        # from declared names only, never from a link's target.
        path = models_dir / entry.file
        target = path.resolve()
        if models_dir not in target.parents or not target.is_file():
            raise KarnError("model_file_unavailable:" + entry.file)
        files.append((entry, path))
    return ModelServerPlan(
        spec,
        binary.resolve(),
        found.group(0),
        found.group(2),
        files[0][1],
        Path(state_root).resolve(),
        tuple(files),
        dict(host.environment),
        host.gpu_slots,
        _sha256(binary.resolve()),
        claim,
    )


def file_sha256(path: Path) -> str:
    """A declared file's digest, verified during the run."""
    return _sha256(path)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        while chunk := source.read(16 * 1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


class LlamaServer:
    """One loopback ``llama-server`` for one run, stopped with it."""

    def __init__(
        self, plan: ModelServerPlan, log_path: Path, *, ready_seconds: float | None = None
    ):
        self.plan, self.log_path = plan, log_path
        self.ready_seconds = plan.spec.ready_timeout if ready_seconds is None else ready_seconds
        self.process: subprocess.Popen | None = None
        self.port: int | None = None

    def command(self, port: int) -> list[str]:
        spec = self.plan.spec
        return [
            # The parent-death signal: a runner killed outright must not leave the GPUs held.
            _setpriv(),
            "--pdeathsig",
            "TERM",
            "--",
            str(self.plan.binary),
            "--model",
            str(self.plan.model_path),
            *(
                argument
                for entry, path in self.plan.server_files[1:]
                if entry.flag is not None
                for argument in (entry.flag, str(path))
            ),
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--alias",
            spec.served_model,
            "--no-webui",
            *spec.arguments,
        ]

    def __enter__(self):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.port = probe.getsockname()[1]
        home = self.log_path.parent / "model-server-home"
        home.mkdir(exist_ok=True)
        log = self.log_path.open("ab")
        try:
            self.process = subprocess.Popen(
                self.command(self.port),
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                env=server_environment(
                    self.plan.spec,
                    self.plan.host_environment,
                    home,
                    gpu=self.plan.claim.environment if self.plan.claim is not None else None,
                ),
            )
        finally:
            log.close()
        try:
            self._wait_ready()
        except BaseException:
            self.__exit__(None, None, None)
            raise
        return self

    def _wait_ready(self):
        deadline = time.monotonic() + self.ready_seconds
        while True:
            if self.process.poll() is not None:
                raise KarnError("model_server_exited_before_ready")
            with contextlib.suppress(OSError, http.client.HTTPException):
                connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
                try:
                    connection.request("GET", "/health")
                    if connection.getresponse().status == 200:
                        return
                finally:
                    connection.close()
            if time.monotonic() >= deadline:
                raise KarnError("model_server_not_ready")
            time.sleep(1)

    @property
    def stopped(self) -> bool:
        """Whether the server process is confirmed gone, so its GPUs are free."""
        return self.process is None or self.process.poll() is not None

    def __exit__(self, *_):
        if self.stopped:
            return
        self.process.terminate()
        try:
            self.process.wait(timeout=60)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait(timeout=30)


def _usage(usage: Any) -> dict[str, int | None] | None:
    """Chat-completions usage in the record's token keys. llama.cpp bills no cache writes and
    does not split reasoning tokens out of ``completion_tokens``."""
    if not isinstance(usage, dict):
        return None
    prompt_details = usage.get("prompt_tokens_details") or {}
    completion_details = usage.get("completion_tokens_details") or {}

    def count(value):
        return (
            value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None
        )

    return {
        "input_tokens": count(usage.get("prompt_tokens")),
        "cached_input_tokens": count(prompt_details.get("cached_tokens")),
        "cache_write_input_tokens": 0,
        "output_tokens": count(usage.get("completion_tokens")),
        "reasoning_output_tokens": count(completion_details.get("reasoning_tokens")),
        "total_tokens": count(usage.get("total_tokens")),
    }


def _count(value) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _details(usage: dict, key: str) -> dict:
    details = usage.get(key)
    return details if isinstance(details, dict) else {}


def _responses_usage(usage: Any) -> dict[str, int | None] | None:
    """Responses API usage in the record's token keys. OpenAI counts cached tokens within
    input and reasoning tokens within output, the convention the record follows, and bills no
    cache writes (#322)."""
    if not isinstance(usage, dict):
        return None
    return {
        "input_tokens": _count(usage.get("input_tokens")),
        "cached_input_tokens": _count(_details(usage, "input_tokens_details").get("cached_tokens")),
        "cache_write_input_tokens": 0,
        "output_tokens": _count(usage.get("output_tokens")),
        "reasoning_output_tokens": _count(
            _details(usage, "output_tokens_details").get("reasoning_tokens")
        ),
        "total_tokens": _count(usage.get("total_tokens")),
    }


def _messages_usage(usage: Any) -> dict[str, int | None] | None:
    """Messages API usage in the record's token keys, by the rules every Claude run's usage
    follows (``claude_usage``): input includes cache reads and writes, and the one-hour share
    of the writes is kept only when ``cache_creation`` splits them consistently, so that
    requests can be priced (#289). llama.cpp reports neither writes nor a split: it writes
    no cache, so its usage counts zero of both."""
    if not isinstance(usage, dict):
        return None
    if "cache_creation_input_tokens" not in usage and "cache_creation" not in usage:
        usage = {**usage, "cache_creation_input_tokens": 0}
    return claude_usage(usage)


class _Response:
    """What one completion said, assembled from a stream or read whole, in either API."""

    def __init__(self, api: str = CHAT_COMPLETIONS):
        self.api = api
        self.response_id = self.model = self.finish_reason = None
        # The tier OpenAI says served the response, when it says.
        self.service_tier = None
        self.usage = self.timings = None
        self.usage_reports = 0
        self.content: list[str] = []
        self.reasoning: list[str] = []
        self.tool_calls: dict[int, dict[str, Any]] = {}
        self.stream_done = self._streamed = False
        # A Responses response OpenAI reports as failed, or a stream's error event: it ends
        # without a result, however the HTTP response ends.
        self.failed = False
        self._pending = b""
        # A Messages stream's content blocks by index, each "thinking", "text" or "tool_use".
        self._blocks: dict[int, str] = {}

    def usage_row(self) -> dict[str, int | None] | None:
        reader = {MESSAGES: _messages_usage, RESPONSES: _responses_usage}.get(self.api, _usage)
        return reader(self.usage)

    @property
    def complete(self) -> bool:
        """The server finished the completion: a final choice and, for a stream, its end
        marker. An upstream that closes early can still end the HTTP response cleanly."""
        return (
            self.finish_reason is not None
            and not self.failed
            and (self.stream_done or not self._streamed)
        )

    def feed_stream(self, chunk: bytes) -> None:
        self._streamed = True
        lines = (self._pending + chunk).split(b"\n")
        self._pending = lines.pop()
        for line in lines:
            line = line.strip()
            if not line.startswith(b"data:"):
                continue
            payload = line[5:].strip()
            if payload == b"[DONE]":
                self.stream_done = True
                continue
            with contextlib.suppress(ValueError, RecursionError):
                document = json.loads(payload)
                if self.api == MESSAGES:
                    self.ingest_event(document)
                elif self.api == RESPONSES:
                    self.ingest_response_event(document)
                else:
                    self.ingest(document, delta=True)

    def ingest(self, document: Any, *, delta: bool) -> None:
        if not isinstance(document, dict):
            return
        if self.api == MESSAGES:
            self.ingest_message(document)
            return
        if self.api == RESPONSES:
            self.ingest_response(document)
            return
        self.response_id = document.get("id") or self.response_id
        self.model = document.get("model") or self.model
        self.service_tier = document.get("service_tier") or self.service_tier
        if document.get("usage") is not None:
            self.usage = document["usage"]
            self.usage_reports += 1
        if isinstance(document.get("timings"), dict):
            self.timings = document["timings"]
        for choice in document.get("choices") or []:
            if not isinstance(choice, dict):
                continue
            self.finish_reason = choice.get("finish_reason") or self.finish_reason
            message = choice.get("delta" if delta else "message") or {}
            if not isinstance(message, dict):
                continue
            for key in ("content", "refusal"):
                if isinstance(message.get(key), str):
                    self.content.append(message[key])
            if isinstance(message.get("reasoning_content"), str):
                self.reasoning.append(message["reasoning_content"])
            for position, call in enumerate(message.get("tool_calls") or []):
                if not isinstance(call, dict):
                    continue
                index = call.get("index", position) if delta else position
                row = self.tool_calls.setdefault(index, {"id": None, "name": "", "arguments": ""})
                row["id"] = call.get("id") or row["id"]
                # A function tool's call, or a custom tool's, which carries ``input``.
                function = call.get("function") or call.get("custom") or {}
                self._extend(row, function)
            legacy = message.get("function_call")
            if isinstance(legacy, dict):
                # The deprecated single function call, before ``tool_calls``.
                row = self.tool_calls.setdefault(-1, {"id": None, "name": "", "arguments": ""})
                self._extend(row, legacy)

    @staticmethod
    def _extend(row: dict[str, Any], function: Any) -> None:
        if not isinstance(function, dict):
            return
        name = function.get("name")
        given = function.get("arguments", function.get("input"))
        row["name"] += name if isinstance(name, str) else ""
        row["arguments"] += given if isinstance(given, str) else ""

    def ingest_message(self, document: dict) -> None:
        """A whole Messages API response, or the message a stream starts with."""
        self.response_id = document.get("id") or self.response_id
        self.model = document.get("model") or self.model
        self.finish_reason = document.get("stop_reason") or self.finish_reason
        if isinstance(document.get("usage"), dict):
            self.usage = dict(document["usage"])
            if not self._streamed:
                self.usage_reports += 1
        for index, block in enumerate(document.get("content") or []):
            if isinstance(block, dict):
                self._start_block(index, block)

    def _start_block(self, index: int, block: dict) -> None:
        kind = block.get("type")
        self._blocks[index] = kind
        if kind == "text" and isinstance(block.get("text"), str):
            self.content.append(block["text"])
        elif kind == "thinking" and isinstance(block.get("thinking"), str):
            self.reasoning.append(block["thinking"])
        elif kind == "tool_use":
            given = block.get("input")
            self.tool_calls[index] = {
                "id": block.get("id"),
                "name": block.get("name") or "",
                # A stream sends the input as JSON text after an empty start.
                "arguments": json.dumps(given) if given else "",
            }

    def ingest_event(self, event: Any) -> None:
        """One Messages API stream event."""
        if not isinstance(event, dict):
            return
        kind = event.get("type")
        if kind == "message_start" and isinstance(event.get("message"), dict):
            self.ingest_message(event["message"])
        elif (
            kind == "content_block_start"
            and isinstance(event.get("content_block"), dict)
            and isinstance(event.get("index"), int)
        ):
            self._start_block(event["index"], event["content_block"])
        elif kind == "content_block_delta" and isinstance(event.get("delta"), dict):
            delta, index = event["delta"], event.get("index")
            if delta.get("type") == "text_delta" and isinstance(delta.get("text"), str):
                self.content.append(delta["text"])
            elif delta.get("type") == "thinking_delta" and isinstance(delta.get("thinking"), str):
                self.reasoning.append(delta["thinking"])
            elif (
                delta.get("type") == "input_json_delta"
                and index in self.tool_calls
                and isinstance(delta.get("partial_json"), str)
            ):
                self.tool_calls[index]["arguments"] += delta["partial_json"]
        elif kind == "message_delta":
            if isinstance(event.get("delta"), dict):
                self.finish_reason = event["delta"].get("stop_reason") or self.finish_reason
            if isinstance(event.get("usage"), dict):
                # The final usage: message_start's input counts with the output counted here.
                self.usage = {**(self.usage or {}), **event["usage"]}
                self.usage_reports += 1
        elif kind == "message_stop":
            self.stream_done = True

    def ingest_response(self, document: dict) -> None:
        """A Responses API response: whole, or as a stream's events carry it. Its output is
        read only once it has finished, so a stream's deltas are never counted twice.

        The finish reason is the response's own ``status`` when it completed, and for one cut
        short, ``incomplete_details.reason`` (``max_output_tokens`` or ``content_filter``)."""
        self.response_id = document.get("id") or self.response_id
        self.model = document.get("model") or self.model
        self.service_tier = document.get("service_tier") or self.service_tier
        status = document.get("status")
        if status == "completed":
            self.finish_reason = "completed"
        elif status == "incomplete":
            details = document.get("incomplete_details")
            reason = details.get("reason") if isinstance(details, dict) else None
            self.finish_reason = reason if isinstance(reason, str) and reason else "incomplete"
        elif status in ("failed", "cancelled"):
            self.failed = True
            self.finish_reason = status
        else:
            return
        if isinstance(document.get("usage"), dict):
            self.usage = document["usage"]
            self.usage_reports += 1
        output = document.get("output")
        if not isinstance(output, list) or not output:
            # A failed response may list no output; what the stream had sent stands.
            return
        self.content, self.reasoning, self.tool_calls = [], [], {}
        for item in output:
            if isinstance(item, dict):
                self._output_item(item)

    def _output_item(self, item: dict) -> None:
        kind = item.get("type")
        if kind == "message":
            for part in item.get("content") or []:
                if isinstance(part, dict):
                    text = part.get("text") if part.get("type") == "output_text" else None
                    text = part.get("refusal") if part.get("type") == "refusal" else text
                    if isinstance(text, str):
                        self.content.append(text)
        elif kind == "reasoning":
            for part in [*(item.get("summary") or []), *(item.get("content") or [])]:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    self.reasoning.append(part["text"])
        elif kind in RESPONSE_OUTPUT_ITEMS:
            given = item.get("arguments", item.get("input", item.get("action")))
            self.tool_calls[len(self.tool_calls)] = {
                "id": item.get("call_id") or item.get("id"),
                "name": item.get("name") or kind,
                "arguments": given if isinstance(given, str) else json.dumps(given),
            }

    def ingest_response_event(self, event: Any) -> None:
        """One Responses API stream event. A stream ends with ``response.completed``,
        ``response.incomplete`` or ``response.failed``, each carrying the whole response, or
        with an ``error`` event; it sends no ``[DONE]``."""
        if not isinstance(event, dict):
            return
        kind = event.get("type")
        response = event.get("response")
        if kind in ("response.created", "response.in_progress") and isinstance(response, dict):
            self.response_id = response.get("id") or self.response_id
            self.model = response.get("model") or self.model
        elif kind in ("response.completed", "response.incomplete", "response.failed"):
            if isinstance(response, dict):
                self.ingest_response(response)
            self.stream_done = True
        elif kind == "error":
            self.failed = True
            self.finish_reason = self.finish_reason or "error"
            self.stream_done = True
        elif kind in RESPONSE_TEXT_DELTAS and isinstance(event.get("delta"), str):
            # Kept until a final response replaces it, so a cut stream keeps what it said.
            target = self.reasoning if "reasoning" in kind else self.content
            target.append(event["delta"])
        elif kind == "response.output_item.done" and isinstance(event.get("item"), dict):
            item = event["item"]
            if item.get("type") in RESPONSE_OUTPUT_ITEMS and item.get("type") != "reasoning":
                self._output_item(item)

    def message(self) -> dict[str, Any]:
        return {
            "content": "".join(self.content),
            "reasoning": "".join(self.reasoning),
            "tool_calls": [self.tool_calls[key] for key in sorted(self.tool_calls)],
        }


def _kept(value: Any, limit: int) -> Any:
    """Workload-controlled content as kept in the run's files: whole, or cut to ``limit``."""
    text = json.dumps(value, sort_keys=True, default=str)
    if len(text) <= limit:
        return value
    return {"truncated_from_chars": len(text), "head": text[:limit]}


def _conversation(request: dict, target: str) -> Any:
    """The turns a request carries: its ``messages``, or a Responses request's ``input``, a
    list of items or one user message as text."""
    if target != RESPONSES:
        return request.get("messages")
    given = request.get("input")
    return [{"role": "user", "content": given}] if isinstance(given, str) else given


def _from_model(turn: Any) -> bool:
    """A turn the model wrote: an assistant message, or a Responses output item."""
    return isinstance(turn, dict) and (
        turn.get("role") == "assistant" or turn.get("type") in RESPONSE_OUTPUT_ITEMS
    )


def _new_messages(request: dict, target: str = CHAT_COMPLETIONS) -> Any:
    """The turns after the model's last: what the agent added since its last reply."""
    messages = _conversation(request, target)
    if not isinstance(messages, list):
        return []
    added = messages
    for position in range(len(messages) - 1, -1, -1):
        if _from_model(messages[position]):
            added = messages[position + 1 :]
            break
    return _kept(added, MAX_KEPT_MESSAGES_CHARS)


def _opens_conversation(messages: Any) -> bool:
    """Whether a request starts its conversation afresh: no assistant turn yet, as on the first
    request and the first after a compaction."""
    return not isinstance(messages, list) or not any(_from_model(turn) for turn in messages)


def _text(value: Any, limit: int) -> str | None:
    return value[:limit] if isinstance(value, str) else None


def _reasoning_effort(request: dict) -> Any:
    """The effort an OpenAI request asked for: the Responses API's ``reasoning.effort``, or
    Chat Completions' ``reasoning_effort``; None when it names none and the model's default
    applies."""
    reasoning = request.get("reasoning")
    if isinstance(reasoning, dict) and "effort" in reasoning:
        return reasoning["effort"]
    return request.get("reasoning_effort")


Refusal = tuple[str, str]
# What the agent is told for each kind of refusal.
REFUSAL_MESSAGES = {
    "server_state": "it cannot record state kept at OpenAI. Send the whole conversation, with"
    " store false and encrypted reasoning, in each request.",
    "hosted_tool": "the run has no internet, and a tool OpenAI runs itself would reach it. Use"
    " function tools.",
    "remote_content": "the run has no internet, and OpenAI would fetch this content from a URL."
    " Send it inline, as a data: URL.",
    "unknown_content": "the relay passes only the input it can record.",
    "unknown_parameter": "the relay passes only the request keys it knows.",
    "other_model": "this run serves only its construct's model.",
    "invalid_body": "a request must be one standard JSON object, in UTF-8, naming no key twice.",
    "unsupported_parameter": "the relay passes one choice per request at the standard service"
    " tier.",
}


def _named(value: Any) -> str:
    return value[:64] if isinstance(value, str) else type(value).__name__


def _depth(value: Any) -> int:
    """How deep *value* nests, counted without recursion, stopping past the limit."""
    deepest, stack = 0, [(value, 1)]
    while stack and deepest <= MAX_REQUEST_DEPTH:
        node, depth = stack.pop()
        children = (
            node.values() if isinstance(node, dict) else node if isinstance(node, list) else None
        )
        if children is not None:
            deepest = max(deepest, depth)
            stack.extend((child, depth + 1) for child in children)
    return deepest


def _extra_keys(document: dict, allowed) -> str | None:
    extra = sorted(set(document) - set(allowed))
    return extra[0] if extra else None


def _remote_reference(value: Any) -> str | None:
    """A JSON schema keyword that names another document: ``$ref`` or ``$dynamicRef`` other
    than a reference within the document, ``$id`` naming a URL, or ``$schema`` other than a
    JSON Schema meta-schema. Only keywords count: the keys of ``properties`` and the like are
    names, so a property named ``$ref`` passes. Returns the keyword, or None."""
    stack = [(value, False)]
    while stack:
        node, names = stack.pop()
        if isinstance(node, dict):
            for key, child in node.items():
                if not names and key in SCHEMA_REFERENCE_KEYWORDS and _remote(key, child):
                    return key
                stack.append((child, not names and key in SCHEMA_NAME_MAPS))
        elif isinstance(node, list):
            stack.extend((child, False) for child in node)
    return None


def _remote(keyword: str, value: Any) -> bool:
    if not isinstance(value, str):
        return True
    if keyword == "$schema":
        return not META_SCHEMA.fullmatch(value)
    return not value.startswith("#") and (keyword != "$id" or ":" in value or "/" in value)


def _openai_refusal(request: Any, target: str, served_model: str) -> Refusal | None:
    """Why the OpenAI engine refuses a request, as a kind and the key, type or value at fault,
    or None when it passes: anything that would have OpenAI use or keep state, reach the
    internet, bill above standard rates, run another model than the construct's, or carry
    anything the relay does not know (#322)."""
    if not isinstance(request, dict):
        return "invalid_body", "not_an_object"
    if _depth(request) > MAX_REQUEST_DEPTH:
        return "invalid_body", "too_deep"
    if request.get("model") != served_model:
        return "other_model", _named(request.get("model"))
    if SEARCH_MODEL.search(served_model):
        # A search model searches the web on every request, whatever the request says.
        return "hosted_tool", "search_model"
    if "store" in request and request["store"] is not False:
        # Nothing is left at OpenAI either: only an explicit false, or none at all, which a
        # Responses request is then sent with (``_stateless_body``); null means the default.
        return "server_state", "store"
    tier = request.get("service_tier")
    if tier is not None and not (isinstance(tier, str) and tier in SERVICE_TIERS):
        # Priced at standard rates, a faster tier would cost more than the record says.
        return "unsupported_parameter", "service_tier"
    retention = request.get("prompt_cache_retention")
    if retention is not None and not (
        isinstance(retention, str) and retention in PROMPT_CACHE_RETENTIONS
    ):
        return "unknown_content", "prompt_cache_retention"
    if target == CHAT_COMPLETIONS:
        refusal = _chat_refusal(request)
    else:
        refusal = _responses_refusal(request)
    if refusal is None and (extra := _extra_keys(request, REQUEST_KEYS[target])):
        refusal = "unknown_parameter", _named(extra)
    if refusal is None and (keyword := _remote_reference(request)):
        refusal = "remote_content", keyword
    return refusal or _tools_refusal(request.get("tools"), request.get("tool_choice"), target)


def _chat_refusal(request: dict) -> Refusal | None:
    if request.get(HOSTED_SEARCH_KEY) is not None:
        return "hosted_tool", HOSTED_SEARCH_KEY
    modalities = request.get("modalities")
    if request.get("audio") is not None or (modalities is not None and "audio" in repr(modalities)):
        # OpenAI keeps audio it generates, whatever ``store`` says, and the transcript would
        # miss it.
        return "server_state", "audio_output"
    if modalities is not None and modalities != ["text"]:
        return "unknown_content", "modalities"
    # Several choices in one response would each report usage; ``true`` is not one, though
    # Python compares it equal.
    choices = request.get("n")
    if choices is not None and (type(choices) is not int or choices != 1):
        return "unsupported_parameter", "n"
    prediction = request.get("prediction")
    if prediction is not None:
        if not isinstance(prediction, dict) or prediction.get("type") != "content":
            return "unknown_content", "prediction"
        if extra := _extra_keys(prediction, PREDICTION_KEYS):
            return "unknown_content", _named(extra)
        if refusal := _parts_refusal(prediction.get("content"), CHAT_COMPLETIONS):
            return refusal
    messages = request.get("messages")
    if not isinstance(messages, list):
        return "unknown_content", "messages"
    for message in messages:
        if not isinstance(message, dict):
            return "unknown_content", "messages"
        if extra := _extra_keys(message, CHAT_MESSAGE_KEYS):
            return "unknown_content", _named(extra)
        if message.get("audio") is not None:
            # An earlier assistant audio response, named by its id at OpenAI.
            return "server_state", "audio"
        refusal = _parts_refusal(message.get("content"), CHAT_COMPLETIONS) or _calls_refusal(
            message
        )
        if refusal is not None:
            return refusal
    return None


def _calls_refusal(message: dict) -> Refusal | None:
    """A Chat assistant message's tool calls: only calls of tools the agent runs itself, each
    with its name and arguments as text."""
    calls = message.get("tool_calls")
    if calls is not None and not isinstance(calls, list):
        return "unknown_content", "tool_calls"
    for call in calls or []:
        kind = call.get("type") if isinstance(call, dict) else None
        if not isinstance(kind, str) or kind not in CHAT_TOOL_DEFINITION_KEYS:
            return "hosted_tool", _named(kind)
        if extra := _extra_keys(call, {"id", "type", kind}):
            return "unknown_content", _named(extra)
        if refusal := _call_refusal(call.get(kind), "arguments" if kind == "function" else "input"):
            return refusal
    legacy = message.get("function_call")
    return None if legacy is None else _call_refusal(legacy, "arguments")


def _call_refusal(call: Any, given: str) -> Refusal | None:
    if not isinstance(call, dict) or (extra := _extra_keys(call, {"name", given})):
        return "unknown_content", "tool_call" if not isinstance(call, dict) else _named(extra)
    if not isinstance(call.get(given), str):
        return "unknown_content", given
    return None


def _responses_refusal(request: dict) -> Refusal | None:
    for key in SERVER_STATE_KEYS:
        # Only an explicit false leaves a response in the foreground; 0 is not false.
        if request.get(key) is not None and not (key == "background" and request[key] is False):
            return "server_state", key
    include = request.get("include")
    if include is not None:
        if not isinstance(include, list):
            return "unknown_content", "include"
        for value in include:
            if not isinstance(value, str) or value not in INCLUDE_VALUES:
                return "unknown_content", "include:" + _named(value)
    for key, allowed in (("text", TEXT_KEYS), ("reasoning", REASONING_KEYS)):
        value = request.get(key)
        if value is None:
            continue
        if not isinstance(value, dict):
            return "unknown_content", key
        if extra := _extra_keys(value, allowed):
            return "unknown_content", _named(extra)
    text_format = (request.get("text") or {}).get("format")
    if text_format is not None:
        kind = text_format.get("type") if isinstance(text_format, dict) else None
        if not isinstance(kind, str) or kind not in TEXT_FORMAT_KEYS:
            return "unknown_content", "format"
        if extra := _extra_keys(text_format, TEXT_FORMAT_KEYS[kind]):
            return "unknown_content", _named(extra)
    refusal = _items_refusal(request.get("input"))
    if refusal is None and not isinstance(request.get("instructions"), (str, type(None))):
        refusal = _items_refusal(request["instructions"])
    return refusal


# A tool choice naming one tool, per API, by type, with the keys it may carry.
TOOL_CHOICE_KEYS = {
    RESPONSES: {"function": {"type", "name"}, "custom": {"type", "name"}},
    CHAT_COMPLETIONS: {"function": {"type", "function"}, "custom": {"type", "custom"}},
}


def _tools_refusal(tools: Any, choice: Any, target: str) -> Refusal | None:
    """A tool OpenAI runs itself, offered or chosen, or a tool carrying keys the relay does not
    know; the tool types the agent runs itself are an allowlist, so a hosted tool type OpenAI
    adds later is refused too."""
    if tools is not None and not isinstance(tools, list):
        return "hosted_tool", "tools"
    for tool in tools or []:
        kind = tool.get("type") if isinstance(tool, dict) else None
        if not isinstance(kind, str) or kind not in TOOL_KEYS[target]:
            return "hosted_tool", _named(kind)
        if extra := _extra_keys(tool, TOOL_KEYS[target][kind]):
            return "unknown_content", _named(extra)
        if target == CHAT_COMPLETIONS:
            definition = tool.get(kind)
            if not isinstance(definition, dict):
                return "unknown_content", kind
            if extra := _extra_keys(definition, CHAT_TOOL_DEFINITION_KEYS[kind]):
                return "unknown_content", _named(extra)
    if choice is None:
        return None
    if isinstance(choice, str):
        return None if choice in TOOL_CHOICE_MODES else ("hosted_tool", _named(choice))
    return _choice_refusal(choice, target)


def _choice_refusal(choice: Any, target: str) -> Refusal | None:
    """A ``tool_choice`` object: one tool the agent runs itself, by its API's shape, or an
    ``allowed_tools`` list of them, in the Responses API's ``tools`` or Chat Completions'
    ``allowed_tools.tools``, never both."""
    kind = choice.get("type") if isinstance(choice, dict) else None
    if not isinstance(kind, str):
        return "hosted_tool", _named(kind)
    if kind == "allowed_tools":
        if target == RESPONSES:
            if extra := _extra_keys(choice, {"type", "mode", "tools"}):
                return "unknown_content", _named(extra)
            allowed = choice.get("tools")
        else:
            inner = choice.get("allowed_tools")
            if extra := _extra_keys(choice, {"type", "allowed_tools"}):
                return "unknown_content", _named(extra)
            if not isinstance(inner, dict) or (extra := _extra_keys(inner, {"mode", "tools"})):
                return "unknown_content", "allowed_tools" if not isinstance(inner, dict) else extra
            allowed = inner.get("tools")
        if not isinstance(allowed, list):
            return "hosted_tool", "allowed_tools"
        for tool in allowed:
            refusal = _choice_refusal(tool, target)
            if refusal is not None:
                return refusal
        return None
    if kind not in TOOL_CHOICE_KEYS[target]:
        return "hosted_tool", _named(kind)
    if extra := _extra_keys(choice, TOOL_CHOICE_KEYS[target][kind]):
        return "unknown_content", _named(extra)
    if target == CHAT_COMPLETIONS:
        named = choice.get(kind)
        if not isinstance(named, dict) or (extra := _extra_keys(named, {"name"})):
            return "unknown_content", kind if not isinstance(named, dict) else _named(extra)
    return None


# Responses items whose content may be null, so long as the item names it.
NULLABLE_CONTENT = frozenset({"function_call_output", "custom_tool_call_output"})


def _items_refusal(items: Any) -> Refusal | None:
    """Responses input: text, or a list of items the relay can read whole."""
    if items is None or isinstance(items, str):
        return None
    if not isinstance(items, list):
        return "unknown_content", "input"
    for item in items:
        if not isinstance(item, dict):
            return "unknown_content", "input"
        kind = item.get("type")
        if kind is None and "type" not in item and isinstance(item.get("role"), str):
            kind = "message"
        if kind == SERVER_STATE_ITEM:
            return "server_state", SERVER_STATE_ITEM
        if not isinstance(kind, str):
            # With no type and no role, OpenAI may read the item as a reference by id.
            return "server_state", "untyped_item"
        if kind not in INPUT_ITEMS:
            return "unknown_content", _named(kind)
        keys, content = INPUT_ITEMS[kind]
        if extra := _extra_keys(item, keys):
            return "unknown_content", _named(extra)
        if content is not None and (
            content not in item if kind in NULLABLE_CONTENT else item.get(content) is None
        ):
            # Without its content, an item can only name a stored one by its id.
            return "server_state", kind + "_without_content"
        if kind == "reasoning":
            refusal = _reasoning_refusal(item)
        elif kind in ("function_call", "custom_tool_call"):
            given = "arguments" if kind == "function_call" else "input"
            refusal = None if isinstance(item[given], str) else ("unknown_content", given)
        elif kind == "local_shell_call":
            refusal = _shell_refusal(item["action"])
        else:
            refusal = _parts_refusal(item.get("content"), RESPONSES) or _parts_refusal(
                item.get("output"), RESPONSES
            )
        if refusal is not None:
            return refusal
    return None


def _shell_refusal(action: Any) -> Refusal | None:
    """A local shell call's action: a command the agent ran, nothing for OpenAI to do."""
    if not isinstance(action, dict) or action.get("type") != "exec":
        return "unknown_content", "action"
    if extra := _extra_keys(action, SHELL_ACTION_KEYS):
        return "unknown_content", _named(extra)
    return None


def _reasoning_refusal(item: dict) -> Refusal | None:
    if not isinstance(item.get("encrypted_content"), str) or not item["encrypted_content"]:
        # Without its content, a reasoning item names a stored one by its id.
        return "server_state", "reasoning_without_encrypted_content"
    for key, kind in REASONING_PARTS.items():
        parts = item.get(key)
        if parts is None:
            continue
        if not isinstance(parts, list):
            return "unknown_content", key
        for part in parts:
            if (
                not isinstance(part, dict)
                or part.get("type") != kind
                or not isinstance(part.get("text"), str)
                or set(part) != {"type", "text"}
            ):
                return "unknown_content", key
    return None


def _inline(data: Any) -> bool:
    """Content carried in the request itself: a ``data:`` URL."""
    return isinstance(data, str) and data.startswith("data:")


def _inline_file(data: Any) -> bool:
    """A file carried in the request itself: a ``data:`` URL, or raw base64, which holds no
    ``:`` and so names no URL."""
    return _inline(data) or (isinstance(data, str) and BASE64.fullmatch(data) is not None)


def _parts_refusal(parts: Any, target: str) -> Refusal | None:
    """A message's or tool output's content: text, or a list of parts that carry their content
    inline. Anything else, a lone object among them, is refused."""
    if parts is None or isinstance(parts, str):
        return None
    if not isinstance(parts, list):
        return "unknown_content", "content"
    for part in parts:
        if not isinstance(part, dict):
            return "unknown_content", "content"
        kind = part.get("type")
        if not isinstance(kind, str):
            return "unknown_content", _named(kind)
        detail = part.get("file") if kind == "file" else part
        if isinstance(detail, dict) and "file_id" in detail:
            return "server_state", "file_id"
        if kind not in CONTENT_PARTS[target]:
            return "unknown_content", _named(kind)
        if extra := _extra_keys(part, CONTENT_PARTS[target][kind]):
            return "unknown_content", _named(extra)
        refusal = _part_detail_refusal(part, kind, detail)
        if refusal is not None:
            return refusal
    return None


def _part_detail_refusal(part: dict, kind: str, detail: Any) -> Refusal | None:
    breakpoint_ = part.get("prompt_cache_breakpoint")
    if breakpoint_ is not None and (
        not isinstance(breakpoint_, dict)
        or set(breakpoint_) != {"mode"}
        or breakpoint_["mode"] not in CACHE_BREAKPOINT_MODES
    ):
        return "unknown_content", "prompt_cache_breakpoint"
    if kind == "input_image" and not _inline(part.get("image_url")):
        return "remote_content", kind
    if kind == "input_file" and not _inline_file(part.get("file_data")):
        return "remote_content", kind
    if kind == "output_text":
        return _annotations_refusal(part.get("annotations"))
    if kind == "image_url":
        image = part.get("image_url")
        if not isinstance(image, dict) or not _inline(image.get("url")):
            return "remote_content", kind
        if extra := _extra_keys(image, {"url", "detail"}):
            return "unknown_content", _named(extra)
    if kind == "file":
        if not isinstance(detail, dict) or not _inline_file(detail.get("file_data")):
            return "remote_content", kind
        if extra := _extra_keys(detail, {"file_data", "filename"}):
            return "unknown_content", _named(extra)
    return None


def _annotations_refusal(annotations: Any) -> Refusal | None:
    if annotations is None:
        return None
    if not isinstance(annotations, list):
        return "unknown_content", "annotations"
    for annotation in annotations:
        kind = annotation.get("type") if isinstance(annotation, dict) else None
        if not isinstance(kind, str) or kind not in ANNOTATION_KEYS:
            # A citation of a file OpenAI keeps names stored state.
            return "server_state", "annotation:" + _named(kind)
        if extra := _extra_keys(annotation, ANNOTATION_KEYS[kind]):
            return "unknown_content", _named(extra)
    return None


def _stateless_body(request: dict, body: bytes) -> tuple[dict, bytes]:
    """A request that leaves nothing at OpenAI: one that omits ``store``, which OpenAI's
    Responses API defaults to true, is sent with ``store: false``, re-serialized from the
    object the relay checked (which ``_checked_request`` has shown serializes). A request that
    names ``store`` is sent as written."""
    if "store" in request:
        return request, body
    request = {**request, "store": False}
    return request, json.dumps(request, ensure_ascii=False, allow_nan=False).encode("utf-8")


def _checked_request(body: bytes) -> Any:
    """The request as OpenAI would read it, or ValueError: standard JSON in UTF-8, without a
    byte-order mark, a number too large to be finite, NaN or Infinity, a key named twice or
    two keys that differ only in case, or a string no UTF-8 can carry (a lone surrogate)."""
    request = json.loads(
        body.decode("utf-8"),
        object_pairs_hook=_unique_keys,
        parse_constant=_no_constant,
        parse_float=_finite_float,
    )
    # The re-serialization ``_stateless_body`` may do must succeed, so it is tried here.
    json.dumps(request, ensure_ascii=False, allow_nan=False).encode("utf-8")
    return request


def _unreadable(failure: BaseException) -> str:
    """Why a body could not be read as one request, in words that hold none of it."""
    if isinstance(failure, UnicodeEncodeError):
        return "lone_surrogate"
    if isinstance(failure, UnicodeDecodeError):
        return "not_utf8"
    if isinstance(failure, RecursionError):
        return "too_deep"
    reason = str(failure)
    for known in ("duplicate_key", "case_variant_key", "non_standard_constant"):
        if reason.startswith(known):
            return known
    return "not_json"


def _no_constant(name: str) -> Any:
    raise ValueError("non_standard_constant:" + name)


def _finite_float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        # ``1e400`` parses to infinity, which no standard JSON can carry back.
        raise ValueError("non_standard_constant:overflow")
    return value


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """A JSON object with no key twice: a parser that kept another copy would see another
    request than the one the relay checked. Keys that differ only in case are refused where
    they could matter, in the protocol's own objects, by their key allowlists, and pass where
    they are names, in a schema's properties or a command's environment."""
    document = dict(pairs)
    if len(document) != len(pairs):
        raise ValueError("duplicate_key")
    return document


class _EventFile:
    """A JSON-lines file whose committed prefix is whole lines: a failed append is cut back
    before the next one, so recovery never reads a row a live summary did not count."""

    def __init__(self, path: Path):
        self.fd: int | None = os.open(
            path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
        )
        self.committed = 0
        self.broken = False

    def append(self, row: dict[str, Any]) -> bool:
        if self.fd is None or self.broken:
            return False
        try:
            line = memoryview((json.dumps(row, sort_keys=True) + "\n").encode())
        except (TypeError, ValueError):
            return False
        size = len(line)
        try:
            while line:
                line = line[os.write(self.fd, line) :]
        except OSError:
            try:
                os.ftruncate(self.fd, self.committed)
                os.lseek(self.fd, self.committed, os.SEEK_SET)
            except OSError:
                self.broken = True
            return False
        self.committed += size
        return True

    def close(self) -> None:
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None


class ModelRelayCollector:
    """Starts the server on the plan's GPU Slot, relays and records requests, and releases the
    GPU Slot once the server has stopped.

    The relay listens on ``bind_host`` under a secret path, which only the run's proxy
    sidecar is given; the server itself listens on loopback only.
    """

    adapter = TELEMETRY_ADAPTER
    relayed_paths = RELAYED_PATHS
    # What the response events name as the requests' upstream; None for the local server.
    upstream: str | None = None

    def __init__(self, run_dir: Path, *, plan: ModelServerPlan, bind_host: str = "127.0.0.1"):
        self.run_dir, self.plan, self.bind_host = Path(run_dir), plan, bind_host
        self.path = "/model/" + secrets.token_hex(16)
        self.events: list[dict[str, Any]] = []
        self.reasons: list[str] = []
        self.facts: dict[str, Any] = {}
        self._lock = threading.RLock()
        self._exit = contextlib.ExitStack()
        self._server = self._thread = None
        self._sink = self._transcript = None
        self.llama: LlamaServer | None = None
        # Requests between admission and their terminal record, by relay id, with the sockets
        # that cancelling one shuts down.
        self._active: dict[str, list[socket.socket]] = {}
        self._cancelled: set[str] = set()
        self._idle = threading.Condition(self._lock)
        self._closing = self._settled = False

    def __enter__(self):
        self.run_dir.mkdir(parents=True, exist_ok=True)
        if self.plan.claim is not None:
            self._exit.callback(self.plan.claim.release)
        try:
            started = time.monotonic()
            for position, (entry, path) in enumerate(self.plan.server_files):
                if file_sha256(path) != entry.sha256:
                    raise KarnError(
                        "model_digest_mismatch"
                        if position == 0
                        else "model_file_digest_mismatch:" + entry.file
                    )
            # ``model_sha256_verified`` covers every declared file, the model among them.
            self.facts = {
                **self.plan.to_dict(),
                "model_sha256_verified": True,
                "model_bytes": self.plan.model_path.stat().st_size,
                "verify_seconds": round(time.monotonic() - started, 3),
            }
            if self.plan.spec.files:
                self.facts["file_bytes"] = {
                    entry.file: path.stat().st_size for entry, path in self.plan.server_files
                }
            self._sink = self._open(EVENTS_FILE)
            self._transcript = self._open(TRANSCRIPT_FILE)
            started = time.monotonic()
            # Known before it starts, so a server that fails to stop keeps its GPU Slot held.
            self.llama = LlamaServer(self.plan, self.run_dir / SERVER_LOG)
            if self.plan.claim is not None:
                self.plan.claim.link(self.llama)
            self._exit.enter_context(self.llama)
            self.facts["ready_seconds"] = round(time.monotonic() - started, 3)
            self._start_relay()
        except BaseException:
            self._exit.close()
            raise
        return self

    def _open(self, name: str) -> _EventFile:
        sink = _EventFile(self.run_dir / name)
        self._exit.callback(sink.close)
        return sink

    @property
    def endpoint(self) -> str:
        if self._server is None:
            raise RuntimeError("relay_not_started")
        return f"http://{self.bind_host}:{self._server.server_port}{self.path}"

    def mark_incomplete(self, reason: str) -> None:
        with self._lock:
            self.reasons.append(reason)

    def harvest_native(self, native_state: Path) -> None:
        """A model-server run has no native journals; the relay saw every request."""

    def _commit(self, event: dict[str, Any]) -> bool:
        """An event counts only once it is in the file, so live and recovered summaries of
        the run agree."""
        with self._lock:
            if self._sink is None or not self._sink.append(event):
                return False
            self.events.append(event)
            return True

    def record(self, event: dict[str, Any], transcript: dict[str, Any] | None) -> bool:
        with self._lock:
            if self._settled:
                # The summary is computed; a late record would make the event file disagree.
                return False
            if not self._commit(event):
                return False
            if transcript is not None and not (
                self._transcript is not None and self._transcript.append(transcript)
            ):
                # The terminal event stands; the transcript is only short of this row.
                self._commit({"id": event["id"], "kind": TRANSCRIPT_LOST})
            return True

    def _start_relay(self):
        collector = self

        class Relay(BaseHTTPRequestHandler):
            # HTTP/1.0: each response ends when the relay closes, so a stream needs no framing.
            protocol_version = "HTTP/1.0"
            # Reading a request; the sidecar sends each one whole.
            timeout = 300

            def log_message(self, *args):
                pass

            def do_GET(self):
                collector.relay(self)

            def do_POST(self):
                collector.relay(self)

        self._server = ThreadingHTTPServer((self.bind_host, 0), Relay)
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        # Runs before the sinks close and the server stops, so no handler writes to either.
        self._exit.callback(self._settle)

    def relay(self, handler: BaseHTTPRequestHandler) -> None:
        if not handler.path.startswith(self.path + "/"):
            handler.send_error(404)
            return
        # Claude Code asks for ``/v1/messages?beta=true``; the server needs no query.
        target = handler.path[len(self.path) :].partition("?")[0]
        if (handler.command, target) not in self.relayed_paths:
            handler.send_error(404)
            return
        length = handler.headers.get("Content-Length") or "0"
        if not length.isdigit() or int(length) > MAX_REQUEST_BYTES:
            handler.send_error(413)
            return
        body = handler.rfile.read(int(length))
        if target not in COMPLETION_PATHS:
            self._forward(handler, target, body, None)
            return
        checked = self.upstream == OPENAI_ENGINE
        try:
            # The OpenAI engine checks what it forwards, so OpenAI must read the same request:
            # standard JSON in UTF-8, without a byte-order mark, NaN or Infinity, and with no
            # key named twice.
            request = _checked_request(body) if checked else json.loads(body)
        except (ValueError, RecursionError) as failure:
            if checked:
                # Recorded like any refusal, so a retry that succeeds never hides the attempt;
                # the record names only why, never the body.
                self._refuse(handler, None, "invalid_body", _unreadable(failure))
            else:
                handler.send_error(400)
            return
        if checked:
            try:
                refusal = _openai_refusal(request, target, self.plan.spec.served_model)
            except Exception:  # noqa: BLE001 -- a check that fails refuses; it never forwards.
                # No request the relay could not check reaches OpenAI, nor goes unrecorded.
                refusal = "invalid_body", "check_failed"
            if refusal:
                self._refuse(handler, request, *refusal)
                return
        if checked and target == RESPONSES:
            try:
                request, body = _stateless_body(request, body)
            except (ValueError, RecursionError) as failure:
                # ``_checked_request`` already serialized it; this is never expected to fail.
                self._refuse(handler, None, "invalid_body", _unreadable(failure))
                return
        request = request if isinstance(request, dict) else {}
        # Several choices in one stream would each report usage; pi asks for one.
        if target == CHAT_COMPLETIONS and request.get("n", 1) != 1:
            handler.send_error(400)
            return
        self._forward(handler, target, body, request)

    def _refuse(self, handler, request: Any, kind: str, state: str) -> None:
        """Answers a request the OpenAI engine will not forward, and records it as refused: it
        never reached OpenAI and cost nothing, so it is counted apart from failed requests and
        leaves the run's usage complete (#322)."""
        reason = f"request_uses_{kind}:{state}"
        now = int(time.time() * 1000)
        identity = "relay-" + uuid.uuid4().hex
        readable = isinstance(request, dict)
        recorded = self.record(
            {
                "id": identity,
                "kind": "response",
                "response_id": identity,
                "thread_id": THREAD_ID,
                # Only text, at most a few hundred characters, from a request that was refused.
                "requested_model": _text(request.get("model"), 256) if readable else None,
                "reasoning_effort": _text(_reasoning_effort(request), 64) if readable else None,
                "refused": True,
                "status": 400,
                "error": reason,
                "usage": None,
                "timestamp_ms": now,
                "completed_ms": now,
                **({"upstream": self.upstream} if self.upstream is not None else {}),
            },
            None,
        )
        if not recorded:
            # The refusal stands; the run's measurements say one went unrecorded.
            self.mark_incomplete("relay_refusal_unrecorded")
        body = json.dumps(
            {
                "error": {
                    "type": "invalid_request_error",
                    "code": "relay_refused_" + kind,
                    "param": state,
                    "message": f"The benchmark relay refuses {state}: " + REFUSAL_MESSAGES[kind],
                }
            }
        ).encode()
        with contextlib.suppress(OSError):
            handler.send_response(400)
            handler.send_header("Content-Type", "application/json")
            handler.send_header("Content-Length", str(len(body)))
            handler.end_headers()
            handler.wfile.write(body)

    def _admit(self, identity, client: socket.socket, request, started_ms) -> bool:
        """Registers a request, and durably records its start before the server sees it: a
        runner that dies mid-request still leaves the request counted, as unfinished. A start
        that cannot be written is refused, so the file and the summary never disagree."""
        with self._lock:
            if self._closing or self._sink is None or self._sink.broken:
                return False
            if request is not None:
                start = {
                    "id": identity,
                    "kind": REQUEST_STARTED,
                    "requested_model": _kept(request.get("model"), 256),
                    "stream": bool(request.get("stream")),
                    "timestamp_ms": started_ms,
                }
                if not self._commit(start):
                    return False
            self._active[identity] = [client]
            return True

    def _connected(self, identity, upstream: socket.socket) -> None:
        with self._lock:
            # Kept apart from the connection, which drops its socket once a response that
            # closes the connection begins.
            self._active[identity].append(upstream)
            if identity in self._cancelled:
                raise ConnectionAbortedError

    def _release(self, identity) -> None:
        with self._lock:
            self._active.pop(identity, None)
            self._idle.notify_all()

    def _cancel_active(self) -> None:
        with self._lock:
            for identity, sockets in self._active.items():
                self._cancelled.add(identity)
                for held in sockets:
                    # Wakes the handler's blocked read or write; llama-server drops the task.
                    with contextlib.suppress(OSError):
                        held.shutdown(socket.SHUT_RDWR)

    def _forward(self, handler, target: str, body: bytes, request: dict | None) -> None:
        started_ms = int(time.time() * 1000)
        # One event per relayed request, whatever ids the server reuses.
        identity = "relay-" + uuid.uuid4().hex
        connection = self._connection()
        if not self._admit(identity, handler.connection, request, started_ms):
            with contextlib.suppress(OSError):
                handler.send_error(503)
            return
        try:
            self._relay_upstream(handler, target, body, request, identity, connection, started_ms)
        finally:
            self._release(identity)

    def _connection(self) -> http.client.HTTPConnection:
        return http.client.HTTPConnection(
            "127.0.0.1", self.llama.port, timeout=self.plan.spec.request_timeout
        )

    def _upstream_headers(self, handler, body: bytes) -> dict[str, str]:
        return {"Content-Type": "application/json"} if body else {}

    def _relay_upstream(self, handler, target, body, request, identity, connection, started_ms):
        response, status, error = _Response(target), None, None
        headers: dict[str, str] = {}
        try:
            connection.connect()
            self._connected(identity, connection.sock)
            headers = self._upstream_headers(handler, body)
            connection.request(handler.command, target, body or None, headers)
            upstream = connection.getresponse()
            status = upstream.status
            handler.send_response(status)
            kind = upstream.getheader("Content-Type", "application/json")
            handler.send_header("Content-Type", kind)
            handler.send_header("Cache-Control", "no-cache")
            handler.end_headers()
            streaming = kind.startswith("text/event-stream")
            whole = []
            while chunk := upstream.read1(65536):
                if streaming:
                    response.feed_stream(chunk)
                elif request is not None:
                    whole.append(chunk)
                try:
                    handler.wfile.write(chunk)
                    handler.wfile.flush()
                except OSError:
                    error = "client_disconnected"
                    break
            if whole:
                with contextlib.suppress(ValueError, RecursionError):
                    response.ingest(json.loads(b"".join(whole)), delta=False)
            if upstream.length:
                error = error or "upstream_response_truncated"
            if request is not None and status == 200 and not error and not response.complete:
                error = (
                    "upstream_response_failed"
                    if response.failed
                    else "upstream_response_incomplete"
                )
        except (OSError, http.client.HTTPException) as failure:
            error = error or "upstream_failed:" + type(failure).__name__
            if status is None:
                with contextlib.suppress(OSError):
                    handler.send_error(502)
        finally:
            connection.close()
        if identity in self._cancelled:
            # A cancelled stream can end like a finished one; it is never counted as complete.
            error = "cancelled_at_finalize"
        if request is None:
            return
        try:
            recorded = self._observe(
                identity, target, request, response, status, error, started_ms, headers
            )
        except Exception:  # noqa: BLE001 -- a request the server saw is never left unrecorded.
            recorded = False
        if not recorded:
            # If this cannot be written either, the durable start leaves the request unfinished.
            self.record(
                {
                    "id": identity,
                    "kind": "response",
                    "response_id": identity,
                    "status": status,
                    "error": "observation_failed",
                    "usage": None,
                    "timestamp_ms": started_ms,
                },
                None,
            )

    def _observe(
        self, identity, target, request, response: _Response, status, error, started_ms, sent
    ):
        message = response.message()
        messages = _conversation(request, target)
        overrides = sorted(set(request) - ORDINARY_REQUEST_KEYS[target])
        event = {
            "id": identity,
            "kind": "response",
            "response_id": _kept(response.response_id, 256) or identity,
            "thread_id": THREAD_ID,
            "model": _kept(response.model, 256),
            "requested_model": _kept(request.get("model"), 256),
            "request_parameters": _kept(
                {key: request[key] for key in overrides}, MAX_KEPT_FIELD_CHARS
            ),
            "status": status,
            "error": error,
            "finish_reason": _kept(response.finish_reason, 64),
            "usage": response.usage_row(),
            "usage_reports": response.usage_reports,
            "timings": _kept(response.timings, MAX_KEPT_FIELD_CHARS),
            "tool_calls": len(message["tool_calls"]),
            "stream": bool(request.get("stream")),
            "max_completion_tokens": _kept(request.get(OUTPUT_LIMIT_KEYS[target]), 64),
            "request_messages": len(messages) if isinstance(messages, list) else None,
            "timestamp_ms": started_ms,
            "completed_ms": int(time.time() * 1000),
        }
        if self.upstream is not None:
            event["upstream"] = self.upstream
        if self.upstream == ANTHROPIC_ENGINE:
            beta = sent.get("anthropic-beta")
            event["anthropic_beta"] = beta.split(",") if beta else []
        if self.upstream == OPENAI_ENGINE:
            event["reasoning_effort"] = _kept(_reasoning_effort(request), 64)
            # Requests are priced at standard rates, so the tier is kept beside them.
            event["service_tier"] = _kept(response.service_tier, 32)
            if "service_tier" in request:
                event["requested_service_tier"] = _kept(request["service_tier"], 32)
        transcript = {
            "id": identity,
            "response_id": event["response_id"],
            "timestamp_ms": started_ms,
            "new_messages": _new_messages(request, target),
            "response": _kept(message, MAX_KEPT_MESSAGES_CHARS),
            "finish_reason": response.finish_reason,
            "status": status,
            "error": error,
        }
        system = {MESSAGES: "system", RESPONSES: "instructions"}.get(target)
        if system in request and _opens_conversation(messages):
            # The Messages API carries the system prompt beside the messages, not among them,
            # and the Responses API its instructions.
            transcript["system"] = _kept(request[system], MAX_KEPT_MESSAGES_CHARS)
        return self.record(event, transcript)

    def _settle(self) -> None:
        """Stops admitting requests, cancels those in flight, and waits a bounded time for
        their terminal records; nothing is recorded after this returns."""
        with self._lock:
            if self._settled:
                return
            self._closing = True
        self._cancel_active()
        self._stop_relay()
        with self._lock:
            deadline = time.monotonic() + SETTLE_SECONDS
            while self._active and (remaining := deadline - time.monotonic()) > 0:
                self._idle.wait(remaining)
            self._settled = True

    def finalize(self, *, exit_kind: str) -> dict[str, Any]:
        self._settle()
        with self._lock:
            result = summarize_model_events(
                self.events, exit_kind=exit_kind, collection_reasons=self.reasons
            )
            fd = os.open(
                self.run_dir / "observations.json",
                os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW,
                0o600,
            )
            with os.fdopen(fd, "w", encoding="utf-8") as output:
                json.dump(result, output, sort_keys=True, indent=2)
                output.write("\n")
            return result

    def _stop_relay(self):
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._thread.join(timeout=5)
            self._server = None

    def __exit__(self, *_):
        self._exit.close()


class HostedRelayCollector(ModelRelayCollector):
    """Relays the run's requests to a provider's API, adding the host's API key, and records
    them as a local server's are (#289, #322). No server starts and no GPU Slot is held."""

    api: HostedApi

    def __init__(self, run_dir: Path, *, plan: HostedRelayPlan, bind_host: str = "127.0.0.1"):
        super().__init__(run_dir, plan=plan, bind_host=bind_host)
        self._key: str | None = None
        self._tls = ssl.create_default_context()

    def __enter__(self):
        self.run_dir.mkdir(parents=True, exist_ok=True)
        if self.plan.claim is not None:
            # Released once the relay stops, before grading, so the next run need not wait.
            self._exit.callback(self.plan.claim.release)
        try:
            # Read at the start, so a key changed mid-run cannot split one run across two.
            self._key = _read_api_key(self.plan.key_file)
            self.facts = self.plan.to_dict()
            self._sink = self._open(EVENTS_FILE)
            self._transcript = self._open(TRANSCRIPT_FILE)
            self._start_relay()
        except BaseException:
            self._exit.close()
            raise
        return self

    def _connection(self) -> http.client.HTTPConnection:
        return http.client.HTTPSConnection(
            self.api.host, timeout=self.plan.spec.request_timeout, context=self._tls
        )


class AnthropicRelayCollector(HostedRelayCollector):
    """The Messages API to Anthropic, with the host's key as ``x-api-key`` (#289)."""

    api = HOSTED_APIS[ANTHROPIC_ENGINE]
    relayed_paths = api.relayed_paths
    upstream = api.engine

    def _upstream_headers(self, handler, body: bytes) -> dict[str, str]:
        headers = {"Content-Type": "application/json", "x-api-key": self._key}
        for name in ANTHROPIC_HEADERS:
            value = handler.headers.get(name)
            if value is not None and ANTHROPIC_HEADER_VALUE.fullmatch(value):
                headers[name] = value
        headers.setdefault("anthropic-version", ANTHROPIC_VERSION)
        return headers


class OpenAIRelayCollector(HostedRelayCollector):
    """The Responses and Chat Completions APIs to OpenAI, with the host's key as a bearer token
    (#322). No header of the workload's passes: the sidecar forwards none of OpenAI's."""

    api = HOSTED_APIS[OPENAI_ENGINE]
    relayed_paths = api.relayed_paths
    upstream = api.engine

    def _upstream_headers(self, handler, body: bytes) -> dict[str, str]:
        return {"Content-Type": "application/json", "Authorization": "Bearer " + self._key}


HOSTED_COLLECTORS = {
    ANTHROPIC_ENGINE: AnthropicRelayCollector,
    OPENAI_ENGINE: OpenAIRelayCollector,
}


def _sum(rows, key):
    values = [row[key] for row in rows if isinstance(row.get(key), (int, float))]
    return sum(values) if values else 0


def server_timings(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Throughput over every completed request, from the server's own ``timings``."""
    timings = [row["timings"] for row in rows if isinstance(row.get("timings"), dict)]
    prompt_ms, generation_ms = _sum(timings, "prompt_ms"), _sum(timings, "predicted_ms")
    prompt, generated = _sum(timings, "prompt_n"), _sum(timings, "predicted_n")
    return {
        "requests_with_timings": len(timings),
        "prompt_tokens_processed": prompt,
        "prompt_cache_tokens": _sum(timings, "cache_n"),
        "generated_tokens": generated,
        "prompt_seconds": round(prompt_ms / 1000, 3),
        "generation_seconds": round(generation_ms / 1000, 3),
        "prompt_tokens_per_second": round(prompt * 1000 / prompt_ms, 3) if prompt_ms else None,
        "generation_tokens_per_second": (
            round(generated * 1000 / generation_ms, 3) if generation_ms else None
        ),
    }


def summarize_model_events(events, *, exit_kind: str, collection_reasons=()) -> dict[str, Any]:
    """Measurements from the relay's events.

    Every request reaches one server, so the relay cannot tell a second agent process from
    the main one: subagent use is unknown, never ``none``.
    """
    reasons = list(collection_reasons)
    unique: dict[str, dict[str, Any]] = {}
    starts: dict[str, dict[str, Any]] = {}
    transcript_lost: set[str] = set()
    for event in events:
        if not isinstance(event, dict) or not event.get("id"):
            continue
        if event.get("kind") == "response":
            unique.setdefault(event["id"], event)
        elif event.get("kind") == REQUEST_STARTED:
            starts.setdefault(event["id"], event)
        elif event.get("kind") == TRANSCRIPT_LOST:
            transcript_lost.add(event["id"])
    unfinished = [start for identity, start in starts.items() if identity not in unique]
    for start in unfinished:
        # Started and never settled: cut off at the deadline, or its runner died.
        unique[start["id"]] = {
            "id": start["id"],
            "kind": "response",
            "status": None,
            "error": "request_unfinished",
            "usage": None,
            "timestamp_ms": start.get("timestamp_ms"),
        }
    rows = sorted(unique.values(), key=lambda row: row.get("timestamp_ms") or 0)
    # A request the relay refused never reached the API and cost nothing: it is counted apart,
    # so it never leaves the run's usage incomplete (#322).
    refused = [row for row in rows if row.get("refused") is True]
    # Whether the run relayed to a provider's API, judged before refusals are set apart, so a
    # run whose every request was refused still has a known cost of zero.
    hosted = any(row.get("upstream") in HOSTED_APIS for row in rows)
    rows = [row for row in rows if row.get("refused") is not True]
    completed = [row for row in rows if row.get("status") == 200 and not row.get("error")]
    failed = len(rows) - len(completed)
    if failed:
        # The server may have done the work of a request whose usage never reached the relay.
        reasons.append("relayed_request_incomplete")
    if any((row.get("usage_reports") or 0) > 1 for row in completed):
        reasons.append("multiple_usage_reports")
    requests = []
    for row in completed:
        usage = row.get("usage")
        if usage is None:
            reasons.append("response_usage_missing")
            usage = dict.fromkeys(TOKEN_KEYS)
        requests.append(
            {
                "response_id": row["response_id"],
                "thread_id": THREAD_ID,
                "model": row.get("model"),
                "usage": usage,
                "timestamp_ms": row.get("timestamp_ms"),
                "compaction": False,
                "finish_reason": row.get("finish_reason"),
                "timings": row.get("timings"),
                # Only an OpenAI-engine row names its service tier; other rows are as before.
                **({"service_tier": row["service_tier"]} if row.get("service_tier") else {}),
            }
        )
    if exit_kind != "completed":
        reasons.append("execution_did_not_complete")
    measurements = _measurements(
        requests,
        len(completed),
        sum(row.get("tool_calls") or 0 for row in completed),
        reasons,
        True,
        {
            "source": TELEMETRY_ADAPTER,
            "relayed_requests": len(rows),
            "failed_requests": failed,
            "unfinished_requests": len(unfinished),
            "transcript_rows_missing": len(transcript_lost),
            "requests_with_parameter_overrides": sum(
                1 for row in rows if row.get("request_parameters")
            ),
            # Only a run that had a request refused says so, so other runs record as before.
            **({"refused_requests": len(refused)} if refused else {}),
        },
        subagent_threads=None,
        subagents=None,
        subagents_reason="threads_not_observable",
        # A local server's name is an alias the recipe chose, so no hosted model's price
        # applies to it; requests relayed to a provider's API are priced like its CLI's runs.
        prices=MODEL_PRICES if hosted else {},
    )
    measurements["server_timings"] = server_timings(completed)
    return measurements
