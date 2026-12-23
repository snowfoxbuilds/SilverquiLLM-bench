"""Native scheduler workers compete for real pool locks without running containers."""

from __future__ import annotations

import contextlib
import functools
import json
import multiprocessing
import os
import signal
import subprocess
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from silverquillm.karn.batching import KarnScheduler, read_state, write_control
from silverquillm.karn.cooldowns import add_cooldown, cooldown, end_in_force_after
from silverquillm.karn.definition import KarnError, canonical
from silverquillm.karn.execution import host_max_live_runs
from silverquillm.karn.interruption import terminate_as_interrupt
from silverquillm.karn.login_pool import LoginPool, LoginPoolBusyError
from silverquillm.karn.model_server import (
    GpuReading,
    ModelServerHost,
    claim_gpu_slot,
    claim_relay_slot,
    gpu_slots,
)
from silverquillm.karn.scheduler_worker import SpawnWorker, owner_alive, process_identity
from silverquillm.monitor.containers import run_containers
from silverquillm.queue_state import SchedulerLock

ROOT = Path(__file__).resolve().parents[1]
CLAUDE = "karn-claude-login"
CODEX = "karn-codex-login"
FABLE = "claude-fable-5-2"
# The model every other fixture entry runs: a run always names its model, as runs do.
OPUS = "claude-opus-5-5"
# Entries whose benchmark is "gpu" stand for model-server runs on two GPU Slots, and those
# whose benchmark is "relay" for Anthropic-engine runs on two relay slots.
GPU_SLOTS = ("0", "1")
RELAY_SLOTS = 2


def _no_gpus():
    return GpuReading(None, reason="nvidia_smi_unavailable")


def _publish(path, text):
    """Write a file other processes wait for by its existence, so it never appears empty."""
    temporary = path.with_name(f".{path.name}.pending")
    temporary.write_text(text)
    os.replace(temporary, path)


def _wait_file(path, timeout=15):
    until = time.monotonic() + timeout
    while not path.exists():
        if time.monotonic() > until:
            raise AssertionError(f"timed out waiting for {path}")
        time.sleep(0.01)


def _wait_for_poll(state, mode, timeout=15):
    """Wait until the scheduler has read the containers while they were in ``mode``."""
    until = time.monotonic() + timeout
    polls = state / "containers.polls"
    while not polls.exists() or mode not in polls.read_text().split():
        if time.monotonic() > until:
            raise AssertionError(f"timed out waiting for a poll that read containers {mode}")
        time.sleep(0.01)


def _execute(**kwargs):
    state = kwargs["state_root"]
    name = kwargs["construct"]
    plugin = kwargs["benchmark_id"]
    attempts = state / (name + ".attempts")
    # One entry's attempts run one after another, so rewriting the log whole is safe.
    _publish(attempts, (attempts.read_text() if attempts.exists() else "") + "attempt\n")
    if name == "broken":
        raise KarnError("fixture_prelaunch")
    if name == "die":
        # An unexplained worker exit before the run selects a login.
        os._exit(7)
    with contextlib.ExitStack() as held:
        login = None
        started = None
        if plugin in ("gpu", "gpu-host"):
            configured = GPU_SLOTS if plugin == "gpu" else None
            claim = claim_gpu_slot(gpu_slots(state, configured), _no_gpus)
            held.callback(claim.release)
            kwargs["on_gpu_slot_selected"](claim.slot.value)
            started = f"gpu-{claim.slot.value}"
        elif plugin == "relay":
            claim = claim_relay_slot(state, RELAY_SLOTS)
            held.callback(claim.release)
            kwargs["on_relay_slot_selected"](claim.slot.index)
            started = f"relay-{claim.slot.index}"
        elif plugin == "openai-relay":
            claim = claim_relay_slot(state, RELAY_SLOTS, "openai")
            held.callback(claim.release)
            kwargs["on_relay_pool_selected"]("openai")
            kwargs["on_relay_slot_selected"](claim.slot.index)
            started = f"openai-{claim.slot.index}"
        elif plugin != "unpooled":
            if name.startswith("after-fable"):
                # Let the Fable entry be refused and deferred first.
                _wait_file(state / "fable.attempts")
                time.sleep(0.5)
            pool = LoginPool.of(state, plugin)
            # As the runner does, a refusal names the run's model for the scheduler.
            model = FABLE if name.startswith("fable") else OPUS
            try:
                login = pool.ref(
                    pool.acquire(
                        held,
                        wait=kwargs["login_blocking"],
                        model=model,
                        slots=kwargs.get("login_slots"),
                    )
                )
            except LoginPoolBusyError as error:
                error.model = model
                raise
        try:
            kwargs["on_login_selected"](login)
        except LoginPoolBusyError as error:
            # As the runner does, a refusal of the selected login names the run's model.
            error.model = FABLE if name.startswith("fable") else OPUS
            raise
        if name == "prelaunch":
            (state / "prelaunch.claimed").touch()
            _wait_file(state / "prelaunch.proceed")
        kwargs["on_launch"]()
        assert any(
            row["run_id"] == kwargs["run_id"]
            for path in (kwargs["build_output"] / "state").glob("*.json")
            for row in json.loads(path.read_text())["runs"]
        )
        # A spawned worker must not inherit the scheduler's flock descriptor.
        assert not any(
            os.readlink(fd).endswith(".scheduler.lock")
            for fd in Path("/proc/self/fd").iterdir()
            if fd.exists()
        )
        _publish(state / (name + ".started"), started or login or "unpooled")
        status = "completed"
        try:
            _wait_file(state / (name + ".release"))
        except KeyboardInterrupt:
            status = "interrupted"
        held.close()
        kwargs["on_login_released"]()
        (state / (name + ".released")).touch()
        if name == "first" and status != "interrupted":
            _wait_file(state / "first.grade")
        if name == "failure":
            raise KarnError("fixture_failure")
        (state / (name + ".finished")).touch()
        return SimpleNamespace(
            run_metadata={"execution": {"status": status}},
            candidate=SimpleNamespace(to_dict=dict),
        )


def _complete_after_release(**kwargs):
    _wait_file(kwargs["state_root"] / "complete")
    return SimpleNamespace(
        run_metadata={"execution": {"status": "completed"}},
        candidate=SimpleNamespace(to_dict=dict),
    )


def _scheduler_process(directory, state):
    extra = {"model_server_host": ModelServerHost()} if (state / "unpinned-host").exists() else {}
    if (state / "real-host-config").exists():
        extra["live_run_cap"] = host_max_live_runs
    if (state / "production-host-wiring").exists():
        # The production wiring: the scheduler reads the model-server host from the real file.
        extra["model_server_host"] = None
    runner = make_scheduler(directory, state, slot_poll_seconds=0.1, **extra)
    if (state / "fail-saves").exists():
        save = runner._save

        def fail_completed(path, document):
            if any(row["status"] != "running" for row in document["runs"]):
                raise OSError("fixture_disk_full")
            save(path, document)

        runner._save = fail_completed
    try:
        with terminate_as_interrupt():
            count = runner.run_until_idle()
        _publish(state / "count", str(count))
    except KeyboardInterrupt:
        (state / "interrupted").touch()
    except (KarnError, OSError) as error:
        _publish(state / "error", str(error))


def _cap_from_file(state):
    """The test's max_live_runs: a number in ``max-live-runs``, ``invalid`` for an unreadable
    host configuration, or no file for no cap. Read on every pass, as the host config is."""
    path = state / "max-live-runs"
    if not path.exists():
        return None
    text = path.read_text().strip()
    if text == "invalid":
        raise KarnError("host_config_invalid")
    return int(text)


def _container(run_id, *, running=True):
    """One ``docker container inspect`` row of a run container, as the monitor's tests record it."""
    return {
        "Name": "/sq-run-" + run_id,
        "Config": {"Labels": {"org.silverquillm.run": run_id}},
        "State": {
            "Running": running,
            "StartedAt": "2026-10-07T11:00:30.5Z",
            "FinishedAt": "0001-01-01T00:00:00Z",
        },
        "Mounts": [{"Destination": "/workspace", "Source": f"/runs/{run_id}/workspace"}],
    }


def _proxy(run_id):
    """The run's proxy carries the run label too, and is not a run."""
    return {
        "Name": "/sq-proxy-" + run_id,
        "Config": {"Labels": {"org.silverquillm.run": run_id}},
        "State": {"Running": True},
    }


def _docker_listing(rows, *, calls=None, ps_code=0, inspect=None):
    """A faked ``docker`` runner answering ``ps -q --no-trunc`` with one id per line and
    ``container inspect`` with the JSON rows, whatever the arguments ask for."""

    def docker(arguments):
        if calls is not None:
            calls.append(arguments)
        if isinstance(rows, Exception):
            raise rows
        if arguments[0] == "ps":
            ids = "".join(f"{index:064x}\n" for index in range(len(rows)))
            return SimpleNamespace(stdout=ids.encode(), returncode=ps_code)
        body = json.dumps(rows).encode() if inspect is None else inspect
        return SimpleNamespace(stdout=body, returncode=0)

    return docker


def _container_reader(rows, **options):
    return functools.partial(run_containers, _docker_listing(rows, **options), running_only=True)


def _containers_from_file(state):
    """The test's run containers: a number in ``containers`` for that many running ones (each
    with its proxy), else ``down``, ``timeout`` or no file for none. Every call is logged, and
    the mode each call read is appended to ``containers.polls``."""
    path = state / "containers"
    mode = path.read_text().strip() if path.exists() else "0"
    calls = []
    if mode == "down":
        rows = FileNotFoundError("docker")
    elif mode == "timeout":
        rows = subprocess.TimeoutExpired("docker", 5)
    else:
        ids = [f"{number:032x}" for number in range(int(mode))]
        rows = [row for run_id in ids for row in (_container(run_id), _proxy(run_id))]
    result = _container_reader(rows, calls=calls)()
    log = state / "docker.calls"
    with log.open("a") as handle:
        handle.writelines(" ".join(call) + "\n" for call in calls)
    with (state / "containers.polls").open("a") as handle:
        handle.write(mode + "\n")
    return result


def make_scheduler(directory, state, **extra):
    return KarnScheduler(
        directory,
        bench_root=ROOT,
        results_dir=state / "runs",
        results_repo=state / "records",
        state_root=state,
        replay_without_state=["a", "b"],
        executor=_execute,
        **{
            "model_server_host": ModelServerHost(
                gpu_slots=GPU_SLOTS,
                anthropic_concurrency=RELAY_SLOTS,
                openai_concurrency=RELAY_SLOTS,
            ),
            "gpu_reader": _no_gpus,
            "live_run_cap": functools.partial(_cap_from_file, state),
            "container_reader": functools.partial(_containers_from_file, state),
            **extra,
        },
    )


def _batch(directory, names, plugin=CLAUDE, batch="a", slots=None, groups=None):
    directory.mkdir(exist_ok=True)
    (directory / (batch + ".toml")).write_text(
        'format="karn-v5"\n'
        + (f"slots={json.dumps(slots)}\n" if slots is not None else "")
        + "".join(
            f'[[runs]]\nbuild_output={json.dumps(str(directory))}\nconstruct="{name}"\n'
            f'benchmark="{plugin if isinstance(plugin, str) else plugin[index]}"\n'
            + (f'launch_group="{groups[index]}"\n' if groups and groups[index] else "")
            for index, name in enumerate(names)
        )
    )


def _enroll(state, count, plugin=CLAUDE):
    pool = LoginPool.of(state, plugin)
    filename = ".credentials.json" if plugin == CLAUDE else "auth.json"
    secret = canonical({"format": 1, "revision": "a" * 32, "files": {filename: "e30="}}).decode()
    for number in range(count):
        profile = pool.named_slot(f"slot-{number}")
        profile.set_secret("login." + profile.name, secret)
    return pool


@contextlib.contextmanager
def _running(directory, state):
    process = multiprocessing.get_context("spawn").Process(
        target=_scheduler_process, args=(directory, state)
    )
    process.start()
    try:
        yield process
    except BaseException:
        _stop(process, grace=0.5)
        raise
    # The body waited for the scheduler's terminal marker, so it is already exiting. SIGTERM
    # now would land after terminate_as_interrupt is uninstalled and kill it outright.
    _stop(process, grace=20)
    assert process.exitcode == 0
    process.close()


def _stop(process, *, grace):
    process.join(grace)
    if process.is_alive():
        os.kill(process.pid, signal.SIGTERM)
        process.join(20)
    if process.is_alive():
        process.kill()
        process.join()
        pytest.fail("scheduler did not drain its workers")


def test_native_workers_fill_slots_and_refill_before_grading_finishes(tmp_path):
    directory, state = tmp_path / "batches", tmp_path / "state"
    _enroll(state, 2)
    _batch(directory, ["first", "second", "third"])
    with _running(directory, state) as process:
        _wait_file(state / "first.started")
        _wait_file(state / "second.started")
        assert not (state / "third.started").exists()
        rows = read_state(directory / "state/a.json", "a")["runs"]
        assert [row["status"] for row in rows] == ["running", "running"]
        assert (state / "first.started").read_text() != (state / "second.started").read_text()
        (state / "first.release").touch()
        _wait_file(state / "third.started")
        assert not (state / "first.finished").exists()
        for marker in ("first.grade", "second.release", "third.release"):
            (state / marker).touch()
        _wait_file(state / "count")
        assert (state / "count").read_text() == "3"
        process.join(10)
    assert [row["status"] for row in read_state(directory / "state/a.json", "a")["runs"]] == [
        "done"
    ] * 3
    with SchedulerLock(directory):
        pass


def test_busy_entry_does_not_repeat_preflight_until_release(tmp_path):
    directory, state = tmp_path / "batches", tmp_path / "state"
    _enroll(state, 1)
    _batch(directory, ["first", "second"])
    with _running(directory, state):
        _wait_file(state / "first.started")
        _wait_file(state / "second.attempts")
        time.sleep(0.6)
        assert (state / "second.attempts").read_text().splitlines() == ["attempt"]
        (state / "first.release").touch()
        _wait_file(state / "second.started", timeout=3)
        assert not (state / "first.finished").exists()
        (state / "second.release").touch()
        (state / "first.grade").touch()
        _wait_file(state / "count")
    assert len((state / "second.attempts").read_text().splitlines()) == 2


@pytest.mark.parametrize("blocked", ["external", "cooldown", "empty"])
def test_capacity_poll_detects_external_changes_without_preflight_churn(tmp_path, blocked):
    directory, state = tmp_path / "batches", tmp_path / "state"
    _enroll(state, 1, CODEX)
    _batch(directory, ["waiting"])
    _batch(directory, ["keeper", "next-keeper"], CODEX, batch="b")
    with contextlib.ExitStack() as held:
        if blocked != "empty":
            pool = _enroll(state, 1)
            if blocked == "external":
                pool.acquire(held, wait=False)
            else:
                now = datetime.now(UTC)
                window = cooldown(now, now + timedelta(hours=1), now=now)
                add_cooldown(pool.root / "slot-0", window, now=now)
        with _running(directory, state):
            _wait_file(state / "keeper.started")
            time.sleep(0.6)
            assert (state / "waiting.attempts").read_text().splitlines() == ["attempt"]
            (state / "keeper.release").touch()
            _wait_file(state / "next-keeper.started")
            assert (state / "waiting.attempts").read_text().splitlines() == ["attempt"]
            if blocked == "external":
                held.close()
            elif blocked == "empty":
                _enroll(state, 1)
            else:
                now = datetime.now(UTC)
                end_in_force_after(pool.root / "slot-0", timedelta(seconds=2), now=now)
            _wait_file(state / "waiting.started", timeout=4)
            assert not (state / "next-keeper.finished").exists()
            (state / "waiting.release").touch()
            (state / "next-keeper.release").touch()
            _wait_file(state / "count")
    assert len((state / "waiting.attempts").read_text().splitlines()) == 2


def test_a_fable_only_cooldown_defers_only_the_fable_entry(tmp_path):
    directory, state = tmp_path / "batches", tmp_path / "state"
    pool = _enroll(state, 1)
    now = datetime.now(UTC)
    window = cooldown(now, now + timedelta(hours=1), now=now, scope="fable")
    add_cooldown(pool.root / "slot-0", window, now=now)
    _batch(directory, ["fable"])
    _batch(directory, ["after-fable"], batch="b")
    with _running(directory, state):
        # The later Batch's other model takes the slot the earlier Fable entry cannot.
        _wait_file(state / "after-fable.started")
        (state / "after-fable.release").touch()
        _wait_file(state / "count")
    assert (state / "count").read_text() == "1"
    assert not (state / "fable.started").exists()
    # Releasing the slot never retried the Fable entry: the Cooldown still keeps it off.
    assert (state / "fable.attempts").read_text().splitlines() == ["attempt"]


def test_shutdown_drains_every_owned_run_and_releases_all_locks(tmp_path):
    directory, state = tmp_path / "batches", tmp_path / "state"
    pool = _enroll(state, 2)
    _batch(directory, ["one", "two", "three"])
    with _running(directory, state) as process:
        _wait_file(state / "one.started")
        _wait_file(state / "two.started")
        os.kill(process.pid, signal.SIGTERM)
        _wait_file(state / "interrupted")
        process.join(10)
    rows = read_state(directory / "state/a.json", "a")["runs"]
    assert len(rows) == 2
    assert all(row["execution_status"] == "interrupted" for row in rows)
    with SchedulerLock(directory), contextlib.ExitStack() as held:
        assert pool.acquire(held, wait=False).name != pool.acquire(held, wait=False).name


def test_recovery_visits_every_running_row_and_defers_live_owners(tmp_path):
    directory, state = tmp_path / "batches", tmp_path / "state"
    _batch(directory, [])
    (directory / "state").mkdir()
    rows = [{"index": i, "run_id": f"run-{i}", "spec": {}, "status": "running"} for i in range(4)]
    rows[1]["worker"] = process_identity(os.getpid())
    path = directory / "state/a.json"
    path.write_text(json.dumps({"schema_version": 2, "batch": "a", "runs": rows}))
    visited = []

    def recover(**kwargs):
        visited.append(kwargs["run_id"])
        if kwargs["run_id"] == "run-2":
            raise KarnError("run_in_progress")
        return SimpleNamespace(
            run_id=kwargs["run_id"],
            run_metadata={"execution": {"status": "completed"}},
            candidate=SimpleNamespace(to_dict=dict),
        )

    assert make_scheduler(directory, state, recoverer=recover).run_until_idle() == 0
    assert visited == ["run-0", "run-2", "run-3"]
    assert [row["status"] for row in read_state(path, "a")["runs"]] == [
        "done",
        "running",
        "running",
        "done",
    ]


@pytest.mark.parametrize("busy", [False, True])
def test_busy_or_unavailable_provider_does_not_block_another_batch(tmp_path, busy):
    directory, state = tmp_path / "batches", tmp_path / "state"
    _enroll(state, 1, CODEX)
    _batch(directory, ["claude"])
    _batch(directory, ["codex"], CODEX, batch="b")
    with contextlib.ExitStack() as held:
        if busy:
            _enroll(state, 1).acquire(held, wait=False)
        (state / "codex.release").touch()
        with _running(directory, state):
            _wait_file(state / "count")
        assert (state / "count").read_text() == "1"
        assert not (state / "claude.started").exists()
        assert read_state(directory / "state/a.json", "a")["runs"] == []
        assert read_state(directory / "state/b.json", "b")["runs"][0]["status"] == "done"


def test_failed_worker_does_not_drop_following_entries(tmp_path):
    directory, state = tmp_path / "batches", tmp_path / "state"
    _enroll(state, 1)
    _batch(directory, ["failure", "next"])
    for name in ("failure", "next"):
        (state / (name + ".release")).touch()
    with _running(directory, state):
        _wait_file(state / "count")
    rows = read_state(directory / "state/a.json", "a")["runs"]
    assert [row["status"] for row in rows] == ["failed", "done"]
    assert rows[0]["error"] == "fixture_failure"


def test_unpooled_entries_remain_serial(tmp_path):
    directory, state = tmp_path / "batches", tmp_path / "state"
    state.mkdir()
    _batch(directory, ["one", "two"], "unpooled")
    with _running(directory, state):
        _wait_file(state / "one.started")
        _wait_file(state / "two.attempts")
        time.sleep(0.6)
        assert not (state / "two.started").exists()
        assert (state / "two.attempts").read_text().splitlines() == ["attempt"]
        (state / "one.release").touch()
        _wait_file(state / "two.started")
        assert (state / "one.finished").exists()
        (state / "two.release").touch()
        _wait_file(state / "count")


def test_model_server_entries_fill_each_gpu_slot_and_wait_for_one_to_free(tmp_path):
    directory, state = tmp_path / "batches", tmp_path / "state"
    state.mkdir()
    _batch(directory, ["one", "two", "three"], "gpu")
    with _running(directory, state):
        _wait_file(state / "one.started")
        _wait_file(state / "two.started")
        slots = {(state / name).read_text() for name in ("one.started", "two.started")}
        assert slots == {"gpu-0", "gpu-1"}
        _wait_file(state / "three.attempts")
        time.sleep(0.6)
        assert not (state / "three.started").exists()
        freed = (state / "one.started").read_text()
        (state / "one.release").touch()
        _wait_file(state / "three.started")
        assert (state / "three.started").read_text() == freed
        for marker in ("one.grade", "two.release", "three.release"):
            (state / marker).touch()
        _wait_file(state / "count")
    rows = read_state(directory / "state/a.json", "a")["runs"]
    assert [row["status"] for row in rows] == ["done"] * 3
    assert all(row["login"] is None and "gpu_slot" in row for row in rows)


def test_a_host_without_gpu_slots_admits_one_model_server_run_at_a_time(tmp_path):
    directory, state = tmp_path / "batches", tmp_path / "state"
    state.mkdir()
    (state / "unpinned-host").touch()
    _batch(directory, ["one", "two"], "gpu-host")
    with _running(directory, state):
        _wait_file(state / "one.started")
        assert (state / "one.started").read_text() == "gpu-None"
        _wait_file(state / "two.attempts")
        time.sleep(0.6)
        assert not (state / "two.started").exists()
        (state / "one.release").touch()
        _wait_file(state / "two.started")
        for marker in ("one.grade", "two.release"):
            (state / marker).touch()
        _wait_file(state / "count")
    rows = read_state(directory / "state/a.json", "a")["runs"]
    assert [row["status"] for row in rows] == ["done"] * 2
    assert all(row["gpu_slot"] is None for row in rows)


def test_an_unreadable_gpu_slot_lock_defers_entries_without_stopping_the_scheduler(tmp_path):
    directory, state = tmp_path / "batches", tmp_path / "state"
    state.mkdir()
    for slot in gpu_slots(state, GPU_SLOTS):
        slot.lock_path.touch()
    gpu_slots(state, GPU_SLOTS)[0].lock_path.chmod(0)
    _batch(directory, ["one", "two"], "gpu")
    try:
        with _running(directory, state):
            _wait_file(state / "one.started")
            assert (state / "one.started").read_text() == "gpu-1"
            _wait_file(state / "two.attempts")
            time.sleep(0.6)
            assert not (state / "two.started").exists()
            (state / "one.release").touch()
            _wait_file(state / "two.started")
            assert (state / "two.started").read_text() == "gpu-1"
            for marker in ("one.grade", "two.release"):
                (state / marker).touch()
            _wait_file(state / "count")
    finally:
        gpu_slots(state, GPU_SLOTS)[0].lock_path.chmod(0o600)


def test_a_gpu_slot_cooldown_defers_entries_and_lifting_it_lets_them_start(tmp_path):
    from datetime import UTC, datetime, timedelta

    from silverquillm.karn.cooldowns import add_cooldown, clear_schedule, cooldown
    from silverquillm.karn.model_server import writable_gpu_schedule_dir

    directory, state = tmp_path / "batches", tmp_path / "state"
    state.mkdir()
    now = datetime.now(UTC)
    held = writable_gpu_schedule_dir(state, "0")
    add_cooldown(held, cooldown(now, now + timedelta(hours=1), now=now), now=now)
    _batch(directory, ["one", "two"], "gpu")
    with _running(directory, state):
        _wait_file(state / "one.started")
        assert (state / "one.started").read_text() == "gpu-1"
        _wait_file(state / "two.attempts")
        time.sleep(0.6)
        assert not (state / "two.started").exists()
        assert not (state / "error").exists()
        clear_schedule(held, now=datetime.now(UTC))
        _wait_file(state / "two.started")
        assert (state / "two.started").read_text() == "gpu-0"
        for marker in ("one.release", "two.release"):
            (state / marker).touch()
        _wait_file(state / "count")
    rows = read_state(directory / "state/a.json", "a")["runs"]
    assert [row["status"] for row in rows] == ["done"] * 2


def test_model_server_and_other_login_less_entries_never_wait_for_each_other(tmp_path):
    directory, state = tmp_path / "batches", tmp_path / "state"
    state.mkdir()
    _batch(directory, ["served"], "gpu")
    _batch(directory, ["plain", "later"], "unpooled", batch="b")
    with _running(directory, state):
        _wait_file(state / "served.started")
        _wait_file(state / "plain.started")
        _wait_file(state / "later.attempts")
        time.sleep(0.6)
        assert not (state / "later.started").exists()
        for marker in ("served.release", "plain.release"):
            (state / marker).touch()
        _wait_file(state / "later.started")
        (state / "later.release").touch()
        _wait_file(state / "count")


def test_idle_active_worker_scans_batches_only_on_events_or_timer(tmp_path, monkeypatch):
    import threading

    from silverquillm.karn import batching
    from tests.scheduler_fixtures import ThreadWorker

    directory, state = tmp_path / "batches", tmp_path / "state"
    state.mkdir()
    _batch(directory, ["one"], "unpooled")
    launched = threading.Event()
    scans = []
    load_batch = batching.load_batch

    def counted_load(path):
        scans.append(time.monotonic())
        return load_batch(path)

    def execute(**kwargs):
        kwargs["on_login_selected"](None)
        kwargs["on_launch"]()
        launched.set()
        time.sleep(0.5)
        return SimpleNamespace(
            run_metadata={"execution": {"status": "completed"}},
            candidate=SimpleNamespace(to_dict=dict),
        )

    monkeypatch.setattr(batching, "load_batch", counted_load)
    scheduler = make_scheduler(directory, state, worker_factory=ThreadWorker, slot_poll_seconds=2)
    scheduler.executor = execute
    assert scheduler.run_until_idle() == 1
    assert launched.is_set()
    assert len(scans) <= 5


def test_dead_worker_does_not_stall_refilling_while_another_run_continues(tmp_path):
    directory, state = tmp_path / "batches", tmp_path / "state"
    _enroll(state, 2)
    _batch(directory, ["one", "two", "three"])
    with _running(directory, state):
        _wait_file(state / "one.started")
        _wait_file(state / "two.started")
        first = read_state(directory / "state/a.json", "a")["runs"][0]
        os.kill(first["worker"]["pid"], signal.SIGKILL)
        _wait_file(state / "three.started")
        assert not (state / "two.finished").exists()
        (state / "two.release").touch()
        (state / "three.release").touch()
        _wait_file(state / "count")
    rows = read_state(directory / "state/a.json", "a")["runs"]
    assert [row["status"] for row in rows] == ["running", "done", "done"]


@pytest.mark.parametrize("poll_seconds", [0.1, 2.0])
def test_prelaunch_worker_death_retries_only_on_slot_poll(tmp_path, poll_seconds):
    from tests.scheduler_fixtures import ThreadWorker

    directory, state = tmp_path / "batches", tmp_path / "state"
    state.mkdir()
    _batch(directory, ["crash"])
    _batch(directory, ["keeper"], "unpooled", batch="b")
    attempts = []

    class DeadWorker:
        owner = None

        def __init__(self):
            self.connection, child = multiprocessing.Pipe()
            child.close()

        def alive(self):
            return False

        def close(self):
            self.connection.close()

    def worker_factory(executor, arguments):
        if arguments["construct"] == "crash":
            attempts.append(time.monotonic())
            assert len(attempts) < 100, "prelaunch failures are spinning without a poll delay"
            return DeadWorker()
        return ThreadWorker(executor, arguments)

    def execute(**kwargs):
        kwargs["on_login_selected"](None)
        kwargs["on_launch"]()
        time.sleep(0.05)
        kwargs["on_login_released"]()
        time.sleep(0.3)
        return SimpleNamespace(
            run_metadata={"execution": {"status": "completed"}},
            candidate=SimpleNamespace(to_dict=dict),
        )

    scheduler = make_scheduler(
        directory, state, worker_factory=worker_factory, slot_poll_seconds=poll_seconds
    )
    scheduler.executor = execute
    started = time.monotonic()
    assert scheduler.run_until_idle() == 1
    elapsed = time.monotonic() - started
    assert len(attempts) <= int(elapsed / poll_seconds) + 1
    if poll_seconds == 0.1:
        assert len(attempts) > 1
    else:
        assert len(attempts) == 1
    assert read_state(directory / "state/a.json", "a")["runs"] == []


@pytest.mark.parametrize("spawn", [False, True])
def test_result_sent_between_empty_poll_and_worker_exit_is_retained(tmp_path, spawn):
    from tests.scheduler_fixtures import ThreadWorker

    directory, state = tmp_path / "batches", tmp_path / "state"
    state.mkdir()
    _batch(directory, ["one"])

    def worker_factory(executor, arguments):
        worker = (SpawnWorker if spawn else ThreadWorker)(executor, arguments)
        connection = worker.connection

        class CompleteAfterEmptyPoll:
            completed = False

            def __getattr__(self, name):
                return getattr(connection, name)

            def poll(self, *args):
                ready = connection.poll(*args)
                if not self.completed:
                    assert not ready
                    self.completed = True
                    (state / "complete").touch()
                    deadline = time.monotonic() + 10
                    while worker.alive():
                        assert time.monotonic() < deadline
                        time.sleep(0.01)
                return ready

        worker.connection = CompleteAfterEmptyPoll()
        return worker

    scheduler = make_scheduler(directory, state, worker_factory=worker_factory)
    scheduler.executor = _complete_after_release
    assert scheduler.run_until_idle() == 1
    assert read_state(directory / "state/a.json", "a")["runs"][0]["status"] == "done"
    assert not scheduler.warnings


def test_restart_fills_a_free_slot_beside_an_external_live_worker(tmp_path):
    directory, state = tmp_path / "batches", tmp_path / "state"
    _enroll(state, 2)
    _batch(directory, ["one", "two"])
    (directory / "state").mkdir()
    path = directory / "state/a.json"
    worker = SpawnWorker(
        _execute,
        {
            "state_root": state,
            "build_output": directory,
            "construct": "one",
            "benchmark_id": CLAUDE,
            "run_id": "external",
        },
    )
    try:
        assert worker.connection.poll(10)
        assert worker.connection.recv()[0] == "selected"
        worker.connection.send(True)
        assert worker.connection.poll(10)
        assert worker.connection.recv()[0] == "launch"
        path.write_text(
            json.dumps(
                {
                    "schema_version": 2,
                    "batch": "a",
                    "runs": [
                        {
                            "index": 0,
                            "run_id": "external",
                            "spec": {},
                            "status": "running",
                            "worker": worker.owner,
                        }
                    ],
                }
            )
        )
        worker.connection.send(True)
        _wait_file(state / "one.started")
        with _running(directory, state):
            _wait_file(state / "two.started")
            assert not (state / "one.finished").exists()
            (state / "two.release").touch()
            _wait_file(state / "count")
        assert [row["status"] for row in read_state(path, "a")["runs"]] == ["running", "done"]
    finally:
        (state / "one.release").touch()
        _wait_file(state / "one.finished")
        worker.close()


def test_zombie_owner_is_not_live():
    pid = os.fork()
    if pid == 0:
        time.sleep(0.1)
        os._exit(0)
    try:
        identity = process_identity(pid)
        until = time.monotonic() + 5
        while process_identity(pid)["birth"] is not None:
            assert time.monotonic() < until
            time.sleep(0.01)
        assert not owner_alive(identity)
    finally:
        os.waitpid(pid, 0)


def test_queue_save_failure_still_drains_and_reaps_every_owned_worker(tmp_path):
    directory, state = tmp_path / "batches", tmp_path / "state"
    pool = _enroll(state, 2)
    _batch(directory, ["one", "two", "three"])
    (state / "fail-saves").touch()
    with _running(directory, state):
        _wait_file(state / "one.started")
        _wait_file(state / "two.started")
        (state / "one.release").touch()
        _wait_file(state / "error")
        assert (state / "error").read_text() == "fixture_disk_full"
        assert (state / "two.finished").exists()
        assert not (state / "three.started").exists()
    rows = read_state(directory / "state/a.json", "a")["runs"]
    assert all(not Path(f"/proc/{row['worker']['pid']}").exists() for row in rows)
    with SchedulerLock(directory), contextlib.ExitStack() as held:
        assert pool.acquire(held, wait=False).name != pool.acquire(held, wait=False).name


def test_shutdown_after_slot_claim_before_launch_keeps_entry_pending(tmp_path):
    directory, state = tmp_path / "batches", tmp_path / "state"
    pool = _enroll(state, 1)
    _batch(directory, ["prelaunch", "next"])
    with _running(directory, state) as process:
        _wait_file(state / "prelaunch.claimed")
        os.kill(process.pid, signal.SIGTERM)
        _wait_file(state / "interrupted")
    assert read_state(directory / "state/a.json", "a")["runs"] == []
    assert not (state / "next.started").exists()
    with SchedulerLock(directory), contextlib.ExitStack() as held:
        assert pool.acquire(held, wait=False).name == "slot-0"


def test_live_unpooled_owner_in_later_batch_blocks_until_it_exits(tmp_path):
    directory, state = tmp_path / "batches", tmp_path / "state"
    _enroll(state, 1)
    _batch(directory, ["two"], "unpooled")
    _batch(directory, ["one", "holder"], ["unpooled", CLAUDE], batch="b")
    (directory / "state").mkdir()
    path = directory / "state/b.json"
    worker = SpawnWorker(
        _execute,
        {
            "state_root": state,
            "build_output": directory,
            "construct": "one",
            "benchmark_id": "unpooled",
            "run_id": "external",
        },
    )
    closed = False
    try:
        assert worker.connection.poll(10)
        assert worker.connection.recv() == ("selected", None)
        worker.connection.send(True)
        assert worker.connection.poll(10)
        assert worker.connection.recv()[0] == "launch"
        path.write_text(
            json.dumps(
                {
                    "schema_version": 2,
                    "batch": "b",
                    "runs": [
                        {
                            "index": 0,
                            "run_id": "external",
                            "spec": {},
                            "status": "running",
                            "worker": worker.owner,
                            "login": None,
                        },
                    ],
                }
            )
        )
        worker.connection.send(True)
        _wait_file(state / "one.started")
        with _running(directory, state):
            _wait_file(state / "holder.started")
            assert not (state / "two.started").exists()
            (state / "one.release").touch()
            _wait_file(state / "one.finished")
            worker.close()
            closed = True
            _wait_file(state / "two.started")
            assert not (state / "holder.finished").exists()
            (state / "two.release").touch()
            (state / "holder.release").touch()
            _wait_file(state / "count")
    finally:
        if not closed:
            (state / "one.release").touch()
            _wait_file(state / "one.finished")
            worker.close()


def test_anthropic_entries_fill_each_relay_slot_beside_an_unpooled_run(tmp_path):
    directory, state = tmp_path / "batches", tmp_path / "state"
    state.mkdir()
    # Live relay runs never count as the host's one unpooled run.
    _batch(directory, ["one", "two", "solo", "three"], ["relay", "relay", "unpooled", "relay"])
    with _running(directory, state):
        for name in ("one", "two", "solo"):
            _wait_file(state / (name + ".started"))
        slots = {(state / name).read_text() for name in ("one.started", "two.started")}
        assert slots == {"relay-0", "relay-1"}
        # The third waits for a relay slot.
        _wait_file(state / "three.attempts")
        time.sleep(0.6)
        assert not (state / "three.started").exists()
        freed = (state / "one.started").read_text()
        (state / "one.release").touch()
        _wait_file(state / "three.started")
        assert (state / "three.started").read_text() == freed
        for marker in ("one.grade", "two.release", "three.release", "solo.release"):
            (state / marker).touch()
        _wait_file(state / "count")
    rows = read_state(directory / "state/a.json", "a")["runs"]
    assert [row["status"] for row in rows] == ["done"] * 4
    relay = [row for row in rows if "relay_slot" in row]
    assert sorted(row["relay_slot"] for row in relay) == [0, 0, 1]
    assert all(row["login"] is None and "gpu_slot" not in row for row in relay)


def test_openai_entries_wait_only_for_openai_relay_slots(tmp_path):
    directory, state = tmp_path / "batches", tmp_path / "state"
    state.mkdir()
    # Each engine has its own relay slots: full Anthropic slots never hold an OpenAI entry.
    names = ["one", "two", "three", "four", "five"]
    plugins = ["relay", "relay", "openai-relay", "openai-relay", "openai-relay"]
    _batch(directory, names, plugins)
    with _running(directory, state):
        for name in ("one", "two", "three", "four"):
            _wait_file(state / (name + ".started"))
        started = {(state / (name + ".started")).read_text() for name in ("three", "four")}
        assert started == {"openai-0", "openai-1"}
        _wait_file(state / "five.attempts")
        time.sleep(0.6)
        assert not (state / "five.started").exists()
        # A freed Anthropic slot is no OpenAI slot.
        (state / "one.release").touch()
        _wait_file(state / "one.finished")
        time.sleep(0.6)
        assert not (state / "five.started").exists()
        freed = (state / "three.started").read_text()
        (state / "three.release").touch()
        _wait_file(state / "five.started")
        assert (state / "five.started").read_text() == freed
        for marker in ("two.release", "four.release", "five.release"):
            (state / marker).touch()
        _wait_file(state / "count")
    rows = read_state(directory / "state/a.json", "a")["runs"]
    assert [row["status"] for row in rows] == ["done"] * 5


def test_max_live_runs_holds_every_batch_until_a_live_run_finishes(tmp_path):
    directory, state = tmp_path / "batches", tmp_path / "state"
    _enroll(state, 2)
    _enroll(state, 1, CODEX)
    _publish(state / "max-live-runs", "1")
    _batch(directory, ["one", "two"])
    _batch(directory, ["other"], CODEX, batch="b")
    with _running(directory, state):
        _wait_file(state / "one.started")
        time.sleep(0.6)
        # Free slots in both pools, but no later entry or Batch is even tried.
        assert not (state / "two.attempts").exists()
        assert not (state / "other.attempts").exists()
        (state / "one.release").touch()
        _wait_file(state / "two.started")
        time.sleep(0.6)
        assert not (state / "other.attempts").exists()
        (state / "two.release").touch()
        _wait_file(state / "other.started")
        (state / "other.release").touch()
        _wait_file(state / "count")
    assert (state / "count").read_text() == "3"


def test_running_containers_beyond_the_schedulers_own_runs_hold_every_batch(tmp_path):
    directory, state = tmp_path / "batches", tmp_path / "state"
    _enroll(state, 2)
    _publish(state / "max-live-runs", "2")
    _batch(directory, ["one"])
    with _running(directory, state):
        _wait_file(state / "one.started")
        # A login is free and the scheduler's own set is one, but two containers run besides:
        # direct runs, runs whose worker died, or another scheduler's.
        _publish(state / "containers", "2")
        _batch(directory, ["two"], batch="b")
        time.sleep(0.6)
        assert not (state / "two.attempts").exists()
        # One external container leaves the host exactly at the cap of two live runs.
        _publish(state / "containers", "1")
        _wait_for_poll(state, "1")
        time.sleep(0.6)
        assert not (state / "two.attempts").exists()
        assert not (state / "two.started").exists()
        _publish(state / "containers", "0")
        _wait_file(state / "two.started")
        # The first run was held the whole time, never failed or finished to make room.
        assert not (state / "one.released").exists()
        assert [row["status"] for row in read_state(directory / "state/a.json", "a")["runs"]] == [
            "running"
        ]
        (state / "one.release").touch()
        (state / "two.release").touch()
        _wait_file(state / "count")
    assert (state / "count").read_text() == "2"
    for batch in ("a", "b"):
        rows = read_state(directory / f"state/{batch}.json", batch)["runs"]
        assert [(row["status"], row.get("error")) for row in rows] == [("done", None)]
    assert (
        "ps -q --no-trunc --filter label=org.silverquillm.run"
        in (state / "docker.calls").read_text()
    )


def test_the_cap_alone_never_asks_docker(tmp_path):
    directory, state = tmp_path / "batches", tmp_path / "state"
    _enroll(state, 2)
    _publish(state / "containers", "9")
    _batch(directory, ["one", "two"])
    with _running(directory, state):
        _wait_file(state / "one.started")
        _wait_file(state / "two.started")
        (state / "one.release").touch()
        (state / "two.release").touch()
        _wait_file(state / "count")
    assert not (state / "docker.calls").exists()


@pytest.mark.parametrize(
    ("containers", "own", "cap", "under"),
    [
        (3, 1, 4, False),
        (3, 1, 5, True),
        (1, 3, 4, False),
        (1, 3, 5, True),
        (2, 2, 2, False),
        (0, 0, 1, True),
    ],
)
def test_the_cap_counts_the_schedulers_runs_and_the_containers_apart(
    tmp_path, containers, own, cap, under
):
    # The containers' ids and the scheduler's own never coincide here, so the two add up.
    rows = [_container(f"{number:032x}") for number in range(containers)]
    rows.append(_container("f" * 32, running=False))
    rows.append(_proxy("a" * 32))
    scheduler = make_scheduler(
        tmp_path / "batches",
        tmp_path / "state",
        live_run_cap=lambda: cap,
        container_reader=_container_reader(rows),
    )
    assert scheduler._under_live_run_cap({f"own-{number}" for number in range(own)}) is under


@pytest.mark.parametrize(
    ("own", "containers", "cap", "under"),
    [
        # An own run that also has its container is one run.
        ({"a" * 32}, ["a" * 32], 2, True),
        ({"a" * 32}, ["a" * 32], 1, False),
        ({"a" * 32, "b" * 32}, ["a" * 32, "b" * 32], 3, True),
        ({"a" * 32, "b" * 32}, ["a" * 32, "b" * 32], 2, False),
        # An own run still staging has no container and counts beside an external one.
        ({"a" * 32}, ["b" * 32], 2, False),
        ({"a" * 32}, ["b" * 32], 3, True),
        # Own runs, some with a container, plus an external one.
        ({"a" * 32, "b" * 32}, ["b" * 32, "c" * 32], 3, False),
        ({"a" * 32, "b" * 32}, ["b" * 32, "c" * 32], 4, True),
    ],
)
def test_the_cap_counts_each_live_run_once_by_run_id(tmp_path, own, containers, cap, under):
    rows = [row for run_id in containers for row in (_container(run_id), _proxy(run_id))]
    scheduler = make_scheduler(
        tmp_path / "batches",
        tmp_path / "state",
        live_run_cap=lambda: cap,
        container_reader=_container_reader(rows),
    )
    assert scheduler._under_live_run_cap(own) is under


def test_an_external_run_is_not_hidden_by_an_own_run_that_has_no_container(tmp_path):
    # Cap 2: the scheduler's run is staging (no container) beside one external run's container,
    # so two runs are live and a third must wait.
    directory, state = tmp_path / "batches", tmp_path / "state"
    _enroll(state, 3)
    _publish(state / "max-live-runs", "2")
    _publish(state / "containers", "1")
    _batch(directory, ["one", "two"])
    with _running(directory, state):
        _wait_file(state / "one.started")
        time.sleep(0.6)
        assert not (state / "two.attempts").exists()
        _publish(state / "containers", "0")
        _wait_file(state / "two.started")
        (state / "one.release").touch()
        (state / "two.release").touch()
        _wait_file(state / "count")
    assert (state / "count").read_text() == "2"


@pytest.mark.parametrize(
    "listing",
    [
        {"rows": FileNotFoundError("docker")},
        {"rows": subprocess.TimeoutExpired("docker", 5)},
        {"rows": [], "ps_code": 1},
        {"rows": [_container("a" * 32)], "inspect": b"not json"},
        {"rows": RuntimeError("boom")},
    ],
)
def test_unreadable_docker_falls_back_to_the_schedulers_count_and_logs_once(
    tmp_path, caplog, listing
):
    scheduler = make_scheduler(
        tmp_path / "batches",
        tmp_path / "state",
        live_run_cap=lambda: 2,
        container_reader=_container_reader(**listing),
    )
    with caplog.at_level("INFO", logger="silverquillm.karn.batching"):
        assert scheduler._under_live_run_cap({"own-0"}) is True
        assert scheduler._under_live_run_cap({"own-0"}) is True
        assert scheduler._under_live_run_cap({"own-0", "own-1"}) is False
    unreadable = [r for r in caplog.records if "containers unreadable" in r.getMessage()]
    assert len(unreadable) == 1
    assert scheduler.dispatch_blocked is None


def test_docker_readable_again_is_logged_once_and_counts_the_containers(tmp_path, caplog):
    readings = [
        _container_reader(FileNotFoundError("docker")),
        _container_reader([_container("a" * 32), _container("b" * 32)]),
        _container_reader([_container("a" * 32), _container("b" * 32)]),
    ]
    scheduler = make_scheduler(
        tmp_path / "batches",
        tmp_path / "state",
        live_run_cap=lambda: 2,
        container_reader=lambda: readings.pop(0)(),
    )
    with caplog.at_level("INFO", logger="silverquillm.karn.batching"):
        assert [scheduler._under_live_run_cap(set()) for _ in range(3)] == [True, False, False]
    messages = [r.getMessage() for r in caplog.records if "containers" in r.getMessage()]
    assert len(messages) == 2
    assert "unreadable" in messages[0]
    assert "readable again" in messages[1]


def test_without_a_cap_docker_is_never_called(tmp_path):
    calls = []
    scheduler = make_scheduler(
        tmp_path / "batches",
        tmp_path / "state",
        live_run_cap=lambda: None,
        container_reader=_container_reader([_container("a" * 32)], calls=calls),
    )
    assert scheduler._under_live_run_cap({f"own-{n}" for n in range(50)}) is True
    assert calls == []


def test_raising_max_live_runs_takes_effect_without_a_restart(tmp_path):
    directory, state = tmp_path / "batches", tmp_path / "state"
    _enroll(state, 3)
    _publish(state / "max-live-runs", "1")
    _batch(directory, ["one", "two", "three"])
    with _running(directory, state):
        _wait_file(state / "one.started")
        time.sleep(0.6)
        assert not (state / "two.attempts").exists()
        _publish(state / "max-live-runs", "3")
        _wait_file(state / "two.started")
        _wait_file(state / "three.started")
        assert not (state / "one.finished").exists()
        _publish(state / "max-live-runs", "1")
        time.sleep(0.6)
        # Lowering the cap below the live count stops nothing.
        assert not any((state / f"{name}.finished").exists() for name in ("one", "two", "three"))
        for name in ("one", "two", "three"):
            (state / f"{name}.release").touch()
        _wait_file(state / "count")
    assert (state / "count").read_text() == "3"


def test_an_unreadable_max_live_runs_starts_nothing_and_fails_once(tmp_path):
    directory, state = tmp_path / "batches", tmp_path / "state"
    _enroll(state, 2)
    _publish(state / "max-live-runs", "invalid")
    _batch(directory, ["one", "two"])
    # Like a damaged ledger, an idle pass that may start nothing fails, so --once is not green.
    with _running(directory, state):
        _wait_file(state / "error")
    assert "max_live_runs unreadable (host_config_invalid)" in (state / "error").read_text()
    assert not (state / "count").exists()
    assert not (state / "one.attempts").exists()
    (state / "error").unlink()
    (state / "max-live-runs").unlink()
    with _running(directory, state):
        _wait_file(state / "one.started")
        _wait_file(state / "two.started")
        (state / "one.release").touch()
        (state / "two.release").touch()
        _wait_file(state / "count")
    assert (state / "count").read_text() == "2"


def test_a_mistyped_host_config_interrupts_no_live_run_and_fixing_it_resumes(tmp_path, monkeypatch):
    config = tmp_path / "config" / "silverquillm" / "config.toml"
    config.parent.mkdir(parents=True)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    good = "max_live_runs = 2\n"
    config.write_text(good)
    directory, state = tmp_path / "batches", tmp_path / "state"
    _enroll(state, 3)
    (state / "real-host-config").touch()
    _batch(directory, ["one", "two", "three"])
    with _running(directory, state) as process:
        _wait_file(state / "one.started")
        _wait_file(state / "two.started")
        # `~name` has no home directory: Path.expanduser raises RuntimeError. Each rewrite is
        # atomic: a poll reading a truncated, empty file would see no cap and start a run.
        _publish(config, good + 'runs_dir = "~raw-bench-results/runs"\n')
        (state / "one.release").touch()
        _wait_file(state / "one.finished")
        time.sleep(0.6)
        assert process.is_alive()
        assert not (state / "interrupted").exists()
        assert not (state / "two.finished").exists()
        # The finished run's slot is free, yet nothing starts while the file is unreadable.
        assert not (state / "three.attempts").exists()
        _publish(config, good)
        _wait_file(state / "three.started")
        (state / "two.release").touch()
        (state / "three.release").touch()
        _wait_file(state / "count")
    assert (state / "count").read_text() == "3"
    assert not (state / "interrupted").exists()


@pytest.mark.parametrize(
    "broken",
    [
        "max_live_runs = " + "[" * 3000 + "]" * 3000 + "\n",
        'max_live_runs = 2\n[model_server]\ngpu_slots = ["' + "1" * 5000 + '"]\n',
    ],
    ids=["deep_nesting", "huge_gpu_index"],
)
def test_a_config_that_breaks_the_parser_interrupts_no_live_run_in_the_production_wiring(
    tmp_path, monkeypatch, broken
):
    config = tmp_path / "config" / "silverquillm" / "config.toml"
    config.parent.mkdir(parents=True)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    good = "max_live_runs = 2\n"
    config.write_text(good)
    directory, state = tmp_path / "batches", tmp_path / "state"
    _enroll(state, 3)
    (state / "real-host-config").touch()
    (state / "production-host-wiring").touch()
    _batch(directory, ["one", "two", "three"])
    with _running(directory, state) as process:
        _wait_file(state / "one.started")
        _wait_file(state / "two.started")
        _publish(config, broken)
        (state / "one.release").touch()
        _wait_file(state / "one.finished")
        time.sleep(0.6)
        # The loop goes on: nothing is interrupted or failed, and nothing new starts.
        assert process.is_alive()
        assert not (state / "interrupted").exists()
        assert not (state / "error").exists()
        assert not (state / "two.finished").exists()
        assert not (state / "three.attempts").exists()
        _publish(config, good)
        _wait_file(state / "three.started")
        (state / "two.release").touch()
        (state / "three.release").touch()
        _wait_file(state / "count")
    assert (state / "count").read_text() == "3"
    assert not (state / "interrupted").exists()


def test_a_batch_naming_slots_takes_only_those_and_waits_for_them(tmp_path):
    directory, state = tmp_path / "batches", tmp_path / "state"
    _enroll(state, 3)
    _batch(directory, ["first", "second"], slots=[2])
    with _running(directory, state):
        _wait_file(state / "first.started")
        assert (state / "first.started").read_text() == f"{CLAUDE}/slot-2"
        _wait_file(state / "second.attempts")
        time.sleep(0.6)
        # slot-0 and slot-1 are free, but the Batch names only slot-2.
        assert not (state / "second.started").exists()
        (state / "first.release").touch()
        (state / "first.grade").touch()
        _wait_file(state / "second.started", timeout=4)
        assert (state / "second.started").read_text() == f"{CLAUDE}/slot-2"
        (state / "second.release").touch()
        _wait_file(state / "count")
    assert (state / "count").read_text() == "2"


def test_a_waiting_slot_restricted_batch_does_not_hold_back_other_slots(tmp_path):
    directory, state = tmp_path / "batches", tmp_path / "state"
    pool = _enroll(state, 2)
    _batch(directory, ["restricted"], slots=[1])
    _batch(directory, ["later"], batch="b")
    with contextlib.ExitStack() as held:
        external = pool.acquire(held, wait=False, slots=["slot-1"])
        assert external.name == "slot-1"
        with _running(directory, state):
            # The earlier Batch waits for slot-1; the later one takes slot-0 meanwhile.
            _wait_file(state / "later.started")
            assert (state / "later.started").read_text() == f"{CLAUDE}/slot-0"
            assert not (state / "restricted.started").exists()
            held.close()
            _wait_file(state / "restricted.started", timeout=4)
            assert (state / "restricted.started").read_text() == f"{CLAUDE}/slot-1"
            (state / "later.release").touch()
            (state / "restricted.release").touch()
            _wait_file(state / "count")
    assert (state / "count").read_text() == "2"


def test_a_batch_naming_only_unenrolled_slots_is_unavailable(tmp_path):
    directory, state = tmp_path / "batches", tmp_path / "state"
    _enroll(state, 2)
    _batch(directory, ["nowhere"], slots=[7])
    with _running(directory, state):
        _wait_file(state / "error")
    assert (state / "error").read_text() == f"login_slots_not_enrolled:{CLAUDE}"
    assert not (state / "nowhere.started").exists()
    assert read_state(directory / "state/a.json", "a")["runs"] == []


def _rows(directory, batch="a"):
    return read_state(directory / f"state/{batch}.json", batch)["runs"]


def _keeper(directory, state, batch="b"):
    """A Codex run that keeps a ``--once`` scheduler serving while the entries under test wait."""
    _enroll(state, 1, CODEX)
    _batch(directory, ["keeper"], CODEX, batch=batch)


def _attempts(state, name):
    path = state / (name + ".attempts")
    return len(path.read_text().splitlines()) if path.exists() else 0


def test_a_launch_group_waits_until_it_can_hold_every_login_and_starts_together(tmp_path):
    directory, state = tmp_path / "batches", tmp_path / "state"
    pool = _enroll(state, 2)
    _batch(directory, ["left", "right"], groups=["pair", "pair"])
    _keeper(directory, state)
    with contextlib.ExitStack() as held:
        pool.acquire(held, wait=False, slots=["slot-1"])
        with _running(directory, state):
            _wait_file(state / "right.attempts")
            time.sleep(0.6)
            # One slot is free: neither member starts, and the group does not churn.
            assert not (state / "left.started").exists()
            assert _attempts(state, "left") == 1 and _attempts(state, "right") == 1
            assert _rows(directory) == []
            held.close()
            _wait_file(state / "left.started")
            _wait_file(state / "right.started")
            # Entry order takes the slots in order.
            assert (state / "left.started").read_text() == f"{CLAUDE}/slot-0"
            assert (state / "right.started").read_text() == f"{CLAUDE}/slot-1"
            rows = _rows(directory)
            assert [row["index"] for row in rows] == [0, 1]
            assert rows[0]["started_at"] == rows[1]["started_at"]
            for name in ("left", "right", "keeper"):
                (state / (name + ".release")).touch()
            _wait_file(state / "count")
    assert (state / "count").read_text() == "3"
    assert not any(row.get("launch_group_broken") for row in _rows(directory))


def test_a_waiting_launch_group_holds_later_entries_of_its_pool_back(tmp_path):
    directory, state = tmp_path / "batches", tmp_path / "state"
    pool = _enroll(state, 2)
    _batch(directory, ["left", "right"], groups=["pair", "pair"])
    _enroll(state, 1, CODEX)
    _batch(directory, ["keeper", "later"], [CODEX, CLAUDE], batch="b")
    with contextlib.ExitStack() as held:
        pool.acquire(held, wait=False, slots=["slot-1"])
        with _running(directory, state):
            _wait_file(state / "later.attempts")
            time.sleep(0.6)
            # Queue order: the later Batch does not take the one free slot from the group.
            assert not (state / "later.started").exists()
            held.close()
            _wait_file(state / "left.started")
            _wait_file(state / "right.started")
            assert not (state / "later.started").exists()
            (state / "left.release").touch()
            _wait_file(state / "later.started")
            for name in ("right", "later", "keeper"):
                (state / (name + ".release")).touch()
            _wait_file(state / "count")
    assert (state / "count").read_text() == "4"


def test_a_cooldown_keeps_a_launch_group_waiting_until_it_ends(tmp_path):
    directory, state = tmp_path / "batches", tmp_path / "state"
    pool = _enroll(state, 2)
    now = datetime.now(UTC)
    add_cooldown(pool.root / "slot-1", cooldown(now, now + timedelta(hours=1), now=now), now=now)
    _batch(directory, ["left", "right"], groups=["pair", "pair"])
    _keeper(directory, state)
    with _running(directory, state):
        _wait_file(state / "left.attempts")
        time.sleep(0.6)
        assert not (state / "left.started").exists()
        assert _attempts(state, "left") == 1
        end_in_force_after(pool.root / "slot-1", timedelta(seconds=1), now=datetime.now(UTC))
        _wait_file(state / "left.started")
        _wait_file(state / "right.started")
        for name in ("left", "right", "keeper"):
            (state / (name + ".release")).touch()
        _wait_file(state / "count")
    assert (state / "count").read_text() == "3"


def test_a_pause_between_selection_and_launch_starts_no_member(tmp_path):
    directory, state = tmp_path / "batches", tmp_path / "state"
    _enroll(state, 2)
    # The keeper is queued first, so it is already running when the group is refused.
    _keeper(directory, state, batch="a")
    _batch(directory, ["other", "prelaunch"], batch="b", groups=["pair", "pair"])
    with _running(directory, state):
        # Both members hold their logins; "prelaunch" waits before asking to launch.
        _wait_file(state / "prelaunch.claimed")
        write_control(directory, "paused")
        (state / "prelaunch.proceed").touch()
        time.sleep(0.8)
        assert not (state / "other.started").exists()
        assert _rows(directory, "b") == []
        (state / "prelaunch.proceed").unlink()
        (state / "prelaunch.claimed").unlink()
        write_control(directory, "running")
        _wait_file(state / "prelaunch.claimed")
        (state / "prelaunch.proceed").touch()
        _wait_file(state / "other.started")
        _wait_file(state / "prelaunch.started")
        for name in ("other", "prelaunch", "keeper"):
            (state / (name + ".release")).touch()
        _wait_file(state / "count")
    rows = _rows(directory, "b")
    assert [row["status"] for row in rows] == ["done", "done"]
    assert rows[0]["started_at"] == rows[1]["started_at"]


def test_a_member_failing_before_launch_records_the_group_failed_and_the_batch_goes_on(
    tmp_path,
):
    directory, state = tmp_path / "batches", tmp_path / "state"
    _enroll(state, 2)
    _batch(directory, ["early", "broken", "after"], groups=["pair", "pair", None])
    with _running(directory, state):
        _wait_file(state / "after.started")
        # The member that held its login never started.
        assert not (state / "early.started").exists()
        (state / "after.release").touch()
        _wait_file(state / "count")
    rows = _rows(directory)
    assert [(row["status"], row.get("error")) for row in rows] == [
        ("failed", "launch_group_member_failed"),
        ("failed", "fixture_prelaunch"),
        ("done", None),
    ]
    assert [row.get("launch_group_broken") for row in rows] == [True, True, None]
    assert _attempts(state, "early") == 1


def test_a_member_failing_after_launch_leaves_its_partner_running_and_the_group_broken(
    tmp_path,
):
    directory, state = tmp_path / "batches", tmp_path / "state"
    _enroll(state, 2)
    _batch(directory, ["fine", "failure"], groups=["pair", "pair"])
    with _running(directory, state):
        _wait_file(state / "fine.started")
        _wait_file(state / "failure.started")
        (state / "failure.release").touch()
        _wait_file(state / "failure.released")
        time.sleep(0.5)
        rows = _rows(directory)
        assert rows[0]["status"] == "running" and rows[1]["status"] == "failed"
        assert rows[0]["launch_group_broken"] and rows[1]["launch_group_broken"]
        (state / "fine.release").touch()
        _wait_file(state / "count")
    assert [row["status"] for row in _rows(directory)] == ["done", "failed"]


def test_a_launch_group_across_two_pools_is_refused_whole(tmp_path):
    directory, state = tmp_path / "batches", tmp_path / "state"
    _enroll(state, 1)
    _enroll(state, 1, CODEX)
    _batch(directory, ["claude", "codex", "next"], [CLAUDE, CODEX, CLAUDE], groups=["g", "g", None])
    with _running(directory, state):
        _wait_file(state / "next.started")
        (state / "next.release").touch()
        _wait_file(state / "count")
    rows = _rows(directory)
    assert [row.get("error") for row in rows[:2]] == ["launch_group_mixed_pools"] * 2
    assert not (state / "claude.started").exists() and not (state / "codex.started").exists()


def test_a_launch_group_takes_only_its_batchs_slots(tmp_path):
    directory, state = tmp_path / "batches", tmp_path / "state"
    _enroll(state, 3)
    _batch(directory, ["left", "right"], slots=[1, 2], groups=["pair", "pair"])
    with _running(directory, state):
        _wait_file(state / "left.started")
        _wait_file(state / "right.started")
        assert {(state / n).read_text() for n in ("left.started", "right.started")} == {
            f"{CLAUDE}/slot-1",
            f"{CLAUDE}/slot-2",
        }
        (state / "left.release").touch()
        (state / "right.release").touch()
        _wait_file(state / "count")


def _fable_cooldown(pool, slot):
    now = datetime.now(UTC)
    window = cooldown(now, now + timedelta(hours=1), now=now, scope="fable")
    add_cooldown(pool.root / slot, window, now=now)


def test_a_mixed_model_launch_group_takes_the_slots_each_member_can_use(tmp_path):
    # slot-1 is closed to Fable only. In entry order the first member would take slot-0,
    # the one slot the Fable member can use; the retry assigns each member a slot it can use.
    directory, state = tmp_path / "batches", tmp_path / "state"
    pool = _enroll(state, 2)
    _fable_cooldown(pool, "slot-1")
    _batch(directory, ["opus", "fable-b"], groups=["pair", "pair"])
    _keeper(directory, state)
    with _running(directory, state):
        _wait_file(state / "opus.started")
        _wait_file(state / "fable-b.started")
        assert (state / "fable-b.started").read_text() == f"{CLAUDE}/slot-0"
        assert (state / "opus.started").read_text() == f"{CLAUDE}/slot-1"
        # One attempt in entry order, then one with the assignment: no churn.
        assert _attempts(state, "opus") == 2 and _attempts(state, "fable-b") == 2
        for name in ("opus", "fable-b", "keeper"):
            (state / (name + ".release")).touch()
        _wait_file(state / "count")
    assert (state / "count").read_text() == "3"


def test_a_launch_group_that_no_assignment_fits_waits_without_churn(tmp_path):
    directory, state = tmp_path / "batches", tmp_path / "state"
    pool = _enroll(state, 2)
    _fable_cooldown(pool, "slot-1")
    _batch(directory, ["fable-left", "fable-right"], groups=["pair", "pair"])
    _keeper(directory, state)
    with _running(directory, state):
        _wait_file(state / "keeper.started")
        _wait_file(state / "fable-right.attempts")
        time.sleep(1.5)
        assert _attempts(state, "fable-left") == 1 and _attempts(state, "fable-right") == 1
        end_in_force_after(pool.root / "slot-1", timedelta(seconds=1), now=datetime.now(UTC))
        _wait_file(state / "fable-left.started")
        _wait_file(state / "fable-right.started")
        for name in ("fable-left", "fable-right", "keeper"):
            (state / (name + ".release")).touch()
        _wait_file(state / "count")
    assert (state / "count").read_text() == "3"


@pytest.mark.parametrize("slots", [None, [1, 2]])
def test_a_launch_group_larger_than_its_enrolled_slots_is_refused_not_left_waiting(tmp_path, slots):
    # One slot enrolled, or of the Batch's slots only slot-1: two members can never start.
    directory, state = tmp_path / "batches", tmp_path / "state"
    _enroll(state, 1 if slots is None else 2)
    _batch(directory, ["left", "right"], slots=slots, groups=["pair", "pair"])
    _batch(directory, ["later"], batch="b")
    (state / "later.release").touch()
    with _running(directory, state):
        _wait_file(state / "error")
    # The later Batch is not held back by a group that can never start, and --once fails.
    assert (state / "error").read_text() == "launch_group_exceeds_pool:a:pair"
    assert [row["error"] for row in _rows(directory)] == ["launch_group_exceeds_pool"] * 2
    assert _rows(directory, "b")[0]["status"] == "done"
    assert not (state / "left.started").exists()


def test_a_launch_group_larger_than_max_live_runs_is_refused_and_the_queue_goes_on(tmp_path):
    directory, state = tmp_path / "batches", tmp_path / "state"
    _enroll(state, 3)
    state.mkdir(exist_ok=True)
    (state / "max-live-runs").write_text("1")
    _batch(directory, ["left", "right", "after"], groups=["pair", "pair", None])
    _batch(directory, ["later"], batch="b")
    for name in ("after", "later"):
        (state / (name + ".release")).touch()
    with _running(directory, state):
        _wait_file(state / "error")
    assert (state / "error").read_text() == "launch_group_exceeds_max_live_runs:a:pair"
    assert [row.get("error") for row in _rows(directory)] == [
        "launch_group_exceeds_max_live_runs",
        "launch_group_exceeds_max_live_runs",
        None,
    ]
    assert _rows(directory, "b")[0]["status"] == "done"
    assert _attempts(state, "left") == 0


@pytest.mark.parametrize("edited, eligible", [("slots=[3]\n", "slot-3"), ("", "slot-0")])
def test_editing_a_waiting_batchs_slots_applies_to_its_unstarted_entry(tmp_path, edited, eligible):
    directory, state = tmp_path / "batches", tmp_path / "state"
    _enroll(state, 4)
    _batch(directory, ["first", "second"], slots=[2])
    with _running(directory, state):
        _wait_file(state / "first.started")
        assert (state / "first.started").read_text() == f"{CLAUDE}/slot-2"
        _wait_file(state / "second.attempts")
        time.sleep(1)
        # An unchanged restriction that stays blocked spawns no worker on later polls.
        assert _attempts(state, "second") == 1
        path = directory / "a.toml"
        _publish(path, path.read_text().replace("slots=[2]\n", edited))
        _wait_file(state / "second.started")
        # The run that started under the old restriction keeps its slot.
        assert (state / "second.started").read_text() == f"{CLAUDE}/{eligible}"
        assert not (state / "first.released").exists()
        assert _attempts(state, "second") == 2
        for name in ("first", "second"):
            (state / (name + ".release")).touch()
        (state / "first.grade").touch()
        _wait_file(state / "count")
    assert (state / "count").read_text() == "2"


def test_a_batch_naming_an_unrepresentable_slot_is_refused_and_interrupts_nothing(tmp_path):
    directory, state = tmp_path / "batches", tmp_path / "state"
    _enroll(state, 1)
    _batch(directory, ["first"])
    with _running(directory, state):
        _wait_file(state / "first.started")
        _batch(directory, ["oversized"], batch="b", slots=[10**59])
        time.sleep(1)
        assert not (state / "first.released").exists()
        (state / "first.release").touch()
        (state / "first.grade").touch()
        _wait_file(state / "count")
    assert (state / "count").read_text() == "1"
    assert read_state(directory / "state/a.json", "a")["runs"][0]["status"] == "done"
    assert not (state / "oversized.attempts").exists()
    assert not (directory / "state/b.json").exists()


def test_a_restricted_entry_on_an_empty_pool_waits_until_a_named_slot_is_enrolled(tmp_path):
    directory, state = tmp_path / "batches", tmp_path / "state"
    LoginPool.of(state, CLAUDE)
    _batch(directory, ["restricted"], slots=[3])
    with _running(directory, state):
        _wait_file(state / "error")
    assert (state / "error").read_text() == f"login_slots_not_enrolled:{CLAUDE}"
    assert read_state(directory / "state/a.json", "a")["runs"] == []
    (state / "error").unlink()
    _enroll(state, 4)
    (state / "restricted.release").touch()
    with _running(directory, state):
        _wait_file(state / "count")
    assert (state / "restricted.started").read_text() == f"{CLAUDE}/slot-3"


def test_editing_a_waiting_launch_groups_slots_starts_it_on_the_new_slots(tmp_path):
    directory, state = tmp_path / "batches", tmp_path / "state"
    _enroll(state, 4)
    _batch(directory, ["first", "left", "right"], slots=[1, 2], groups=[None, "pair", "pair"])
    with _running(directory, state):
        _wait_file(state / "first.started")
        assert (state / "first.started").read_text() == f"{CLAUDE}/slot-1"
        _wait_file(state / "right.attempts")
        time.sleep(1)
        # One of its two slots is taken: the group waits, and does not churn.
        assert _attempts(state, "left") == 1 and _attempts(state, "right") == 1
        path = directory / "a.toml"
        _publish(path, path.read_text().replace("slots=[1, 2]\n", "slots=[2, 3]\n"))
        _wait_file(state / "left.started")
        _wait_file(state / "right.started")
        assert (state / "left.started").read_text() == f"{CLAUDE}/slot-2"
        assert (state / "right.started").read_text() == f"{CLAUDE}/slot-3"
        assert not (state / "first.released").exists()
        for name in ("first", "left", "right"):
            (state / (name + ".release")).touch()
        (state / "first.grade").touch()
        _wait_file(state / "count")
    assert (state / "count").read_text() == "3"


def _declare_pool(directory, names, plugin=CLAUDE):
    """Built Construct Definitions naming each entry's login plugin, as a real build has."""
    for name in names:
        path = directory / "constructs" / name / "definition.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"runtime": {"plugins": [{"id": plugin}]}}))


def test_a_waiting_group_whose_slots_are_edited_starts_only_on_the_new_slots(tmp_path):
    directory, state = tmp_path / "batches", tmp_path / "state"
    pool = _enroll(state, 5)
    _batch(directory, ["left", "right"], slots=[1, 2], groups=["pair", "pair"])
    _keeper(directory, state)
    with contextlib.ExitStack() as held:
        # Both of the group's slots stay busy throughout.
        pool.acquire(held, wait=False, slots=["slot-1"])
        pool.acquire(held, wait=False, slots=["slot-2"])
        with _running(directory, state):
            _wait_file(state / "left.attempts")
            time.sleep(0.6)
            path = directory / "a.toml"
            _publish(path, path.read_text().replace("slots=[1, 2]\n", "slots=[3, 4]\n"))
            _wait_file(state / "left.started")
            _wait_file(state / "right.started")
            assert (state / "left.started").read_text() == f"{CLAUDE}/slot-3"
            assert (state / "right.started").read_text() == f"{CLAUDE}/slot-4"
            for name in ("left", "right", "keeper"):
                (state / (name + ".release")).touch()
            _wait_file(state / "count")


def test_a_waiting_group_edited_into_other_entries_starts_those_entries(tmp_path):
    directory, state = tmp_path / "batches", tmp_path / "state"
    pool = _enroll(state, 2)
    _batch(directory, ["left", "right"], groups=["pair", "pair"])
    _keeper(directory, state)
    with contextlib.ExitStack() as held:
        pool.acquire(held, wait=False, slots=["slot-1"])
        with _running(directory, state):
            _wait_file(state / "right.attempts")
            time.sleep(0.6)
            # Other candidates, and a group of one entry fewer: the edit replaces them.
            entry = f'[[runs]]\nbuild_output={json.dumps(str(directory))}\nbenchmark="{CLAUDE}"\n'
            _publish(directory / "a.toml", 'format="karn-v5"\n' + entry + 'construct="solo"\n')
            _wait_file(state / "solo.started")
            assert (state / "solo.started").read_text() == f"{CLAUDE}/slot-0"
            for name in ("solo", "keeper"):
                (state / (name + ".release")).touch()
            _wait_file(state / "count")
    assert not (state / "left.started").exists() and not (state / "right.started").exists()
    assert [row["spec"]["construct"] for row in _rows(directory)] == ["solo"]


def test_a_group_spanning_a_started_entry_stays_pending_and_other_batches_go_on(tmp_path):
    directory, state = tmp_path / "batches", tmp_path / "state"
    _enroll(state, 2)
    # Restart with the cursor inside the group: entry 0 ran before the label was added.
    _batch(directory, ["first", "second"], groups=["pair", "pair"])
    _batch(directory, ["other"], batch="b")
    done = {
        "index": 0,
        "run_id": "r0",
        "spec": {"build_output": str(directory), "construct": "first", "benchmark": CLAUDE},
        "status": "done",
        "execution_status": "completed",
    }
    (directory / "state").mkdir()
    (directory / "state/a.json").write_text(
        json.dumps({"schema_version": 2, "batch": "a", "runs": [done]})
    )
    (state / "other.release").touch()
    with _running(directory, state):
        _wait_file(state / "error")
    assert (state / "error").read_text() == "launch_group_spans_started_entries:a:pair"
    assert _rows(directory) == [done]
    assert not (state / "second.attempts").exists()
    assert _rows(directory, "b")[0]["status"] == "done"


def _in_process(directory, state, **extra):
    """A scheduler in this process whose capacity poll never comes in time to matter."""
    return make_scheduler(directory, state, slot_poll_seconds=60, **extra)


@pytest.mark.parametrize("mode", ["once", "serve"])
def test_a_lone_group_that_fits_in_another_order_starts_without_waiting_for_a_poll(tmp_path, mode):
    directory, state = tmp_path / "batches", tmp_path / "state"
    pool = _enroll(state, 2)
    _fable_cooldown(pool, "slot-1")
    _batch(directory, ["opus", "fable-b"], groups=["pair", "pair"])
    for name in ("opus", "fable-b"):
        (state / (name + ".release")).touch()
    scheduler = _in_process(directory, state)
    started = time.monotonic()
    if mode == "once":
        assert scheduler.run_until_idle() == 2
    else:

        class Served(Exception):
            pass

        def stop(_seconds):
            raise Served

        scheduler._pause = stop
        with pytest.raises(Served):
            scheduler.serve()
    assert time.monotonic() - started < 30
    assert [row["status"] for row in _rows(directory)] == ["done", "done"]
    assert (state / "fable-b.started").read_text() == f"{CLAUDE}/slot-0"


def test_a_group_that_cannot_fit_ends_a_one_shot_pass_promptly_with_its_logins_free(tmp_path):
    directory, state = tmp_path / "batches", tmp_path / "state"
    pool = _enroll(state, 2)
    _fable_cooldown(pool, "slot-1")
    _batch(directory, ["fable-left", "fable-right"], groups=["pair", "pair"])
    started = time.monotonic()
    assert _in_process(directory, state).run_until_idle() == 0
    assert time.monotonic() - started < 30
    assert _attempts(state, "fable-left") == 1
    assert _rows(directory) == []
    with contextlib.ExitStack() as held:
        assert {pool.acquire(held, wait=False).name for _ in range(2)} == {"slot-0", "slot-1"}


def test_a_later_group_matches_around_the_slots_an_earlier_group_waits_for(tmp_path):
    directory, state = tmp_path / "batches", tmp_path / "state"
    pool = _enroll(state, 5)
    _batch(directory, ["a-left", "a-right"], slots=[1, 2], groups=["a", "a"])
    _batch(directory, ["b-left", "b-right"], batch="b", slots=[2, 3, 4], groups=["b", "b"])
    with contextlib.ExitStack() as held:
        pool.acquire(held, wait=False, slots=["slot-1"])
        with _running(directory, state):
            _wait_file(state / "b-left.started")
            _wait_file(state / "b-right.started")
            # Slot 2 stays reserved for the earlier group, which stays blocked.
            assert (state / "b-left.started").read_text() == f"{CLAUDE}/slot-3"
            assert (state / "b-right.started").read_text() == f"{CLAUDE}/slot-4"
            assert not (state / "a-left.started").exists()
            held.close()
            _wait_file(state / "a-left.started")
            _wait_file(state / "a-right.started")
            for name in ("a-left", "a-right", "b-left", "b-right"):
                (state / (name + ".release")).touch()
            _wait_file(state / "count")
    assert (state / "count").read_text() == "4"


def test_slot_matching_is_lowest_in_entry_order_and_refuses_a_large_misfit_fast():
    from silverquillm.karn.batching import match_slots

    assert match_slots([["s1", "s2"], ["s1"]]) == ["s2", "s1"]
    assert match_slots([["s1", "s2"], ["s1", "s2"]]) == ["s1", "s2"]
    assert match_slots([["s1"], ["s1"]]) is None
    slots = [f"slot-{n}" for n in range(10)]
    started = time.perf_counter()
    assert match_slots([list(slots) for _ in range(11)]) is None
    assert time.perf_counter() - started < 0.1


def test_a_group_waiting_for_host_places_lets_a_later_batch_use_one(tmp_path):
    directory, state = tmp_path / "batches", tmp_path / "state"
    _enroll(state, 2)
    _enroll(state, 1, CODEX)
    state.mkdir(exist_ok=True)
    (state / "max-live-runs").write_text("2")
    (state / "containers").write_text("1")
    _declare_pool(directory, ["left", "right"])
    _batch(directory, ["left", "right"], groups=["pair", "pair"])
    _batch(directory, ["single"], CODEX, batch="b")
    with _running(directory, state):
        # One place left: the pair waits for two, the Codex single takes the one.
        _wait_file(state / "single.started")
        assert not (state / "left.attempts").exists()
        (state / "containers").write_text("0")
        (state / "single.release").touch()
        _wait_file(state / "left.started")
        _wait_file(state / "right.started")
        for name in ("left", "right"):
            (state / (name + ".release")).touch()
        _wait_file(state / "count")
    assert (state / "count").read_text() == "3"


@pytest.mark.parametrize("host, outcome", [("2", "count"), ("invalid", "error")])
def test_a_full_or_unreadable_host_starts_neither_a_group_nor_a_later_entry(
    tmp_path, host, outcome
):
    directory, state = tmp_path / "batches", tmp_path / "state"
    _enroll(state, 3)
    state.mkdir(exist_ok=True)
    (state / "max-live-runs").write_text("2" if host == "2" else "invalid")
    (state / "containers").write_text("2")
    _batch(directory, ["left", "right"], groups=["pair", "pair"])
    _batch(directory, ["later"], batch="b")
    with _running(directory, state):
        _wait_file(state / outcome)
    assert not (state / "left.attempts").exists() and not (state / "later.attempts").exists()
    if outcome == "error":
        assert (state / "error").read_text().startswith("max_live_runs unreadable")


@pytest.mark.parametrize("pool_kind", ["login", "gpu", "relay"])
def test_a_group_refused_by_a_busy_pool_it_cannot_use_fails_and_the_batch_goes_on(
    tmp_path, pool_kind
):
    directory, state = tmp_path / "batches", tmp_path / "state"
    _enroll(state, 1)
    with contextlib.ExitStack() as held:
        if pool_kind == "login":
            # A Claude member and a Codex member, the Codex pool busy.
            _enroll(state, 1, CODEX).acquire(held, wait=False)
            plugins, error = [CLAUDE, CODEX, CLAUDE], "launch_group_mixed_pools"
        elif pool_kind == "gpu":
            for _ in GPU_SLOTS:
                held.callback(claim_gpu_slot(gpu_slots(state, GPU_SLOTS), _no_gpus).release)
            plugins, error = ["gpu", "gpu", CLAUDE], "launch_group_requires_login_pool"
        else:
            for _ in range(RELAY_SLOTS):
                held.callback(claim_relay_slot(state, RELAY_SLOTS).release)
            plugins, error = ["relay", "relay", CLAUDE], "launch_group_requires_login_pool"
        _batch(directory, ["one", "two", "after"], plugins, groups=["g", "g", None])
        (state / "after.release").touch()
        with _running(directory, state):
            _wait_file(state / "count")
    rows = _rows(directory)
    assert [row.get("error") for row in rows[:2]] == [error, error]
    assert rows[2]["status"] == "done"


def test_a_member_dying_before_launch_fails_its_group_and_releases_its_partner(tmp_path):
    directory, state = tmp_path / "batches", tmp_path / "state"
    pool = _enroll(state, 2)
    _batch(directory, ["holder", "die", "after"], groups=["pair", "pair", None])
    (state / "after.release").touch()
    with _running(directory, state):
        _wait_file(state / "count")
    rows = _rows(directory)
    assert [(row["status"], row.get("error")) for row in rows] == [
        ("failed", "launch_group_member_failed"),
        ("failed", "worker_exited_before_launch"),
        ("done", None),
    ]
    assert not (state / "holder.started").exists()
    with contextlib.ExitStack() as held:
        assert {pool.acquire(held, wait=False).name for _ in range(2)} == {"slot-0", "slot-1"}


@pytest.mark.parametrize("legacy", [False, True], ids=["recorded_start", "legacy_rows"])
@pytest.mark.parametrize("earlier_broken", [False, True], ids=["later_fails", "earlier_failed"])
def test_a_reused_label_never_marks_the_other_group_of_that_name(tmp_path, legacy, earlier_broken):
    # Entries 0 and 1 ran as pair "p"; an edit removed their labels and appended a new pair
    # under the same label. A failure in either group must leave the other's rows as they are.
    directory, state = tmp_path / "batches", tmp_path / "state"
    _enroll(state, 2)
    names = ["old-a", "old-b"] + (["left", "right"] if earlier_broken else ["early", "broken"])
    _batch(directory, names, groups=[None, None, "p", "p"])

    def old_row(index):
        row = {
            "index": index,
            "run_id": f"r{index}",
            "spec": {
                "build_output": str(directory),
                "construct": names[index],
                "benchmark": CLAUDE,
                "launch_group": "p",
            },
            "status": "done",
            "execution_status": "completed",
        }
        if earlier_broken:
            row.update(status="failed", error="launch_group_member_failed")
            del row["execution_status"]
            row["launch_group_broken"] = True
        if not legacy:
            row["launch_group_start"] = 0
        return row

    history = [old_row(0), old_row(1)]
    (directory / "state").mkdir()
    (directory / "state/a.json").write_text(
        json.dumps({"schema_version": 2, "batch": "a", "runs": history})
    )
    for name in ("left", "right"):
        (state / (name + ".release")).touch()
    with _running(directory, state):
        _wait_file(state / "count")
    rows = _rows(directory)
    assert rows[:2] == history
    assert [row["launch_group_start"] for row in rows[2:]] == [2, 2]
    if earlier_broken:
        assert [row["status"] for row in rows[2:]] == ["done", "done"]
        assert not any(row.get("launch_group_broken") for row in rows[2:])
    else:
        assert [row.get("launch_group_broken") for row in rows[2:]] == [True, True]


def test_an_invalid_edit_to_a_waiting_batch_is_reported_once(tmp_path):
    import threading

    directory, state = tmp_path / "batches", tmp_path / "state"
    _enroll(state, 2)
    _batch(directory, ["first", "second"], slots=[1])
    scheduler = make_scheduler(directory, state, slot_poll_seconds=0.1)
    result = {}
    thread = threading.Thread(target=lambda: result.update(count=scheduler.run_until_idle()))
    thread.start()
    try:
        _wait_file(state / "first.started")
        _wait_file(state / "second.attempts")
        path = directory / "a.toml"
        valid = path.read_text()
        # While slot-1 stays busy the waiting entry is never dispatched, so only the deferred
        # refresh reads the edit: it must still reach the log.
        _publish(path, valid.replace("slots=[1]\n", "slots=[0]\n"))
        until = time.monotonic() + 15
        while "invalid_batch_slots:a.toml" not in scheduler.warnings:
            assert time.monotonic() < until, scheduler.warnings
            time.sleep(0.05)
        time.sleep(0.5)
        assert scheduler.warnings.count("invalid_batch_slots:a.toml") == 1
        assert _attempts(state, "second") == 1
        _publish(path, valid)
        for name in ("first", "second"):
            (state / (name + ".release")).touch()
        (state / "first.grade").touch()
    finally:
        thread.join(60)
    assert result["count"] == 2


def _declare(directory, models, plugin=CLAUDE):
    """Built Construct Definitions naming each entry's login plugin and model."""
    for name, model in models.items():
        path = directory / "constructs" / name / "definition.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        environment = {"CONSTRUCT_MODEL": model} if model else {}
        path.write_text(
            json.dumps({"runtime": {"plugins": [{"id": plugin}], "environment": environment}})
        )


def test_a_cooled_group_reserves_no_slot_its_members_models_cannot_use(tmp_path):
    # Both members are Fable and both of the group's slots are closed to Fable: the group's
    # unprobed partner is known from its build, so the group holds no claim on slot-1 and a
    # non-Fable entry restricted to slot-1 starts.
    directory, state = tmp_path / "batches", tmp_path / "state"
    pool = _enroll(state, 3)
    for slot in ("slot-1", "slot-2"):
        _fable_cooldown(pool, slot)
    _declare(directory, {"fable-a": FABLE, "fable-b": FABLE})
    _batch(directory, ["fable-a", "fable-b"], slots=[1, 2], groups=["pair", "pair"])
    _batch(directory, ["opus-single"], batch="b", slots=[1])
    (state / "opus-single.release").touch()
    with _running(directory, state):
        _wait_file(state / "count")
    assert (state / "count").read_text() == "1"
    assert (state / "opus-single.started").read_text() == f"{CLAUDE}/slot-1"
    assert _rows(directory) == []


def _waiting_for_places(state, directory):
    """Two Claude slots and slot-1 closed to Fable, with one host place left of two."""
    pool = _enroll(state, 3)
    _fable_cooldown(pool, "slot-1")
    (state / "max-live-runs").write_text("2")
    (state / "containers").write_text("1")


def test_a_group_waiting_for_places_reserves_only_slots_its_members_could_use(tmp_path):
    directory, state = tmp_path / "batches", tmp_path / "state"
    _waiting_for_places(state, directory)
    _declare(directory, {"fable-a": FABLE, "fable-b": FABLE})
    _batch(directory, ["fable-a", "fable-b"], groups=["pair", "pair"])
    _batch(directory, ["opus-single"], batch="b", slots=[1])
    (state / "opus-single.release").touch()
    with _running(directory, state):
        _wait_file(state / "count")
    assert (state / "opus-single.started").read_text() == f"{CLAUDE}/slot-1"
    assert _rows(directory) == []


def test_an_entry_behind_a_groups_reservation_is_not_tried_until_it_ends(tmp_path):
    # The keeper and an outside run take two of three places, so the pair waits for room and
    # keeps both slots.
    directory, state = tmp_path / "batches", tmp_path / "state"
    _enroll(state, 2)
    (state / "max-live-runs").write_text("3")
    (state / "containers").write_text("1")
    _declare(directory, {"left": OPUS, "right": OPUS})
    _keeper(directory, state, batch="a")
    _batch(directory, ["left", "right"], batch="b", groups=["pair", "pair"])
    with _running(directory, state):
        _wait_file(state / "keeper.started")
        _batch(directory, ["later"], batch="c")
        _wait_file(state / "later.attempts")
        # Many polls, each of which finds both slots free.
        time.sleep(1.5)
        assert _attempts(state, "later") == 1
        (state / "containers").write_text("0")
        _wait_file(state / "left.started")
        _wait_file(state / "right.started")
        (state / "left.release").touch()
        # The place it leaves is the later entry's.
        _wait_file(state / "later.started")
        assert _attempts(state, "later") == 2
        for name in ("right", "later", "keeper"):
            (state / (name + ".release")).touch()
        _wait_file(state / "count")
    assert (state / "count").read_text() == "4"


def _behind_a_reserving_group(directory, state):
    """A keeper and a pair that waits for room, keeping slot-1 and slot-2 of four."""
    pool = _enroll(state, 5)
    (state / "max-live-runs").write_text("3")
    (state / "containers").write_text("1")
    _declare(directory, {"left": OPUS, "right": OPUS})
    _keeper(directory, state, batch="a")
    _batch(directory, ["left", "right"], batch="b", slots=[1, 2], groups=["pair", "pair"])
    return pool


def _finish_behind_a_reserving_group(state):
    (state / "containers").write_text("0")
    for name in ("later", "left", "right", "keeper"):
        (state / (name + ".release")).touch()
    _wait_file(state / "count")
    assert (state / "count").read_text() == "4"


def test_an_entry_takes_the_slot_a_groups_reservation_leaves_it(tmp_path):
    directory, state = tmp_path / "batches", tmp_path / "state"
    _behind_a_reserving_group(directory, state)
    with _running(directory, state):
        _wait_file(state / "keeper.started")
        _batch(directory, ["later"], batch="c", slots=[1, 3])
        _wait_file(state / "later.started")
        assert (state / "later.started").read_text() == f"{CLAUDE}/slot-3"
        # Refused slot-1 once, then tried only for the slot it could have.
        assert _attempts(state, "later") == 2
        assert not (state / "left.started").exists()
        _finish_behind_a_reserving_group(state)


def test_a_retry_planned_before_an_edit_does_not_take_a_slot_the_edit_removed(tmp_path):
    directory, state = tmp_path / "batches", tmp_path / "state"
    pool = _behind_a_reserving_group(directory, state)
    with _running(directory, state), contextlib.ExitStack() as held:
        _wait_file(state / "keeper.started")
        pool.acquire(held, wait=False, model=OPUS, slots=("slot-3",))
        _batch(directory, ["later"], batch="c", slots=[1, 3])
        _wait_file(state / "later.attempts")
        # With the host full, the retry that slot-3 makes possible waits for dispatch.
        (state / "containers").write_text("2")
        _wait_for_poll(state, "2")
        held.close()
        time.sleep(0.5)
        assert _attempts(state, "later") == 1
        _publish(directory / "c.toml", (directory / "c.toml").read_text().replace("3]", "4]"))
        (state / "containers").write_text("1")
        _wait_file(state / "later.started")
        assert (state / "later.started").read_text() == f"{CLAUDE}/slot-4"
        _finish_behind_a_reserving_group(state)


def test_a_mixed_model_group_keeps_its_claim_and_starts_when_places_return(tmp_path):
    directory, state = tmp_path / "batches", tmp_path / "state"
    _waiting_for_places(state, directory)
    _declare(directory, {"opus-a": "claude-opus-5-5", "fable-b": FABLE})
    _batch(directory, ["opus-a", "fable-b"], groups=["pair", "pair"])
    _batch(directory, ["opus-single"], batch="b", slots=[1])
    with _running(directory, state):
        _wait_file(state / "count")
    # The Opus member could take slot-1, so the group, queued first, keeps it.
    assert (state / "count").read_text() == "0"
    assert not (state / "opus-single.started").exists()
    (state / "count").unlink()
    (state / "containers").write_text("0")
    for name in ("opus-a", "fable-b", "opus-single"):
        (state / (name + ".release")).touch()
    with _running(directory, state):
        _wait_file(state / "count")
    assert [row["status"] for row in _rows(directory)] == ["done", "done"]
    assert (state / "fable-b.started").read_text() != f"{CLAUDE}/slot-1"


@pytest.mark.parametrize("damage", ["missing", "malformed", "unhashable_id", "fifo"])
def test_a_damaged_definition_only_costs_a_waiting_group_its_reservation(tmp_path, damage):
    directory, state = tmp_path / "batches", tmp_path / "state"
    _enroll(state, 2)
    _enroll(state, 1, CODEX)
    (state / "max-live-runs").write_text("2")
    (state / "containers").write_text("1")
    for name in ("left", "right"):
        path = directory / "constructs" / name / "definition.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        if damage == "malformed":
            path.write_text('{"runtime": {"plugins": [{"id": ')
        elif damage == "unhashable_id":
            path.write_text(json.dumps({"runtime": {"plugins": [{"id": ["karn-claude-login"]}]}}))
        elif damage == "fifo":
            os.mkfifo(path)
    _batch(directory, ["left", "right"], groups=["pair", "pair"])
    _batch(directory, ["single"], CODEX, batch="b")
    (state / "single.release").touch()
    with _running(directory, state):
        _wait_file(state / "count", timeout=30)
    # The unrelated run finished, nothing was interrupted, and the group still waits.
    assert (state / "count").read_text() == "1"
    assert not (state / "interrupted").exists()
    assert _rows(directory) == []


def test_the_definition_lookup_reads_only_checked_metadata(tmp_path):
    from silverquillm.karn.batching import spec_definition_facts

    def facts(document=None, construct="c"):
        path = tmp_path / "constructs" / "c" / "definition.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(document if isinstance(document, str) else json.dumps(document))
        return spec_definition_facts(
            {"build_output": str(tmp_path), "construct": construct}, tmp_path
        )

    runtime = {"plugins": [{"id": CLAUDE}], "environment": {"CONSTRUCT_MODEL": FABLE}}
    assert facts({"runtime": runtime}) == (CLAUDE, FABLE)
    assert facts({"runtime": {"plugins": [{"id": CLAUDE}]}}) == (CLAUDE, None)
    assert facts({"runtime": {"plugins": [{"id": {"a": 1}}]}}) is None
    assert facts({"runtime": {"plugins": [{"id": "other-plugin"}]}}) is None
    assert facts({"runtime": []}) is None
    assert facts('{"runtime": 1, "runtime": 2}') is None
    assert facts({"runtime": runtime}, construct="../c") is None
    assert facts({"runtime": runtime}, construct="C") is None
    # A symlinked parent directory is refused, as the worker's own loader refuses it.
    elsewhere = tmp_path / "elsewhere"
    (elsewhere / "c").mkdir(parents=True)
    (elsewhere / "c" / "definition.json").write_text(json.dumps({"runtime": runtime}))
    linked = tmp_path / "linked"
    linked.mkdir()
    (linked / "constructs").symlink_to(elsewhere)
    assert spec_definition_facts({"build_output": str(linked), "construct": "c"}, tmp_path) is None


@pytest.mark.parametrize("wait", ["places", "cooldown"])
def test_a_member_whose_definition_names_no_model_reserves_nothing(tmp_path, wait):
    # The partner's build names its pool but no model: that member's model is unknown, so the
    # pair holds no claim on slot-1 (closed to its Fable member) and the later Opus run starts.
    directory, state = tmp_path / "batches", tmp_path / "state"
    pool = _enroll(state, 3)
    _declare(directory, {"fable-a": FABLE, "plain-b": None})
    if wait == "places":
        _fable_cooldown(pool, "slot-1")
        (state / "max-live-runs").write_text("2")
        (state / "containers").write_text("1")
    else:
        for slot in ("slot-1", "slot-2"):
            _fable_cooldown(pool, slot)
    _batch(directory, ["fable-a", "plain-b"], slots=[1, 2], groups=["pair", "pair"])
    _batch(directory, ["opus-single"], batch="b", slots=[1])
    with _running(directory, state):
        _wait_file(state / "opus-single.started")
        assert (state / "opus-single.started").read_text() == f"{CLAUDE}/slot-1"
        assert _rows(directory) == []
        # Then the pair's wait ends, and it still launches.
        if wait == "places":
            (state / "containers").write_text("0")
        else:
            for slot in ("slot-1", "slot-2"):
                end_in_force_after(pool.root / slot, timedelta(seconds=1), now=datetime.now(UTC))
            # Over before the single ends, so the one-shot pass does not go idle first.
            time.sleep(1.5)
        (state / "opus-single.release").touch()
        _wait_file(state / "fable-a.started")
        _wait_file(state / "plain-b.started")
        for name in ("fable-a", "plain-b"):
            (state / (name + ".release")).touch()
        _wait_file(state / "count")
    assert (state / "count").read_text() == "3"
    if wait == "places":
        assert (state / "fable-a.started").read_text() == f"{CLAUDE}/slot-2"
