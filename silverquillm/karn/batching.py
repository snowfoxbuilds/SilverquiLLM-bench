"""Local Karn batches, filling available login slots under one queue owner."""

from __future__ import annotations

import contextlib
import json
import logging
import math
import os
import re
import signal
import stat
import tempfile
import time
import tomllib
import uuid
from datetime import UTC, datetime
from multiprocessing.connection import wait
from pathlib import Path

from silverquillm.queue_state import SchedulerLock, _write_atomically

from . import provenance
from .cooldowns import held_until
from .definition import KarnError, construct_definition_path, read_regular, strict_json
from .execution import NATIVE_TELEMETRY, host_max_live_runs, host_model_server, run_benchmark
from .grader import DEFAULT_GRADING_TIMEOUT
from .login import LOGIN_PLUGINS, LoginInUseError
from .login_pool import LoginPool, LoginPoolUnavailableError, enrolled_slots, logins_root
from .model_server import (
    ANTHROPIC_ENGINE,
    HOSTED_APIS,
    ModelServerHost,
    extend_gpu_cooldowns,
    gpu_slot_availability,
    gpu_slots,
    relay_slot_availability,
)
from .records import RecordWritePendingError
from .scheduler_worker import SpawnWorker, owner_alive

# New batch files declare FORMAT; earlier karn-v4 files keep loading unchanged. The batch
# format is independent of its candidates' Construct Definition versions.
FORMAT = "karn-v5"
# The deferral key of entries waiting for a GPU Slot: no login plugin is named this.
MODEL_SERVER_POOL = "model_server"
# Anthropic-engine runs, bounded by the host's relay slots (#291), and OpenAI-engine runs,
# bounded by their own (#322): one deferral pool per hosted API's engine.
ANTHROPIC_RELAY_POOL = "anthropic_relay"
RELAY_POOLS = {engine + "_relay": engine for engine in HOSTED_APIS}
# The refusal that defers an entry, to the relay pool it waits in.
RELAY_BUSY_POOLS = {api.busy_reason: api.engine + "_relay" for api in HOSTED_APIS.values()}
FORMATS = ("karn-v4", FORMAT)
# Seconds each Docker call of the live-run cap may take before the scheduler's own count stands.
LIVE_COUNT_DOCKER_TIMEOUT = 5


def running_run_containers() -> tuple[list, str | None]:
    """The run containers running on this host, and why they cannot be read if they cannot."""
    from silverquillm.monitor.containers import docker_runner, run_containers

    return run_containers(docker_runner(LIVE_COUNT_DOCKER_TIMEOUT), running_only=True)


# ``slot-N`` must fit a Login Pool slot name's 64 characters: N has at most 59 digits.
MAX_SLOT_NUMBER = 10**59 - 1


def _valid_slots(slots) -> bool:
    """A Batch's ``slots``: distinct slot numbers, each naming ``slot-N`` of a run's pool.

    TOML integers have no size limit here, so the bound is an integer comparison made before
    any number is turned into text.
    """
    return (
        isinstance(slots, list)
        and bool(slots)
        and all(type(slot) is int and 1 <= slot <= MAX_SLOT_NUMBER for slot in slots)
        and len(set(slots)) == len(slots)
    )


LAUNCH_GROUP_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")


def _valid_launch_groups(specs: list[dict], slots) -> bool:
    """Each label names one run of two or more contiguous entries, no more than the slots the
    Batch allows: a group that could never hold its logins at once would wait forever."""
    seen = set()
    for label, members in _group_runs(specs):
        if label is None:
            continue
        # A label met again after other entries is a group split in two.
        if label in seen or len(members) < 2:
            return False
        if slots is not None and len(members) > len(slots):
            return False
        seen.add(label)
    return True


def _group_runs(specs: list[dict]) -> list[tuple[str | None, list[int]]]:
    """The entries in order, as runs of consecutive entries sharing a launch group label."""
    runs: list[tuple[str | None, list[int]]] = []
    for index, spec in enumerate(specs):
        label = spec.get("launch_group")
        if label is not None and runs and runs[-1][0] == label:
            runs[-1][1].append(index)
        else:
            runs.append((label, [index]))
    return runs


def launch_group_members(batch: dict, index: int) -> list[int]:
    """The entries that launch together with entry ``index``: its Launch Group, or itself."""
    for label, members in _group_runs(batch["runs"]):
        if index in members:
            return members if label is not None else [index]
    raise IndexError(index)


def match_slots(choices: list[list[str]]) -> list[str] | None:
    """A different slot for each member from its own ``choices`` (each in slot order), or None.

    Each member in entry order takes the lowest of its choices that still leaves every later
    member a slot, judged by bipartite matching with augmenting paths: polynomial in members
    and slots, so a large group that cannot fit is refused at once.
    """

    def fits(start: int, taken: frozenset[str]) -> bool:
        holder: dict[str, int] = {}

        def augment(member: int, seen: set[str]) -> bool:
            for slot in choices[member]:
                if slot in taken or slot in seen:
                    continue
                seen.add(slot)
                if slot not in holder or augment(holder[slot], seen):
                    holder[slot] = member
                    return True
            return False

        return all(augment(member, set()) for member in range(start, len(choices)))

    if not fits(0, frozenset()):
        return None
    plan: list[str] = []
    for member, options in enumerate(choices):
        plan.append(
            next(s for s in options if s not in plan and fits(member + 1, frozenset(plan + [s])))
        )
    return plan


# A Launch Group member whose model neither its worker nor its build has told: it reserves
# no slot, rather than standing for every model.
UNKNOWN_MODEL = object()


def spec_definition_facts(spec: dict, bench_root: Path) -> tuple[str, str | None] | None:
    """The login pool and model a run spec's candidate uses, read from its built Construct
    Definition as metadata only (no image is inspected), or None when they cannot be told.

    The lookup is optional, so any failure means unknown: the file is read only if it is a
    regular file of bounded size, without blocking, and every field is checked.
    """
    try:
        build = Path(spec["build_output"])
        if not build.is_absolute():
            build = bench_root / build
        # The worker's own checks: a valid construct name, inside the build, no symlinks.
        path = construct_definition_path(build, spec["construct"])
        document = strict_json(read_regular(path))
        runtime = document["runtime"]
        ids = [plugin["id"] for plugin in runtime["plugins"]]
        if len(ids) != 1 or not isinstance(ids[0], str) or ids[0] not in LOGIN_PLUGINS:
            return None
        environment = runtime.get("environment")
        model = environment.get("CONSTRUCT_MODEL") if isinstance(environment, dict) else None
        return ids[0], model if isinstance(model, str) and model else None
    except Exception:  # noqa: BLE001 - optional metadata: a damaged build only means unknown
        return None


def group_key(batch: dict, index: int, members: list[int]) -> tuple:
    """What a deferral or a slot assignment was made for: the cursor, the specs of the
    entries it starts and the Batch's slots. Any edit to these makes it stale."""
    specs = tuple(json.dumps(batch["runs"][i], sort_keys=True, default=str) for i in members)
    return index, specs, slot_names(batch)


def slot_names(batch: dict) -> tuple[str, ...] | None:
    """The login slots a Batch's runs may take, as their pool names them; None for any slot."""
    slots = batch.get("slots")
    return None if slots is None else tuple(f"slot-{slot}" for slot in slots)


def load_batch(path: Path) -> dict | None:
    try:
        value = tomllib.loads(path.read_text())
    except (OSError, ValueError):
        raise KarnError("batch_unreadable:" + path.name) from None
    if value.get("format") not in FORMATS:
        return None
    if set(value) - {"format", "not_before", "runs", "slots"} or not isinstance(
        value.get("runs"), list
    ):
        raise KarnError("invalid_karn_batch:" + path.name)
    if "slots" in value and not _valid_slots(value["slots"]):
        raise KarnError("invalid_batch_slots:" + path.name)
    allowed = {
        "build_output",
        "construct",
        "benchmark",
        "budget_seconds",
        "native_telemetry",
        "launch_group",
    }
    for spec in value["runs"]:
        if (
            not isinstance(spec, dict)
            or set(spec) - allowed
            or any(
                not isinstance(spec.get(key), str) or not spec[key]
                for key in ("build_output", "construct", "benchmark")
            )
            or type(spec.get("budget_seconds", 86400)) is not int
            or spec.get("budget_seconds", 86400) < 1
            or spec.get("native_telemetry", "auto") not in NATIVE_TELEMETRY
            or (
                "launch_group" in spec
                and not (
                    isinstance(spec["launch_group"], str)
                    and LAUNCH_GROUP_LABEL.fullmatch(spec["launch_group"])
                )
            )
        ):
            raise KarnError("invalid_karn_run_spec:" + path.name)
    if not _valid_launch_groups(value["runs"], value.get("slots")):
        raise KarnError("invalid_launch_group:" + path.name)
    due = value.get("not_before")
    if due is not None and (not isinstance(due, datetime) or due.tzinfo is None):
        raise KarnError("batch_not_before_requires_timezone")
    return value


def read_state(path: Path, batch_id: str) -> dict | None:
    if not path.exists():
        return None
    if path.is_symlink():
        raise KarnError("batch_state_symlink")
    try:
        value = json.loads(path.read_text())
        if (
            value.get("schema_version") != 2
            or value.get("batch") != batch_id
            or not isinstance(value["runs"], list)
        ):
            raise ValueError
        for index, row in enumerate(value["runs"]):
            if row["index"] != index or row["status"] not in ("running", "done", "failed"):
                raise ValueError
            if not isinstance(row["run_id"], str) or not isinstance(row["spec"], dict):
                raise TypeError
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", row["run_id"]):
                raise ValueError
            # A Launch Group's recorded identity: its label and first entry, when present.
            start = row.get("launch_group_start", 0)
            if type(start) is not int or not isinstance(row["spec"].get("launch_group", ""), str):
                raise TypeError
            if start < 0:
                raise ValueError
        return value
    except (OSError, ValueError, KeyError, TypeError):
        raise KarnError("batch_state_invalid:" + batch_id) from None


# The queue ledger: every Batch the scheduler has seen in this directory, in queue order. It is
# not a ``*.json`` file in ``state/`` so that no Batch id can collide with it.
LEDGER_FILENAME = "queue.json"


def read_ledger(directory: Path) -> list[dict] | None:
    """The directory's queue ledger entries in queue order, or None when it has none yet."""
    path = Path(directory) / LEDGER_FILENAME
    if path.is_symlink():
        raise KarnError("queue_ledger_symlink")
    if not path.exists():
        return None
    if not path.is_file():
        raise KarnError("queue_ledger_invalid")
    try:
        value = json.loads(path.read_text())
        entries = value["batches"]
        if value.get("schema_version") != 1 or not isinstance(entries, list):
            raise ValueError
        seen = set()
        for entry in entries:
            queued_at = entry.get("queued_at")
            if (
                not isinstance(entry["batch"], str)
                or entry["batch"] in seen
                or type(entry["acknowledged"]) is not bool
                or not (queued_at is None or isinstance(queued_at, str))
            ):
                raise ValueError
            seen.add(entry["batch"])
        return entries
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        raise KarnError("queue_ledger_invalid") from None


# The dispatch control: whether the scheduler may launch new runs. Written by the operator's
# ``queue pause|drain|resume``; the scheduler only turns a finished drain into a pause.
CONTROL_FILENAME = "control.json"
DISPATCH_MODES = ("running", "paused", "draining")


CONTROL_LIMIT = 4096
"""A control file is a few dozen bytes; anything larger is not one."""


CONTROL_LOCK_FILENAME = ".control.lock"
CONTROL_LOCK_TIMEOUT = 30.0
CLAIM_GLOB = ".karn-control-claim-*.json"
"""A control file moved aside by an earlier scheduler version that then crashed."""


def read_control(directory: Path) -> dict:
    """The directory's dispatch mode: ``running`` without a control file.

    A control file that cannot be read means someone meant to stop dispatch, so it reads as
    ``paused`` with an ``error``; it never reads as ``running``. Neither does a missing file
    while a moved-aside copy waits to be put back. It never raises: this runs in the
    scheduler's loop, where an exception would interrupt every run in flight.
    """
    directory = Path(directory)
    control = _read_control_path(directory / CONTROL_FILENAME)
    if control["mode"] == "running" and _claims(directory):
        return {"mode": "paused", "since": None, "error": "dispatch_control_claim_unresolved"}
    return control


def _claims(directory: Path) -> list[Path]:
    try:
        return sorted(directory.glob(CLAIM_GLOB))
    except Exception:  # noqa: BLE001 - an unlistable directory is reported by the file read
        return []


def _read_control_path(path: Path) -> dict:
    try:
        # O_NONBLOCK: a FIFO put in its place opens at once instead of blocking the loop.
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return {"mode": "running", "since": None}
    except Exception as error:  # noqa: BLE001 - a symlink (ELOOP), EACCES, anything: paused
        return {
            "mode": "paused",
            "since": None,
            "error": "dispatch_control_unreadable:" + type(error).__name__,
        }
    try:
        with os.fdopen(fd, "rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > CONTROL_LIMIT:
                raise ValueError
            data = handle.read(CONTROL_LIMIT + 1)
        if len(data) > CONTROL_LIMIT:
            raise ValueError
        value = json.loads(data)
        if (
            value.get("schema_version") != 1
            or value.get("mode") not in ("paused", "draining")
            or not isinstance(value.get("since"), str)
        ):
            raise ValueError
        return {"mode": value["mode"], "since": value["since"]}
    except Exception:  # noqa: BLE001 - never interrupt the scheduler over this file
        return {"mode": "paused", "since": None, "error": "dispatch_control_invalid"}


def _control_not_a_file(path: Path) -> KarnError:
    return KarnError(f"dispatch_control_not_a_file: remove the directory {path} by hand")


@contextlib.contextmanager
def control_lock(directory: Path, timeout: float = CONTROL_LOCK_TIMEOUT):
    """Serialize every change of the dispatch mode: the ``queue`` commands and a finished drain.

    Separate from the scheduler's lifetime lock, and held only for one read-and-replace, so
    an operator command never waits on a serving scheduler.
    """
    import fcntl

    path = Path(directory) / CONTROL_LOCK_FILENAME
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o644)
    try:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise KarnError("dispatch_control_busy") from None
                time.sleep(0.05)
        yield
    finally:
        os.close(fd)


def write_control(directory: Path, mode: str, *, only_if: str | None = None) -> dict:
    """Set the dispatch mode; ``running`` removes the control file.

    Under the control lock, the current mode is read and the whole file replaced in one
    rename, never removed first: a failure leaves the previous file, so a stop request is
    never lost. A symlink, FIFO, oversized or garbled file in its place is replaced without
    being read through; only a directory there is refused. With ``only_if``, the file is
    replaced only while it still holds that mode, so an operator's later command wins.
    """
    if mode not in DISPATCH_MODES:
        raise KarnError("dispatch_mode_invalid:" + mode)
    directory = Path(directory)
    path = directory / CONTROL_FILENAME
    if os.path.isdir(path) and not os.path.islink(path):
        raise _control_not_a_file(path)
    if not directory.is_dir():
        raise KarnError("batches_dir_missing")
    with control_lock(directory):
        _reconcile_claims(directory)
        current = read_control(directory)
        if only_if is not None and current["mode"] != only_if:
            return current
        if mode == "running":
            with contextlib.suppress(FileNotFoundError):
                path.unlink()
            return read_control(directory)
        # Pausing a drain, or draining again, keeps the time dispatch first stopped.
        since = current["since"] if current["mode"] != "running" and current["since"] else None
        payload = json.dumps(
            {"schema_version": 1, "mode": mode, "since": since or datetime.now(UTC).isoformat()},
            indent=2,
        )
        _write_atomically(path, payload + "\n", prefix=".karn-control-")
        return read_control(directory)


def _reconcile_claims(directory: Path) -> None:
    """Put back a control file an earlier scheduler moved aside, under the control lock.

    A claim is removed only once a control file is in place: either the claim was restored,
    or a file written since supersedes it. If the restore fails the claim stays, and dispatch
    stays closed (``read_control`` reads a lone claim as paused).
    """
    path = Path(directory) / CONTROL_FILENAME
    for claimed in _claims(directory):
        if not os.path.lexists(path):
            with contextlib.suppress(FileExistsError):
                os.link(claimed, path, follow_symlinks=False)
        if os.path.lexists(path):
            claimed.unlink()


def queue_order(names, ledger: list[dict] | None) -> list[str]:
    """Queue order: the ledger's order, then Batches it has not recorded yet in name order."""
    rank = {entry["batch"]: index for index, entry in enumerate(ledger or ())}
    return sorted(names, key=lambda name: (rank.get(name, len(rank)), name))


def stateless_status(batch_id: str, ledger: list[dict] | None) -> str:
    """``pending`` for a Batch the scheduler will acknowledge by itself, else ``missing_state``.

    Only a Batch an existing ledger has never seen is new. Without a ledger nothing tells a
    new Batch from one whose state was lost, so the operator acknowledges it.
    """
    if ledger is not None and all(entry["batch"] != batch_id for entry in ledger):
        return "pending"
    return "missing_state"


def _readable_ledger(directory: Path) -> tuple[list[dict] | None, str | None]:
    """For read-only views: the ledger, or none and the reason it is damaged."""
    try:
        return read_ledger(directory), None
    except KarnError as error:
        return None, str(error)


def queue_rows(directory: Path) -> list[dict]:
    rows = []
    ledger, damaged = _readable_ledger(Path(directory))
    paths = {path.stem: path for path in Path(directory).glob("*.toml")}
    for path in (paths[name] for name in queue_order(paths, ledger)):
        batch = None
        try:
            batch = load_batch(path)
            if batch is None:
                rows.append(
                    {"batch": path.stem, "format": "legacy", "status": "unsupported_legacy_batch"}
                )
                continue
            state = read_state(Path(directory) / "state" / (path.stem + ".json"), path.stem)
            started = len(state["runs"]) if state else 0
            status = (
                stateless_status(path.stem, ledger)
                if state is None
                else "running"
                if any(r["status"] == "running" for r in state["runs"])
                else "pending"
                if started < len(batch["runs"])
                else "done"
            )
            if damaged and status != "done" and status != "running":
                # A damaged ledger stops all dispatch, not only stateless Batches.
                status = "ledger_damaged"
            rows.append(
                {
                    "batch": path.stem,
                    "format": batch["format"],
                    "status": status,
                    "started": started,
                    "total": len(batch["runs"]),
                    "runs": state["runs"] if state else [],
                    **({"error": damaged} if status == "ledger_damaged" else {}),
                }
            )
        except KarnError as error:
            rows.append(
                {
                    "batch": path.stem,
                    "format": batch["format"] if batch else FORMAT,
                    "status": "error",
                    "error": str(error),
                }
            )
    return rows


def _failure_reason(error: Exception) -> str:
    """A KarnError's code, else only the exception type: messages can carry paths or secrets."""
    return str(error) if isinstance(error, KarnError) else type(error).__name__


def _recovered(row: dict, record) -> None:
    """Close a running row from its recovery record, keeping the link to the original execution."""
    status = record.run_metadata["execution"]["status"]
    if record.run_id != row["run_id"]:
        row["recovery_record"] = record.run_id
    row["execution_run_id"] = record.run_metadata.get("execution_run_id", row["run_id"])
    row["recovery_of"] = record.run_metadata.get("recovery_of")
    row.update(
        status="done" if status == "completed" else "failed",
        execution_status=status,
        candidate=record.candidate.to_dict(),
    )
    row.setdefault("recovered_at", datetime.now(UTC).isoformat())
    if status != "completed":
        row["error"] = "prior_runner_interrupted"


def _link_recovery(row: dict, record) -> None:
    """Record a linked recovery of the row's own observation; the original row stays as it was."""
    if record is not None and record.run_id != row["run_id"]:
        _recovered(row, record)


def mark_broken_launch_groups(state: dict) -> None:
    """Mark every row of a Launch Group one of whose members failed without running.

    A member that never produced a run record (its row failed with no ``execution_status``:
    refused with its group, failed before its run started, or found never launched by
    recovery) leaves its partners unpaired, whether they ran or not.

    A group is its label together with ``launch_group_start``, the entry index its first
    member had, recorded on every grouped row: an edit may reuse a label for a later group,
    which must never mark an earlier one. Rows written before that field existed have none
    and form groups by label among themselves only.
    """
    groups: dict[tuple, list[dict]] = {}
    for row in state["runs"]:
        label = row["spec"].get("launch_group")
        if label is not None:
            groups.setdefault((label, row.get("launch_group_start")), []).append(row)
    for rows in groups.values():
        if len(rows) > 1 and any(
            row["status"] == "failed" and "execution_status" not in row for row in rows
        ):
            for row in rows:
                row["launch_group_broken"] = True


def _published(row: dict) -> None:
    row.pop("record_write_pending", None)
    if row.get("error") == "record_write_pending":
        del row["error"]


class KarnScheduler:
    # Serve's pause between passes, its own so a test can stop it without patching the
    # process-wide time.sleep that a run's worker thread also calls.
    _pause = staticmethod(time.sleep)

    def __init__(
        self,
        batches_dir: Path,
        *,
        bench_root: Path,
        results_dir: Path,
        results_repo: Path,
        state_root: Path,
        replay_without_state=(),
        collector_host: str | None = None,
        grader_image: str | None = None,
        grading_timeout: int = DEFAULT_GRADING_TIMEOUT,
        executor=run_benchmark,
        recoverer=None,
        allow_dirty: bool = False,
        worker_factory=SpawnWorker,
        slot_poll_seconds: float = 5.0,
        model_server_host: ModelServerHost | None = None,
        gpu_reader=None,
        live_run_cap=host_max_live_runs,
        container_reader=None,
    ):
        self.directory = Path(batches_dir).resolve()
        self.options = {
            "bench_root": Path(bench_root).resolve(),
            "results_dir": Path(results_dir).resolve(),
            "results_repo": Path(results_repo).resolve(),
            "state_root": Path(state_root).resolve(),
            "collector_host": collector_host,
            "grader_image": grader_image,
            "grading_timeout": grading_timeout,
        }
        self.allow_dirty = allow_dirty
        self.replay = set(replay_without_state)
        self.executor, self.recoverer = executor, recoverer
        self.worker_factory = worker_factory
        self.slot_poll_seconds = slot_poll_seconds
        # The host's GPU Slots, as the scheduler sees them to admit model-server entries.
        self.model_server_host, self.gpu_reader = model_server_host, gpu_reader
        # The host's cap on live runs, read on every pass so a change needs no restart.
        self.live_run_cap = live_run_cap
        self.cap_state: str | None = None
        # The host's running run containers, read only while a cap is set (a test injects it).
        self.container_reader = container_reader or running_run_containers
        self.container_state: str | None = None
        self.warnings = []
        # Why the latest pass could dispatch nothing at all, when its queue ledger failed.
        self.dispatch_blocked: str | None = None
        # Replay acknowledgements whose ledger write failed; dispatch stays blocked until saved.
        self.unsaved_acknowledgements: set[str] = set()
        # Set when a pass ends because a drain finished: no run is in flight any more.
        self.drained = False
        self.dispatch_mode = "running"
        # Login pools that could serve no entry during the latest pass, by batch.
        self.unavailable_logins: dict[str, str] = {}
        # Launch Groups the latest pass refused because they could never start.
        self.refused_groups: list[str] = []

    def _warn(self, message: str) -> None:
        """Log each distinct problem once per scheduler; the file itself is never rewritten."""
        if message not in self.warnings:
            self.warnings.append(message)
            logging.getLogger(__name__).warning("%s", message)

    def _save(self, path, state):
        mark_broken_launch_groups(state)
        path.parent.mkdir(parents=True, exist_ok=True)
        # Every ``*.json`` in ``state/`` is a Batch's, so a file a crash leaves must not be one.
        _write_atomically(
            path,
            json.dumps(state, sort_keys=True, indent=2) + "\n",
            prefix=".karn-state-",
            suffix=".tmp",
        )

    def _save_ledger(self, entries: list[dict]) -> None:
        _write_atomically(
            self.directory / LEDGER_FILENAME,
            json.dumps({"schema_version": 1, "batches": entries}, indent=2) + "\n",
            prefix=".karn-ledger-",
        )

    def _start_state(self, state_path: Path, batch_id: str) -> dict:
        """Write a Batch's empty state, never replacing a state file that appeared meanwhile."""
        state = {"schema_version": 2, "batch": batch_id, "runs": []}
        state_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".karn-state-", suffix=".tmp", dir=state_path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(json.dumps(state, sort_keys=True, indent=2) + "\n")
            os.link(tmp, state_path)
        except FileExistsError:
            return read_state(state_path, batch_id)
        finally:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
        return state

    def _remove_stale_ledger_temps(self) -> None:
        """Temporary ledger files left by a crash; only the lock holder writes them."""
        for path in self.directory.glob(".karn-ledger-*.json"):
            with contextlib.suppress(OSError):
                path.unlink()

    def _sync_ledger(self) -> list[dict]:
        """Record every Batch file the ledger has not seen, and return the ledger.

        Without a ledger, every Batch present is recorded, and one without state stays
        unacknowledged: nothing then tells a new Batch from one whose state was lost. With a
        ledger, a valid Batch it has never seen is new and is acknowledged here. Its empty
        state is written before its entry, so a crash between the two leaves a Batch that
        starts normally, never one that reads as lost.
        """
        state_dir = self.directory / "state"
        self._remove_stale_ledger_temps()
        self._restore_control_claims()
        entries = read_ledger(self.directory)
        changed = entries is None
        if entries is None:
            names = {path.stem for path in self.directory.glob("*.toml")}
            names |= {path.stem for path in state_dir.glob("*.json")}
            entries = [
                {
                    "batch": name,
                    "queued_at": None,
                    "acknowledged": (state_dir / (name + ".json")).exists(),
                }
                for name in sorted(names)
            ]
        known = {entry["batch"] for entry in entries}
        for path in sorted(self.directory.glob("*.toml")):
            if path.stem in known:
                continue
            state_path = state_dir / (path.stem + ".json")
            try:
                if load_batch(path) is None:
                    # Left unrecorded, so correcting it to a Karn Batch admits it then.
                    self._warn("unsupported_legacy_batch:" + path.name)
                    continue
                if read_state(state_path, path.stem) is None:
                    self._start_state(state_path, path.stem)
            except KarnError as error:
                # Not yet a valid Batch, perhaps still being written: it stays unrecorded.
                self._warn(str(error))
                continue
            entries.append(
                {
                    "batch": path.stem,
                    "queued_at": datetime.now(UTC).isoformat(),
                    "acknowledged": True,
                }
            )
            known.add(path.stem)
            changed = True
        if changed:
            self._save_ledger(entries)
        return entries

    def _gpu_slot_claimable(self) -> bool:
        """Whether a model-server entry could claim a GPU Slot now; an unreadable host config
        lets the entry retry and refuse with its own reason."""
        try:
            host = self.model_server_host or host_model_server()
        except KarnError:
            return True
        claimable, unusable = gpu_slot_availability(
            gpu_slots(self.options["state_root"], host.gpu_slots), self.gpu_reader
        )
        for problem in unusable:
            self._warn(problem + "; that GPU Slot is skipped")
        return claimable

    def _relay_slot_claimable(self, pool: str = ANTHROPIC_RELAY_POOL) -> bool:
        """Whether an entry of the pool's engine could claim a relay slot now; an unreadable
        host config lets the entry retry and refuse with its own reason."""
        try:
            host = self.model_server_host or host_model_server()
        except KarnError:
            return True
        engine = RELAY_POOLS.get(pool, ANTHROPIC_ENGINE)
        return relay_slot_availability(
            self.options["state_root"], host.relay_concurrency(engine), engine=engine
        )

    def _extend_gpu_cooldowns(self) -> None:
        """Extend the GPU Slot Cooldowns ending while their GPUs are used outside the bench,
        once a pass; an unreadable host config, or a failed extension, only skips it."""
        try:
            host = self.model_server_host or host_model_server()
        except KarnError:
            return
        if not host.gpu_slots:
            return
        slots = gpu_slots(self.options["state_root"], host.gpu_slots)
        for value in extend_gpu_cooldowns(slots, self.gpu_reader):
            logging.getLogger(__name__).info(
                "gpu %s: cooldown extended while used outside the bench", value
            )

    def _dispatch_open(self) -> bool:
        """Whether new runs may launch; each change of dispatch mode is logged once."""
        control = read_control(self.directory)
        mode = control["mode"] + (f" ({control['error']})" if control.get("error") else "")
        if mode != self.dispatch_mode:
            self.dispatch_mode = mode
            if control["mode"] != "running" or control.get("error"):
                logging.getLogger(__name__).warning(
                    "dispatch %s: no new run is launched until `queue resume`", mode
                )
            else:
                logging.getLogger(__name__).info("dispatch running")
        return control["mode"] == "running"

    def _host_live_runs(self, own: set[str]) -> int:
        """The runs live on the host, each counted once: the scheduler's own, and every running
        run container.

        A scheduler's run has no container while it stages, starts a model server, harvests or
        grades, so its own set is not a subset of the containers' (nor the reverse): the count
        is the union by run id. The containers cover direct runs, runs whose worker died and
        another scheduler's. When Docker cannot be read, the scheduler's own runs stand; each
        change is logged once.
        """
        try:
            containers, problem = self.container_reader()
        except Exception as error:  # noqa: BLE001 - a Docker failure must never escape dispatch
            containers, problem = [], f"{type(error).__name__}: {error}"
        if problem != self.container_state:
            self.container_state = problem
            if problem is None:
                logging.getLogger(__name__).info("running containers readable again")
            else:
                logging.getLogger(__name__).warning(
                    "running run containers unreadable (%s): max_live_runs counts only the"
                    " scheduler's own live runs",
                    problem,
                )
        if problem is not None:
            return len(own)
        return len(own | {container.run_id for container in containers if container.running})

    def _under_live_run_cap(self, live: set[str]) -> bool:
        """Whether one more run may start beside the ``live`` run ids."""
        return self._live_run_capacity(live)[0]

    def _live_run_capacity(self, live: set[str]) -> tuple[bool, int | None, int | None]:
        """One reading of the host's capacity for a dispatch pass: whether any run may start
        beside the ``live`` run ids, the cap, and the places left (None without a cap). Each
        change of whether runs may start is logged once.

        The cap counts ``live`` together with the host's running run containers, each run once;
        with no cap, Docker is not asked. An unreadable host configuration starts nothing, as a damaged
        control file pauses, and blocks dispatch so ``--once`` fails. Any ``Exception`` counts
        as unreadable: one that escaped the scheduling loop would interrupt every live run.
        """
        cap = room = None
        try:
            cap = self.live_run_cap()
        except Exception as error:  # noqa: BLE001 - any failure to read the cap must not reach the interrupt handler
            state = f"max_live_runs unreadable ({error})"
            self.dispatch_blocked = state
        else:
            state = None
            if cap is not None:
                room = cap - self._host_live_runs(live)
                if room <= 0:
                    state = f"max_live_runs {cap} reached"
        if state != self.cap_state:
            self.cap_state = state
            if state is None:
                logging.getLogger(__name__).info("live runs under max_live_runs")
            else:
                logging.getLogger(__name__).warning(
                    "%s: no new run is launched until a live run finishes or the host"
                    " configuration changes",
                    state,
                )
        return state is None, cap, room

    def _finish_drain(self) -> None:
        """A drain whose in-flight runs have all finished stays paused across restarts.

        Only a control file still saying ``draining`` becomes ``paused``: a ``queue resume``
        or another ``queue`` command given meanwhile wins. Nothing is in flight, so a control
        file that cannot be written is only reported.
        """
        log = logging.getLogger(__name__)
        try:
            control = write_control(self.directory, "paused", only_if="draining")
        except (KarnError, OSError) as error:
            log.warning(
                "drain finished: no run is in flight, but %s could not be set to paused (%s);"
                " dispatch stays %s",
                CONTROL_FILENAME,
                error,
                read_control(self.directory)["mode"],
            )
            return
        log.warning(
            "drain finished: no run is in flight; dispatch is %s%s",
            control["mode"],
            " until `queue resume`" if control["mode"] != "running" else "",
        )

    def _restore_control_claims(self) -> None:
        """Put back a control file moved aside by a crash, without ever losing the only copy."""
        if not _claims(self.directory):
            return
        try:
            with control_lock(self.directory):
                _reconcile_claims(self.directory)
        except (KarnError, OSError) as error:
            logging.getLogger(__name__).warning(
                "dispatch stays paused: a moved-aside %s could not be put back (%s)",
                CONTROL_FILENAME,
                error,
            )

    def run_until_idle(self) -> int:
        """One pass; when nothing ran only because no login could serve it, that is an error."""
        self._require_package()
        with SchedulerLock(self.directory):
            count = self._run_locked()
            if self.drained:
                self._finish_drain()
        if self.dispatch_blocked:
            # Idle because the ledger stopped every dispatch is not idle: --once must fail.
            raise KarnError(self.dispatch_blocked)
        if self.refused_groups:
            # A Launch Group that can never start was recorded failed: --once must say so.
            raise KarnError(self.refused_groups[0])
        if not count and self.unavailable_logins:
            raise LoginPoolUnavailableError(min(self.unavailable_logins.values()))
        return count

    def _retry_pending(self, state_path: Path, state: dict, row: dict) -> None:
        """Publish a retained record or settle the run's login; never execute the task again."""
        from .recovery import LoginSettlementPendingError

        try:
            record = self.recoverer(run_id=row["run_id"], spec=row["spec"], **self.options)
        except RecordWritePendingError as error:
            # An unconfirmed observation may have gained a retained linked recovery meanwhile.
            _link_recovery(row, error.record)
            row["record_write_pending"] = True
            self._save(state_path, state)
            return
        except LoginSettlementPendingError as error:
            _link_recovery(row, error.record)
            _published(row)
            row["login_settlement_pending"] = str(error)
            self._save(state_path, state)
            return
        except Exception as error:  # noqa: BLE001 -- one unrecoverable row must not stop every scheduler start.
            self._warn(f"{state_path.stem}: pending retry failed: {_failure_reason(error)}")
            return
        _link_recovery(row, record)
        _published(row)
        row.pop("login_settlement_pending", None)
        self._save(state_path, state)

    def _recover_running_states(self):
        from .recovery import LoginSettlementPendingError, RunNeverLaunchedError

        states = {}
        for state_path in sorted((self.directory / "state").glob("*.json")):
            try:
                header = json.loads(state_path.read_text())
            except (OSError, ValueError):
                raise KarnError("queue_state_unreadable:" + state_path.name) from None
            if not isinstance(header, dict) or header.get("schema_version") != 2:
                self._warn("unsupported_legacy_state:" + state_path.name)
                continue
            state = read_state(state_path, state_path.stem)
            states[state_path.stem] = state
            if self.recoverer is None:
                from .recovery import recover_benchmark

                self.recoverer = recover_benchmark
            for row in state["runs"]:
                if owner_alive(row.get("worker")):
                    continue
                if row.get("record_write_pending") or row.get("login_settlement_pending"):
                    self._retry_pending(state_path, state, row)
                if row["status"] != "running":
                    continue
                try:
                    record = self.recoverer(run_id=row["run_id"], spec=row["spec"], **self.options)
                except RunNeverLaunchedError as error:
                    row.update(
                        status="failed",
                        error=str(error),
                        recovered_at=datetime.now(UTC).isoformat(),
                    )
                except LoginInUseError:
                    self._warn(f"{state_path.stem}: login_in_use; recovery deferred")
                    continue
                except RecordWritePendingError as error:
                    _recovered(row, error.record)
                    row["record_write_pending"] = True
                except LoginSettlementPendingError as error:
                    _recovered(row, error.record)
                    row["login_settlement_pending"] = str(error)
                except Exception as error:  # noqa: BLE001 -- one row must not stop recovery of the others.
                    if isinstance(error, KarnError) and str(error) == "run_in_progress":
                        self._warn(f"{state_path.stem}: run_in_progress; recovery deferred")
                        continue
                    row.update(
                        status="failed",
                        error="recovery_failed:" + _failure_reason(error),
                        recovered_at=datetime.now(UTC).isoformat(),
                    )
                else:
                    _recovered(row, record)
                self._save(state_path, state)
        return states

    def _require_package(self) -> None:
        """A package from another checkout is a configuration error, not a failed entry: it
        escapes before the queue is locked, recovered or launched, so fixing the environment
        and rerunning resumes the same entries."""
        provenance.require_package_from(self.options["bench_root"])

    def _run_locked(self) -> int:
        self._require_package()
        states = self._recover_running_states()
        # --replay-without-state acknowledges one start from entry zero: never a later loss.
        self.replay -= set(states)
        self.unavailable_logins = {}
        self.refused_groups = []
        self.dispatch_blocked = None
        self.drained = False
        active = {}
        deferred = {}
        # The model of each deferred entry, when its worker said, for scoped Cooldowns; for a
        # Launch Group, a tuple with each member's.
        deferred_models = {}
        # The slot each member of a retried Launch Group is to take, by Batch, with the
        # ``group_key`` it was made for: an assignment under every member's own model's
        # Cooldowns and queue order, so a group that can start does. For a single entry, the
        # slots its retry may take when queue order keeps others of its Batch's from it.
        slot_plans = {}
        # The login slots each deferred entry's Batch is restricted to, when it names some.
        deferred_slots = {}
        # How many slots each deferred entry needs at once: k for a Launch Group of k runs.
        deferred_need = {}
        # Entries whose pool freed up, until dispatch reaches them: they keep their place in
        # queue order, so an entry of a later Batch probing meanwhile cannot take the slot.
        retrying = {}
        # Deferred entries whose Batch was edited since they were refused: they are
        # reconsidered at their place in queue order instead of waiting for capacity.
        reconsider = set()
        # What each deferral, and each group's slot assignment, was made for (``group_key``):
        # an edit to the cursor, the entries' specs or the slots makes it stale.
        deferred_keys = {}
        # The deferral each entry was last retried for when the scheduler was about to go idle,
        # so an unchanged refusal is not retried in a loop.
        idle_tried = {}
        count = 0
        interrupted = None
        draining = False
        ledger: list[dict] = []

        def could_take(name, login):
            """Whether the entry deferred under ``name`` could run on ``login``: a slot whose
            Fable-scoped Cooldown keeps a Fable entry off must not hold back other models."""
            if not login or "/" not in login:
                return True
            plugin, slot = login.split("/", 1)
            if deferred_slots.get(name) is not None and slot not in deferred_slots[name]:
                return False
            directory = logins_root(self.options["state_root"]) / plugin / slot
            models = deferred_models.get(name)
            if not isinstance(models, tuple):
                return held_until(directory, model=models) is None
            # A Launch Group could take the slot when any member whose model is known could;
            # a member of unknown model reserves nothing.
            return any(
                held_until(directory, model=model) is None
                for model in models
                if model is not UNKNOWN_MODEL
            )

        def current_key(name):
            """The ``group_key`` of the Batch's next entry as its file reads now, or None."""
            state = states.get(name)
            try:
                batch = load_batch(self.directory / (name + ".toml"))
            except (KarnError, OSError) as error:
                # Dispatch skips a deferred Batch unread, so its invalid edit is reported
                # here, once, as dispatch reports any Batch it cannot read.
                self._warn(
                    _failure_reason(error)
                    if isinstance(error, KarnError)
                    else f"batch_unreadable:{name}.toml"
                )
                return None
            if batch is None or state is None or len(state["runs"]) >= len(batch["runs"]):
                return None
            index = len(state["runs"])
            return group_key(batch, index, launch_group_members(batch, index)), batch

        def refresh_deferrals():
            """Re-read each waiting entry's Batch: an edit applies to runs not yet started, so
            a deferral or slot assignment made for another cursor, other specs or other slots
            is dropped, and a deferred entry is reconsidered at its place in queue order."""
            for name in {*deferred, *retrying, *slot_plans}:
                if name in deferred and deferred[name] is None:
                    continue  # held or orphaned: retried on the timer whatever it reads
                found = current_key(name)
                if found is not None and found[0] == deferred_keys.get(name):
                    continue
                slot_plans.pop(name, None)
                if name in deferred:
                    if found is not None:
                        deferred_slots[name] = slot_names(found[1])
                    reconsider.add(name)

        def queued_before(name, other):
            order = queue_order((name, other), ledger)
            return name != other and order[0] == name

        def live_runs():
            """The ids of every run this host's scheduler has live: its own workers, and
            launched rows whose worker, from an earlier scheduler, is still alive."""
            ids = set(active)
            ids.update(
                row["run_id"]
                for state in states.values()
                for row in state["runs"]
                if row["status"] == "running" and owner_alive(row.get("worker"))
            )
            return ids

        def unpooled_live():
            return any(
                row["status"] == "running"
                and "login" in row
                and row["login"] is None
                and "gpu_slot" not in row
                and "relay_slot" not in row
                and (row["run_id"] in active or owner_alive(row.get("worker")))
                for state in states.values()
                for row in state["runs"]
            )

        def remaining_places():
            """The places ``max_live_runs`` leaves now: unlimited without a cap, none when the
            host configuration cannot be read (dispatch reports it)."""
            try:
                cap = self.live_run_cap()
            except Exception:  # noqa: BLE001 - dispatch reports it; never escape the loop
                return 0
            return math.inf if cap is None else cap - self._host_live_runs(live_runs())

        def retry_claimable(*, retry_dead_workers=False, at_idle=False):
            """Move each deferred entry that could start now to ``retrying``; True if any moved.

            ``at_idle``, just before the scheduler would go idle, retries an entry only once per
            unchanged deferral, so a refusal that would repeat ends the pass instead of looping.
            """
            moved = False
            # One nvidia-smi reading per pass, however many entries wait for a GPU Slot, and one
            # reading of the host's places per scan, however many groups wait for them.
            gpu_claimable = None
            places = None
            for name, plugin in list(deferred.items()):
                plan = None
                if plugin is None:
                    if retry_dead_workers:
                        del deferred[name]
                    continue
                if plugin == "unpooled":
                    claimable = not unpooled_live()
                elif plugin == MODEL_SERVER_POOL:
                    if gpu_claimable is None:
                        gpu_claimable = self._gpu_slot_claimable()
                    claimable = gpu_claimable
                elif plugin in RELAY_POOLS:
                    claimable = self._relay_slot_claimable(plugin)
                else:
                    pool = LoginPool(logins_root(self.options["state_root"]) / plugin, plugin)
                    models = deferred_models.get(name)
                    slots = deferred_slots.get(name)
                    if isinstance(models, tuple):
                        plan = assign_slots(name, pool, plugin, models, slots)
                        if plan is not None and places is None:
                            places = remaining_places()
                        claimable = plan is not None and places >= len(models)
                        if claimable:
                            slot_plans[name] = (deferred_keys.get(name), plan)
                        elif len(enrolled(plugin, slots)) < len(models):
                            # Too few slots to ever start: dispatch it again to be refused.
                            claimable, plan = True, None
                    else:
                        # Admission refuses a slot an entry queued earlier could take, so a
                        # Launch Group keeping one would have this entry tried on every poll.
                        # The other pools cannot: what frees them frees every waiting entry.
                        free = pool.claimable_slots(model=models, slots=slots)
                        left = [
                            slot
                            for slot in free
                            if not queued_first(name, plugin, f"{plugin}/{slot}")
                        ]
                        claimable = bool(left)
                        if claimable and left != free:
                            # Its worker would take the lowest free slot, kept or not.
                            plan = left
                            slot_plans[name] = (deferred_keys.get(name), plan)
                if not claimable:
                    continue
                if at_idle:
                    tried = (deferred_keys.get(name), deferred_models.get(name), plan)
                    if idle_tried.get(name) == tried:
                        continue
                    idle_tried[name] = tried
                retrying[name] = deferred.pop(name)
                reconsider.discard(name)
                moved = True
            return moved

        def enrolled(plugin, slots):
            names = enrolled_slots(logins_root(self.options["state_root"]) / plugin, plugin)
            return [name for name in names if slots is None or name in slots]

        def assign_slots(name, pool, plugin, models, slots):
            """A different claimable slot for each member under its own model, leaving the
            slots an entry queued earlier could take, or None (``match_slots``)."""
            choices = [
                [
                    slot
                    for slot in pool.claimable_slots(
                        model=None if model is UNKNOWN_MODEL else model, slots=slots
                    )
                    if not queued_first(name, plugin, f"{plugin}/{slot}")
                ]
                for model in models
            ]
            return match_slots(choices)

        def save(path, state):
            try:
                self._save(path, state)
            except Exception as error:
                if not draining:
                    raise
                self._warn("queue save failed during shutdown: " + _failure_reason(error))

        def acknowledge(worker, admitted):
            with contextlib.suppress(BrokenPipeError, EOFError, OSError):
                worker.connection.send(admitted)

        def launch(job):
            row, state, state_path = job["row"], job["state"], job["state_path"]
            if not row.get("started_at"):
                row.update(started_at=datetime.now(UTC).isoformat(), worker=job["worker"].owner)
                if "login" in job:
                    row["login"] = job["login"]
                if "gpu_slot" in job:
                    row["gpu_slot"] = job["gpu_slot"]
                if "relay_slot" in job:
                    row["relay_slot"] = job["relay_slot"]
                state["runs"].append(row)
                save(state_path, state)

        def new_row(batch, index):
            return {
                "index": index,
                "run_id": uuid.uuid4().hex,
                "spec": dict(batch["runs"][index]),
                "status": "running",
            }

        def spawn(name, batch, state, state_path, index, key, group=None, plan=None):
            """Start the worker of entry ``index``; it probes for its login before launching.
            ``plan`` narrows a single entry to those of its Batch's slots."""
            row = new_row(batch, index)
            spec = row["spec"]
            build = Path(spec["build_output"])
            if not build.is_absolute():
                build = self.options["bench_root"] / build
            arguments = dict(
                build_output=build,
                construct=spec["construct"],
                benchmark_id=spec["benchmark"],
                budget_seconds=spec.get("budget_seconds", 86400),
                native_telemetry=spec.get("native_telemetry", "auto"),
                run_id=row["run_id"],
                allow_dirty=self.allow_dirty,
                **self.options,
            )
            slots = slot_names(batch)
            if group is not None and group["plan"] is not None:
                # The member's slot from the group's assignment, inside the Batch's slots.
                arguments["login_slots"] = (group["plan"][len(group["jobs"])],)
            elif plan is not None:
                arguments["login_slots"] = tuple(plan)
            elif slots is not None:
                # Only when set, so an executor that predates the key still runs.
                arguments["login_slots"] = slots
            blocked = signal.pthread_sigmask(
                signal.SIG_BLOCK, (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
            )
            try:
                worker = self.worker_factory(self.executor, arguments)
                job = {
                    "worker": worker,
                    "row": row,
                    "state": state,
                    "state_path": state_path,
                    "name": name,
                    "probing": True,
                    "slots": slots,
                    "group": group,
                    "key": key,
                }
                active[row["run_id"]] = job
                if group is not None:
                    group["jobs"].append(job)
            finally:
                signal.pthread_sigmask(signal.SIG_SETMASK, blocked)

        # A Launch Group's members probe one after another, in entry order, each holding its
        # login unanswered until all hold one; then all are admitted, and at launch all start
        # in one step or none does. Its phase is ``selecting``, ``launching``, ``launched``,
        # ``refused`` (its members release their logins and the group waits) or ``aborted``
        # (a member cannot run: every member's row is recorded failed and the Batch goes on).

        def answer(member, admitted):
            """Answer a member waiting on its ``selected`` or ``launch`` request."""
            if member.get("asked"):
                acknowledge(member["worker"], admitted)
                member["asked"] = None

        def refuse_group(group):
            if group["phase"] in ("selecting", "launching"):
                group["phase"] = "refused"
                for member in group["jobs"]:
                    answer(member, False)

        def queued_first(name, plugin, login):
            """Whether an entry queued before ``name``, waiting for ``plugin``, could take
            ``login``: then queue order gives it the slot."""
            return any(
                queued_before(other, name) and pool == plugin and could_take(other, login)
                for other, pool in (*deferred.items(), *retrying.items())
            )

        def fifo_admits(member):
            return not queued_first(member["name"], member["plugin"], member["login"])

        def group_selected(job, value):
            group = job["group"]
            job["login"], job["asked"] = value, "selected"
            if group["phase"] != "selecting" or interrupted is not None:
                refuse_group(group)
                answer(job, False)
                return
            if not value or "/" not in value or "gpu_slot" in job or "relay_slot" in job:
                abort_group(group, "launch_group_requires_login_pool")
                return
            job["plugin"] = value.split("/", 1)[0]
            if any(member.get("plugin") not in (None, job["plugin"]) for member in group["jobs"]):
                abort_group(group, "launch_group_mixed_pools")
                return
            if len(group["jobs"]) < len(group["members"]):
                next_index = group["members"][len(group["jobs"])]
                spawn(
                    group["name"],
                    group["batch"],
                    group["state"],
                    group["state_path"],
                    next_index,
                    group["key"],
                    group,
                )
                return
            admitted = all(fifo_admits(member) for member in group["jobs"])
            if admitted and not self._dispatch_open():
                # A paused group stays pending: it retries once dispatch reopens.
                for member in group["jobs"]:
                    member["held"] = True
                admitted = False
            if not admitted:
                refuse_group(group)
                return
            group["phase"] = "launching"
            for member in group["jobs"]:
                answer(member, True)

        def group_launch(job):
            group = job["group"]
            job["asked"], job["probing"] = "launch", False
            if group["phase"] != "launching" or interrupted is not None:
                refuse_group(group)
                answer(job, False)
                return
            if any(member.get("asked") != "launch" for member in group["jobs"]):
                return
            admitted = self._dispatch_open()
            if admitted:
                now = datetime.now(UTC).isoformat()
                for member in group["jobs"]:
                    member["row"].update(
                        started_at=now,
                        worker=member["worker"].owner,
                        login=member["login"],
                        launch_group_start=group["members"][0],
                    )
                    group["state"]["runs"].append(member["row"])
                # One save: a crash leaves the group recorded whole or not at all.
                save(group["state_path"], group["state"])
                group["phase"] = "launched"
            else:
                for member in group["jobs"]:
                    member["held"] = True
                group["phase"] = "refused"
            for member in group["jobs"]:
                answer(member, admitted)

        def abort_group(group, error, failed=None, result=None):
            """Record every member failed, ``failed`` with its own ``result``; none ran."""
            group["phase"] = "aborted"
            for member in group["jobs"]:
                answer(member, False)
            now = datetime.now(UTC).isoformat()
            for position, index in enumerate(group["members"]):
                member = group["jobs"][position] if position < len(group["jobs"]) else None
                row = member["row"] if member else new_row(group["batch"], index)
                row["launch_group_start"] = group["members"][0]
                if member is not None and member is failed:
                    row.update(started_at=now, worker=member["worker"].owner)
                    row.update(result, finished_at=now)
                else:
                    row.update(status="failed", error=error, finished_at=now)
                group["state"]["runs"].append(row)
            save(group["state_path"], group["state"])
            deferred.pop(group["name"], None)
            slot_plans.pop(group["name"], None)

        def refuse_for_good(group, error, message):
            """Record a group that can never start failed, warn, and fail ``--once``."""
            label = group["batch"]["runs"][group["members"][0]]["launch_group"]
            self._warn(f"{group['name']}: launch_group {label} {message}; recorded failed")
            self.refused_groups.append(f"{error}:{group['name']}:{label}")
            abort_group(group, error)

        def group_refused_for_good(job, value):
            """Whether ``job``'s refusal ends its group for good: the group is already recorded
            failed, or the resource the member was refused for shows it can never start (no
            Login Pool, two pools, or more members than the pool has enrolled slots of the
            Batch's ``slots``). Such a group is recorded failed rather than left waiting."""
            group = job["group"]
            if group is None:
                return False
            if group["phase"] == "aborted":
                return True
            resource = (
                MODEL_SERVER_POOL
                if value == "model_server_busy"
                else RELAY_BUSY_POOLS[value]
                if value in RELAY_BUSY_POOLS
                else job.get("plugin") or value.rsplit(":", 1)[-1]
            )
            if resource not in LOGIN_PLUGINS:
                abort_group(group, "launch_group_requires_login_pool")
                return True
            job["plugin"] = resource
            if any(member.get("plugin") not in (None, resource) for member in group["jobs"]):
                abort_group(group, "launch_group_mixed_pools")
                return True
            found = len(enrolled(resource, job["slots"]))
            if found >= len(group["members"]):
                return False
            refuse_for_good(
                group,
                "launch_group_exceeds_pool",
                f"needs {len(group['members'])} slots of {resource}, {found} enrolled",
            )
            return True

        def spans_cursor(name, batch, index, members):
            """Hold a group an edit stretched over entries already started: launching part of
            it would break the pairing, so its unstarted entries wait for a further edit."""
            label = batch["runs"][members[0]]["launch_group"]
            self._warn(
                f"{name}: launch_group {label} includes entries before entry {index}, which"
                f" already started; entries {index} to {members[-1]} stay pending until the"
                " Batch is edited so that no launch group includes a started entry"
            )
            code = f"launch_group_spans_started_entries:{name}:{label}"
            if code not in self.refused_groups:
                self.refused_groups.append(code)

        def member_models(name, batch, members, key, reported=()):
            """Each member's model: what its worker reported, else what this group's earlier
            deferral knew for the same submission, else its build's Construct Definition, else
            unknown."""
            previous = deferred_models.get(name)
            if deferred_keys.get(name) != key or not isinstance(previous, tuple):
                previous = (UNKNOWN_MODEL,) * len(members)
            models = []
            for position, index in enumerate(members):
                model = reported[position] if position < len(reported) else None
                if model is None and previous[position] is not UNKNOWN_MODEL:
                    model = previous[position]
                if model is None:
                    # A definition naming no model tells nothing about the run's model: unknown.
                    facts = spec_definition_facts(batch["runs"][index], self.options["bench_root"])
                    model = facts[1] if facts is not None and facts[1] else UNKNOWN_MODEL
                models.append(model)
            return tuple(models)

        def hold_for_room(name, batch, members, key):
            """Defer a group that fits ``max_live_runs`` but not the places left now: it keeps
            its place in queue order for the slots it could take while later Batches go on."""
            facts = [
                spec_definition_facts(batch["runs"][i], self.options["bench_root"]) for i in members
            ]
            plugins = {fact[0] if fact is not None else None for fact in facts}
            plugin = plugins.pop() if len(plugins) == 1 else None
            if plugin is None:
                return  # its pool cannot be told before a worker loads it: nothing to reserve
            models = member_models(name, batch, members, key)
            deferred[name] = plugin
            deferred_need[name] = len(members)
            deferred_models[name] = models
            deferred_slots[name] = slot_names(batch)
            deferred_keys[name] = key

        def events():
            nonlocal count, interrupted
            changed = False
            released = False
            for run_id, job in list(active.items()):
                worker = job["worker"]
                terminal = False
                # Once death is observed, all of this worker's messages are available to drain.
                alive = worker.alive()
                while worker.connection.poll():
                    try:
                        kind, value = worker.connection.recv()
                    except EOFError:
                        break
                    changed = True
                    if kind == "warning":
                        self._warn(f"{job['name']}: {value}")
                    elif kind == "released":
                        released = True
                    elif kind == "model":
                        job["model"] = value
                    elif kind == "gpu_slot":
                        job["gpu_slot"] = value
                    elif kind == "relay_pool":
                        job["relay_pool"] = value
                    elif kind == "relay_slot":
                        job["relay_slot"] = value
                    elif kind == "selected" and job["group"] is not None:
                        group_selected(job, value)
                    elif kind == "launch" and job["group"] is not None:
                        group_launch(job)
                    elif kind == "selected":
                        # Queue order is judged on the restrictions the Batches hold now.
                        refresh_deferrals()
                        job["login"] = value
                        if "gpu_slot" in job:
                            plugin = MODEL_SERVER_POOL
                        elif "relay_slot" in job:
                            plugin = job.get("relay_pool", ANTHROPIC_RELAY_POOL)
                        else:
                            plugin = value.split("/", 1)[0] if value else "unpooled"
                        admitted = not queued_first(job["name"], plugin, value)
                        if plugin == "unpooled":
                            admitted = admitted and not unpooled_live()
                        if admitted and interrupted is None and not self._dispatch_open():
                            # A paused entry stays pending: it retries once dispatch reopens.
                            job["held"] = True
                            admitted = False
                        acknowledge(worker, admitted and interrupted is None)
                    elif kind == "launch":
                        admitted = interrupted is None and self._dispatch_open()
                        if admitted:
                            launch(job)
                        elif interrupted is None:
                            job["held"] = True
                        acknowledge(worker, admitted)
                        job["probing"] = False
                    elif kind in ("busy", "unavailable") and group_refused_for_good(job, value):
                        # Recorded failed with its group: it neither waits nor retries.
                        terminal = True
                    elif kind in ("busy", "unavailable"):
                        group = job["group"]
                        if group is not None:
                            # One member cannot hold a login: every member lets go of its own.
                            refuse_group(group)
                        deferred_need[job["name"]] = len(group["members"]) if group else 1
                        # A refusal for a closed dispatch is no pool's fault: retry on the timer.
                        deferred_models[job["name"]] = (
                            member_models(
                                job["name"],
                                group["batch"],
                                group["members"],
                                group["key"],
                                [member.get("model") for member in group["jobs"]],
                            )
                            if group is not None
                            else job.get("model")
                        )
                        deferred_slots[job["name"]] = job.get("slots")
                        deferred_keys[job["name"]] = job["key"]
                        deferred[job["name"]] = (
                            None
                            if job.get("held")
                            else MODEL_SERVER_POOL
                            if value == "model_server_busy"
                            else RELAY_BUSY_POOLS[value]
                            if value in RELAY_BUSY_POOLS
                            # A member refused at launch names no pool: its own login does.
                            else job["plugin"]
                            if job.get("plugin")
                            else value.rsplit(":", 1)[-1]
                        )
                        if kind == "unavailable":
                            self.unavailable_logins[job["name"]] = value
                            self._warn(f"{job['name']}: {value}; entries stay pending")
                        terminal = True
                    elif kind == "interrupt":
                        interrupted = (
                            SystemExit(value) if value is not None else KeyboardInterrupt()
                        )
                        terminal = True
                    elif kind == "result" and (job["group"] or {}).get("phase", "launched") != (
                        "launched"
                    ):
                        # A member failed before its group launched: none of them runs.
                        released = terminal = True
                        if job["group"]["phase"] != "aborted":
                            abort_group(job["group"], "launch_group_member_failed", job, value)
                            count += 1
                    elif kind == "result":
                        released = True
                        launch(job)
                        job["row"].update(value, finished_at=datetime.now(UTC).isoformat())
                        save(job["state_path"], job["state"])
                        self.unavailable_logins.pop(job["name"], None)
                        count += 1
                        terminal = True
                        if value.get("execution_status") == "interrupted":
                            interrupted = KeyboardInterrupt()
                if terminal or not alive:
                    changed = True
                    worker.close()
                    del active[run_id]
                    if not terminal:
                        released = True
                        # A dead worker leaves its launched row for ordinary recovery.
                        if job["row"].get("started_at"):
                            self._warn(f"{job['name']}: worker exited; recovery required")
                        elif (
                            job["group"] is not None
                            and job["group"]["phase"] != "aborted"
                            and interrupted is None
                        ):
                            # An unexplained exit before the launch is the member's failure.
                            abort_group(
                                job["group"],
                                "launch_group_member_failed",
                                job,
                                {"status": "failed", "error": "worker_exited_before_launch"},
                            )
                        elif (job["group"] or {}).get("phase") != "aborted":
                            if job["group"] is not None:
                                refuse_group(job["group"])
                            deferred[job["name"]] = None
            if interrupted is not None:
                # No member may wait for an answer that will never come.
                for job in list(active.values()):
                    if job["group"] is not None:
                        refuse_group(job["group"])
            if released:
                retry_claimable()
            return changed

        def block(reason):
            """Stop admitting runs; live workers finish, and the next pass retries."""
            if self.dispatch_blocked != reason:
                # Logged every pass it persists, unlike other warnings: dispatch is stopped.
                self.dispatch_blocked = reason
                logging.getLogger(__name__).warning(
                    "%s: nothing is dispatched until %s is repaired, or removed (then every"
                    " Batch without state needs --replay-without-state); an unwritable batch"
                    " directory or state/ must be made writable",
                    reason,
                    LEDGER_FILENAME,
                )
            return False

        def save_acknowledgements():
            """Persist --replay-without-state starts; False (and blocked) if the write fails."""
            if not self.unsaved_acknowledgements:
                return True
            for entry in ledger:
                if entry["batch"] in self.unsaved_acknowledgements:
                    entry["acknowledged"] = True
            try:
                self._save_ledger(ledger)
            except OSError as error:
                return block("queue_ledger_unwritable:" + type(error).__name__)
            self.unsaved_acknowledgements.clear()
            return True

        def dispatch():
            nonlocal ledger
            # The ledger is synced even while paused, so a damaged one is never hidden.
            try:
                ledger = self._sync_ledger()
            except (KarnError, OSError) as error:
                return block(
                    str(error)
                    if isinstance(error, KarnError)
                    else "queue_ledger_unwritable:" + type(error).__name__
                )
            if not save_acknowledgements():
                return False
            self.dispatch_blocked = None
            if not self._dispatch_open():
                return False
            # One reading of the host's capacity for the whole pass, before any Batch is
            # looked at, so a full host skips none of them.
            open_, cap, room = self._live_run_capacity(live_runs())
            if not open_:
                return False
            recorded = {entry["batch"] for entry in ledger} | set(states)
            # A file that appeared since the sync is recorded by the next one.
            names = {path.stem for path in self.directory.glob("*.toml")} & recorded | set(states)
            refresh_deferrals()
            rescan = True
            while rescan:
                rescan = False
                for name in queue_order(names, ledger):
                    path = self.directory / (name + ".toml")
                    if path.stem in deferred:
                        if path.stem not in reconsider:
                            continue
                        # Its Batch was edited: it is tried again before any later Batch.
                        del deferred[path.stem]
                        reconsider.discard(path.stem)
                    # Reached in queue order: it starts now, or has nothing to start.
                    retrying.pop(name, None)
                    try:
                        batch = load_batch(path)
                        if batch is None:
                            self._warn("unsupported_legacy_batch:" + path.name)
                            continue
                        state_path = self.directory / "state" / (path.stem + ".json")
                        if path.stem not in states:
                            state = read_state(state_path, path.stem)
                            if state is None:
                                if path.stem not in self.replay:
                                    self._warn(
                                        f"{name}: state/{name}.json is missing; restore it, or"
                                        f" pass --replay-without-state {name} to start from"
                                        " entry zero"
                                    )
                                    continue
                                try:
                                    state = self._start_state(state_path, path.stem)
                                except OSError as error:
                                    return block("queue_state_unwritable:" + type(error).__name__)
                                self.unsaved_acknowledgements.add(name)
                                if not save_acknowledgements():
                                    return False
                            # Usable state, written or restored: the acknowledgement is spent.
                            self.replay.discard(name)
                            states[path.stem] = state
                        state = states[path.stem]
                        if len(state["runs"]) >= len(batch["runs"]):
                            continue
                        if batch.get("not_before") and batch["not_before"] > datetime.now(UTC):
                            continue
                        index = len(state["runs"])
                        members = launch_group_members(batch, index)
                        if members[0] < index:
                            spans_cursor(name, batch, index, members)
                            continue
                        key = group_key(batch, index, members)
                        stored = slot_plans.pop(path.stem, None)
                        plan = stored[1] if stored is not None and stored[0] == key else None
                        group = None
                        if len(members) > 1:
                            group = {
                                "name": path.stem,
                                "batch": batch,
                                "state": state,
                                "state_path": state_path,
                                "members": members,
                                "jobs": [],
                                "phase": "selecting",
                                "plan": plan,
                                "key": key,
                            }
                            if cap is not None and len(members) > cap:
                                refuse_for_good(
                                    group,
                                    "launch_group_exceeds_max_live_runs",
                                    f"needs {len(members)} live runs, max_live_runs is {cap}",
                                )
                                # Rows were recorded: scan again from this Batch's next entry.
                                rescan = True
                                break
                            if room is not None and len(members) > room:
                                hold_for_room(path.stem, batch, members, key)
                                continue
                        spawn(path.stem, batch, state, state_path, index, key, group, plan)
                        return True
                    except KarnError as error:
                        self._warn(str(error))
            return False

        try:
            retry_at = time.monotonic()
            dispatch_needed = True
            while True:
                dispatch_needed = events() or dispatch_needed
                if interrupted is not None:
                    raise interrupted
                if time.monotonic() >= retry_at:
                    self._extend_gpu_cooldowns()
                    retry_claimable(retry_dead_workers=True)
                    dispatch_needed = True
                    retry_at = time.monotonic() + self.slot_poll_seconds
                if dispatch_needed and not any(job["probing"] for job in active.values()):
                    dispatch_needed = False
                    if dispatch():
                        continue
                if not active:
                    # The last refused workers have released their logins and reported their
                    # models: a group that can now start is tried before the pass ends.
                    if retry_claimable(at_idle=True):
                        dispatch_needed = True
                        continue
                    self.drained = read_control(self.directory)["mode"] == "draining"
                    break
                wait(
                    [job["worker"].connection for job in active.values()],
                    timeout=max(0, retry_at - time.monotonic()),
                )
        except BaseException:
            draining = True
            previous = {}
            for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
                try:
                    previous[number] = signal.signal(number, signal.SIG_IGN)
                except ValueError:
                    pass
            try:
                interrupted = interrupted or KeyboardInterrupt()
                for job in active.values():
                    job["worker"].interrupt()
                while active:
                    events()
                    if active:
                        next(iter(active.values()))["worker"].connection.poll(0.01)
            finally:
                for number, handler in previous.items():
                    signal.signal(number, handler)
            raise
        return count

    def serve(self, poll_seconds: float = 30):
        self._require_package()
        with SchedulerLock(self.directory):
            while True:
                self._run_locked()
                if self.drained:
                    self._finish_drain()
                    return
                self._pause(poll_seconds)
