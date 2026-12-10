"""Interruption, recovery ownership, and contention across the Karn run lifecycle."""

from __future__ import annotations

import base64
import contextlib
import json
import os
import shutil
import signal
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from silverquillm.karn import execution, provenance, recovery
from silverquillm.karn.batching import KarnScheduler
from silverquillm.karn.definition import KarnError, canonical, digest, load_candidate
from silverquillm.karn.execution import login_profile, run_benchmark
from silverquillm.karn.grader import ContainerGrader
from silverquillm.karn.host import DockerHost
from silverquillm.karn.login import NATIVE_PRESERVED, LoginProfile
from silverquillm.karn.login_pool import LoginPool
from silverquillm.karn.records import KarnRunRecord, RecordWritePendingError, write_record
from silverquillm.results_repo import RunRecordExistsError, iter_run_records

from .grader_fixtures import local_grader
from .retained_runs import building, clone_tree, rebase_options
from .scheduler_fixtures import ThreadWorker
from .test_karn_execution import FixtureHost, benchmark_data, options
from .test_karn_host import FIXTURES, FakeDocker, make_candidate

REPO = Path(__file__).resolve().parents[1]


def grade_locally(monkeypatch):
    """Runs, schedulers and recoveries grade through the local stand-in."""
    monkeypatch.setattr(
        ContainerGrader,
        "from_image",
        classmethod(lambda cls, reference=None, **kw: local_grader(**kw)),
    )
    monkeypatch.setattr(
        execution, "select_grader", lambda image_id, reference=None, **kw: local_grader(**kw)
    )
    monkeypatch.setattr(recovery, "legacy_grader", lambda reference=None, **kw: local_grader(**kw))


@pytest.fixture(autouse=True)
def _grade_without_docker(request, monkeypatch):
    if not request.node.get_closest_marker("integration"):
        grade_locally(monkeypatch)


@contextlib.contextmanager
def building_runs():
    """The environment a module-scoped template builds its runs in."""
    with building() as monkeypatch:
        grade_locally(monkeypatch)
        yield monkeypatch


def cloned_options(template, tmp_path):
    """A template's run cloned into this test's ``tmp_path``, as its run options."""
    clone_tree(template.root, tmp_path)
    return rebase_options(template.opts, template.root, tmp_path)


def batch(directory: Path, entries: int = 2) -> Path:
    directory.mkdir()
    spec = '[[runs]]\nbuild_output="fixture"\nconstruct="bare"\nbenchmark="example"\n'
    (directory / "trial.toml").write_text('format="karn-v5"\n' + spec * entries)
    return directory


def completed(**kwargs):
    return SimpleNamespace(
        run_id=kwargs["run_id"],
        run_metadata={"execution": {"status": "completed"}},
        candidate=SimpleNamespace(to_dict=dict),
    )


def scheduler(tmp_path, directory, **changes):
    return KarnScheduler(
        directory,
        bench_root=tmp_path,
        results_dir=tmp_path / "runs",
        results_repo=tmp_path / "records",
        state_root=tmp_path / "state",
        worker_factory=ThreadWorker,
        **{"replay_without_state": ["trial"], **changes},
    )


@pytest.mark.parametrize("created_run_directory", [True, False])
def test_interrupt_before_run_input_fails_the_row_and_the_batch_continues(
    tmp_path, monkeypatch, created_run_directory
):
    directory = batch(tmp_path / "batches")

    def interrupted(**kwargs):
        kwargs["on_login_selected"](None)
        kwargs["on_launch"]()
        if created_run_directory:
            (kwargs["results_dir"] / kwargs["run_id"]).mkdir(parents=True)
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        scheduler(tmp_path, directory, executor=interrupted).run_until_idle()
    state = json.loads((directory / "state/trial.json").read_text())
    assert [row["status"] for row in state["runs"]] == ["running"]
    abandoned = state["runs"][0]["run_id"]

    docker = FakeDocker()
    monkeypatch.setattr(
        recovery, "DockerHost", lambda **kwargs: SimpleNamespace(docker=docker, plugin_cache=None)
    )
    executed = []

    def execute(**kwargs):
        executed.append(kwargs["run_id"])
        return completed(**kwargs)

    assert scheduler(tmp_path, directory, executor=execute).run_until_idle() == 1
    state = json.loads((directory / "state/trial.json").read_text())
    assert [(row["status"], row.get("error")) for row in state["runs"]] == [
        ("failed", "interrupted_before_launch"),
        ("done", None),
    ]
    assert ("cleanup", "sq-run-" + abandoned, abandoned) in docker.commands
    assert executed == [state["runs"][1]["run_id"]]


def test_a_batch_entry_defers_a_busy_login_slot_without_consuming_the_entry(tmp_path):
    directory = batch(tmp_path / "batches", entries=1)
    opts = login_options(tmp_path / "fixture")
    (directory / "trial.toml").write_text(
        'format="karn-v5"\n[[runs]]\nbuild_output='
        + json.dumps(str(opts["build_output"]))
        + '\nconstruct="bare"\nbenchmark="example"\n'
    )
    with held_elsewhere(pool_slot(opts["state_root"])) as release:

        def execute(**kwargs):
            return run_benchmark(**kwargs, host=FixtureHost())

        runner = scheduler(opts["bench_root"], directory, executor=execute)
        runner.options["state_root"] = Path(opts["state_root"]).resolve()
        runner.options["login_poll_seconds"] = 0.05
        assert runner.run_until_idle() == 0
        assert json.loads((directory / "state/trial.json").read_text())["runs"] == []
        release()
    assert runner.run_until_idle() == 1
    state = json.loads((directory / "state/trial.json").read_text())
    assert [row["status"] for row in state["runs"]] == ["done"]


def test_batch_entries_select_their_grader_by_the_candidates_python(tmp_path, monkeypatch):
    from silverquillm.karn.grader import GraderError

    directory = batch(tmp_path / "batches", entries=2)
    opts = options(tmp_path / "fixture")
    (directory / "trial.toml").write_text(
        'format="karn-v5"\n'
        + (
            "[[runs]]\nbuild_output="
            + json.dumps(str(opts["build_output"]))
            + '\nconstruct="bare"\nbenchmark="example"\n'
        )
        * 2
    )
    selections = []

    def select(image_id, reference=None, **kwargs):
        selections.append((image_id, reference))
        if len(selections) == 1:
            raise GraderError("candidate_python_unsupported")
        return local_grader(candidate_python="3.14.4", **kwargs)

    monkeypatch.setattr(execution, "select_grader", select)
    runner = scheduler(
        opts["bench_root"],
        directory,
        executor=lambda **kwargs: run_benchmark(**kwargs, host=FixtureHost()),
        grader_image="custom-grader",
    )
    assert runner.run_until_idle() == 2
    state = json.loads((directory / "state/trial.json").read_text())
    assert [(row["status"], row.get("error")) for row in state["runs"]] == [
        ("failed", "candidate_python_unsupported"),
        ("done", None),
    ]
    assert not (opts["bench_root"] / "runs" / state["runs"][0]["run_id"]).exists()
    candidate = load_candidate(opts["build_output"], "bare", image_inspector=lambda r: {"Id": r})
    assert selections == [(candidate.image_id, "custom-grader")] * 2
    [(_, record)] = list(iter_run_records(opts["bench_root"] / "records"))
    assert record.run_metadata["grading_isolation"]["candidate_python"] == "3.14.4"


def test_recovery_grades_on_the_recorded_python_without_running_the_image(tmp_path, monkeypatch):
    from silverquillm.karn import grader as grader_module

    opts = options(tmp_path, grader=local_grader(candidate_python="3.14.4"))

    class Killed(FixtureHost):
        def run(self, *args, **kwargs):
            raise SystemExit(137)

    with pytest.raises(SystemExit):
        run_benchmark(**{**opts, "host": Killed()}, run_id="killed")
    inputs = json.loads((opts["results_dir"] / "killed/run-input.json").read_text())
    assert inputs["candidate_python"] == "3.14.4"
    docker = ContainerDocker(running=False)
    monkeypatch.setattr(
        recovery, "DockerHost", lambda **kwargs: SimpleNamespace(docker=docker, plugin_cache=None)
    )
    monkeypatch.setattr(
        grader_module, "candidate_python", lambda *a, **k: pytest.fail("recovery probed the image")
    )
    chosen = []

    def grader_for(python, reference=None, **kwargs):
        chosen.append((python, reference))
        return local_grader(candidate_python=python, **kwargs)

    monkeypatch.setattr(recovery, "grader_for", grader_for)
    record = recovery.recover_benchmark(
        run_id="killed",
        spec={},
        grader_image="custom-grader",
        **{key: opts[key] for key in ("bench_root", "results_dir", "results_repo", "state_root")},
    )
    assert chosen == [("3.14.4", "custom-grader")]
    assert record.run_metadata["grading_isolation"]["candidate_python"] == "3.14.4"
    assert record.run_metadata["grading_isolation"]["grader_python"] == "3.14"


def test_recovery_of_a_run_launched_before_versions_were_recorded_keeps_the_313_grader(
    tmp_path, monkeypatch, killed_direct_run
):
    opts = killed_direct_run
    inputs = json.loads((opts["results_dir"] / "killed/run-input.json").read_text())
    assert "candidate_python" not in inputs
    docker = ContainerDocker(running=False)
    monkeypatch.setattr(
        recovery, "DockerHost", lambda **kwargs: SimpleNamespace(docker=docker, plugin_cache=None)
    )
    references = []
    monkeypatch.setattr(
        recovery,
        "legacy_grader",
        lambda reference=None, **kw: references.append(reference) or local_grader(**kw),
    )
    record = recovery.recover_benchmark(
        run_id="killed",
        spec={},
        grader_image="custom-grader",
        **{key: opts[key] for key in ("bench_root", "results_dir", "results_repo", "state_root")},
    )
    assert references == ["custom-grader"]
    assert "candidate_python" not in record.run_metadata["grading_isolation"]


@pytest.mark.parametrize(("label", "accepted"), [("3.13", True), ("3.14", False), (None, False)])
def test_legacy_recovery_requires_a_grader_labeled_313(
    tmp_path, monkeypatch, label, accepted, killed_direct_run
):
    from silverquillm.karn import grader as grader_module
    from silverquillm.karn.grader import GraderError

    from .grader_fixtures import FIXTURE_IMAGE_ID, LocalDocker

    opts = killed_direct_run
    monkeypatch.setattr(
        recovery,
        "DockerHost",
        lambda **kwargs: SimpleNamespace(docker=ContainerDocker(running=False), plugin_cache=None),
    )

    class Labeled(LocalDocker):
        def image_python(self, reference):
            assert reference == FIXTURE_IMAGE_ID
            return label

    monkeypatch.setattr(grader_module, "DockerRunner", Labeled)
    monkeypatch.setattr(recovery, "legacy_grader", grader_module.legacy_grader)

    def recover():
        return recovery.recover_benchmark(
            run_id="killed",
            spec={},
            **{
                key: opts[key]
                for key in ("bench_root", "results_dir", "results_repo", "state_root")
            },
        )

    if accepted:
        record = recover()
        assert record.run_metadata["grading_isolation"]["grader_image_id"] == FIXTURE_IMAGE_ID
    else:
        with pytest.raises(GraderError, match="grader_python_mismatch"):
            recover()


@pytest.mark.parametrize("recorded", ["3.14", "3.14.4\n", 3.14, "3.14.4; rm", None])
def test_recovery_refuses_a_malformed_recorded_python(
    tmp_path, monkeypatch, recorded, killed_direct_run
):
    opts = killed_direct_run
    path = opts["results_dir"] / "killed/run-input.json"
    inputs = json.loads(path.read_text())
    path.write_text(json.dumps({**inputs, "candidate_python": recorded}))
    docker = ContainerDocker(running=False)
    monkeypatch.setattr(
        recovery, "DockerHost", lambda **kwargs: SimpleNamespace(docker=docker, plugin_cache=None)
    )
    with pytest.raises(KarnError, match="interrupted_run_input_invalid:candidate_python"):
        recovery.recover_benchmark(
            run_id="killed",
            spec={},
            **{
                key: opts[key]
                for key in ("bench_root", "results_dir", "results_repo", "state_root")
            },
        )


@contextlib.contextmanager
def held_elsewhere(profile):
    """Hold a slot's lock from another thread until the yielded ``release`` is called."""
    held, done = threading.Event(), threading.Event()

    def hold():
        with profile.exclusive():
            held.set()
            done.wait(30)

    thread = threading.Thread(target=hold)
    thread.start()
    held.wait()
    try:
        yield done.set
    finally:
        done.set()
        thread.join()


def test_a_direct_run_waits_for_a_busy_slot_then_names_the_slot_it_used(tmp_path):
    opts = login_options(tmp_path)
    constructs = Path(opts["build_output"]) / "constructs"
    shutil.copytree(constructs / "bare", constructs / "other")
    waited = []
    with held_elsewhere(pool_slot(opts["state_root"])) as release:

        def wait(message):
            waited.append(message)
            assert not Path(opts["results_dir"]).exists()
            release()

        record = run_benchmark(
            **{**opts, "construct": "other"}, login_poll_seconds=0.05, login_wait=wait
        )
    assert record.run_metadata["execution"]["status"] == "completed"
    assert waited == ["waiting for a login slot: all 1 usable karn-codex-login slots are busy"]
    # Another construct of the build takes the plugin's pool slot, and its run input names it.
    run_input = json.loads(
        (Path(opts["results_dir"]) / record.run_id / "run-input.json").read_text()
    )
    assert run_input["login"] == record.run_metadata["login_profile"] == "karn-codex-login/bare"
    assert login_profile(opts["state_root"], run_input["login"]).directory == (
        pool_slot(opts["state_root"]).directory
    )


def test_constructs_share_the_plugins_pool_and_take_any_free_slot(tmp_path):
    opts = login_options(tmp_path)
    constructs = Path(opts["build_output"]) / "constructs"
    shutil.copytree(constructs / "bare", constructs / "other")
    enroll(pool_slot(opts["state_root"], "second"))
    with pool_slot(opts["state_root"]).exclusive():
        record = run_benchmark(**{**opts, "construct": "other", "host": FixtureHost()})
    assert record.run_metadata["execution"]["status"] == "completed"
    assert record.run_metadata["login_profile"] == "karn-codex-login/second"
    run_input = json.loads(
        (Path(opts["results_dir"]) / record.run_id / "run-input.json").read_text()
    )
    assert run_input["login"] == "karn-codex-login/second"
    with pool_slot(opts["state_root"], "second").exclusive():
        pass


def test_a_run_without_a_login_plugin_selects_no_login_and_leaves_no_lock_file(plain_run):
    opts, record = plain_run.opts, plain_run.record
    run_input = json.loads(
        (Path(opts["results_dir"]) / record.run_id / "run-input.json").read_text()
    )
    assert run_input["login"] is None and record.run_metadata["login_profile"] is None
    assert not (Path(opts["state_root"]) / "logins").exists()
    repository = Path(opts["results_repo"])
    assert sorted(path.name for path in repository.iterdir()) == [
        "baselines",
        "results",
        "workspaces",
    ]
    for tree in ("results", "workspaces"):
        assert sorted(path.name for path in (repository / tree).iterdir()) == [
            record.candidate.hash
        ]
    assert [path.suffix for path in (repository / "baselines").iterdir()] == [".bundle"]
    with pytest.raises(RunRecordExistsError):
        write_record(repository, record, lock_seconds=0.1)


def test_record_write_times_out_and_the_scheduler_retries_it(tmp_path, monkeypatch):
    import fcntl

    from silverquillm.karn import records

    opts = options(tmp_path)
    monkeypatch.setattr(records, "RECORD_LOCK_SECONDS", 0.2)
    monkeypatch.setattr(
        records.write_record,
        "__kwdefaults__",
        {"lock_seconds": 0.2},
    )
    results = Path(opts["results_repo"]) / "results"
    results.mkdir(parents=True)
    holder = os.open(results, os.O_RDONLY | os.O_DIRECTORY)
    fcntl.flock(holder, fcntl.LOCK_EX)
    try:
        with pytest.raises(RecordWritePendingError) as pending:
            run_benchmark(**opts, run_id="pending")
    finally:
        os.close(holder)
    assert pending.value.record.run_id == "pending"
    assert (Path(opts["results_dir"]) / "pending/run-record.json").is_file()
    assert not list(iter_run_records(opts["results_repo"]))
    assert not any(path.name.startswith(".") for path in Path(opts["results_repo"]).iterdir())
    written = recovery.recover_benchmark(
        run_id="pending",
        spec={},
        **{key: opts[key] for key in ("bench_root", "results_dir", "results_repo", "state_root")},
    )
    assert written.run_id == "pending"
    assert [record.run_id for _, record in iter_run_records(opts["results_repo"])] == ["pending"]


def test_scheduler_marks_and_later_writes_a_pending_record(tmp_path, monkeypatch):
    directory = batch(tmp_path / "batches", entries=1)
    record = SimpleNamespace(
        run_id="x",
        run_metadata={"execution": {"status": "completed"}},
        candidate=SimpleNamespace(to_dict=dict),
    )

    def pending(**kwargs):
        raise RecordWritePendingError(record)

    scheduler(tmp_path, directory, executor=pending).run_until_idle()
    state = json.loads((directory / "state/trial.json").read_text())
    assert state["runs"][0]["record_write_pending"] is True
    assert state["runs"][0]["status"] == "done"
    retried = []
    scheduler(
        tmp_path,
        directory,
        executor=pending,
        recoverer=lambda **kwargs: retried.append(kwargs["run_id"]),
    ).run_until_idle()
    state = json.loads((directory / "state/trial.json").read_text())
    assert retried == [state["runs"][0]["run_id"]]
    assert "record_write_pending" not in state["runs"][0]
    assert "error" not in state["runs"][0]


# ---- native state ownership -------------------------------------------------------------


def login_candidate(tmp_path):
    return with_login_plugin(make_candidate(tmp_path))


def with_login_plugin(candidate):
    shutil.copytree(FIXTURES / "login-build/plugins", candidate.build_output / "plugins")
    manifest = json.loads(
        (candidate.build_output / "plugins/karn-codex-login-0.1.0/install.json").read_text()
    )["manifest"]
    candidate.runtime["plugins"] = [
        {
            "id": manifest["id"],
            "version": manifest["version"],
            "source": "catalog",
            "artifact": digest(canonical(manifest, ascii_only=True)),
        }
    ]
    candidate.definition_path.write_bytes(canonical(candidate.definition))
    return load_candidate(candidate.build_output, "bare", image_inspector=lambda ref: {"Id": ref})


def login_options(tmp_path, **changes):
    """Direct-run options whose construct carries the login plugin, so it selects its own login."""
    opts = options(tmp_path, **changes)
    with_login_plugin(
        load_candidate(opts["build_output"], "bare", image_inspector=lambda ref: {"Id": ref})
    )
    enroll(pool_slot(opts["state_root"]))
    return opts


def pool_slot(state_root, name="bare"):
    """A slot of the fixture plugin's login pool."""
    return LoginPool.of(state_root, "karn-codex-login").named_slot(name)


def enroll(profile):
    auth = canonical(
        {
            "tokens": {
                key: "synthetic-" + key
                for key in ("access_token", "refresh_token", "id_token", "account_id")
            }
        }
    )
    profile.set_secret(
        "login." + profile.name,
        canonical(
            {
                "format": 1,
                "revision": "a" * 32,
                "files": {"auth.json": base64.b64encode(auth).decode()},
            }
        ).decode(),
    )


class SessionDocker(FakeDocker):
    """Writes one native rollout, tagged with its run, into the mounted native home."""

    def command(self, *args, **kwargs):
        if args[0] == "create":
            self.native = next(
                part.split(",")[1].removeprefix("src=")
                for part in args
                if isinstance(part, str) and part.endswith("dst=/native")
            )
            self.run_id = next(
                part.split("=", 1)[1] for part in args if str(part).startswith("org.silverquillm")
            )
        if args[0] == "start":
            sessions = Path(self.native) / "sessions"
            sessions.mkdir(exist_ok=True)
            (sessions / f"rollout-{self.run_id}.jsonl").write_text(
                json.dumps(
                    {
                        "type": "session_meta",
                        "timestamp": "2026-09-26T00:00:00Z",
                        "payload": {"id": "thread-" + self.run_id, "cli_version": "0.153.4"},
                    }
                )
                + "\n"
            )
        return super().command(*args, **kwargs)


class DyingHost(DockerHost):
    """Emulates the runner process dying after launch: nothing after the start runs."""

    def _finish(self, *args):
        pass


def die_after_start(host):
    original = host.docker.command

    def command(*args, **kwargs):
        result = original(*args, **kwargs)
        if args[0] == "start":
            raise SystemExit(137)
        return result

    host.docker.command = command
    return host


@pytest.mark.skipif(sys.version_info[:2] != (3, 13), reason="pinned Plugin SDK needs 3.13")
def test_recovery_never_attributes_another_runs_native_sessions(tmp_path, monkeypatch):
    candidate = login_candidate(tmp_path)
    state = (tmp_path / "state").resolve()
    profile = pool_slot(state)
    enroll(profile)
    common = {
        "build_output": candidate.build_output,
        "construct": "bare",
        "benchmark_id": "example",
        "bench_root": benchmark_data(tmp_path / "data"),
        "results_dir": tmp_path / "runs",
        "results_repo": tmp_path / "records",
        "state_root": state,
    }

    def host():
        return die_after_start(
            DyingHost(
                docker=SessionDocker(), plugin_cache=state / "plugins", plugin_python=sys.executable
            )
        )

    for run_id in ("run-a", "run-b"):
        with pytest.raises(SystemExit):
            run_benchmark(**common, run_id=run_id, host=host())
    runs = (tmp_path / "runs").resolve()
    # Starting B settled A's stale login, preserving A's journal into A's own evidence first.
    assert (runs / "run-a/host" / NATIVE_PRESERVED / "sessions/rollout-run-a.jsonl").is_file()
    assert profile.pending()["run_id"] == "run-b"

    monkeypatch.setattr(
        recovery,
        "DockerHost",
        lambda **kwargs: DockerHost(docker=FakeDocker(), plugin_cache=state / "plugins"),
    )
    options = {key: common[key] for key in ("bench_root", "results_dir", "results_repo")}
    recovered = {}
    for run_id in ("run-a", "run-b"):
        recovered[run_id] = recovery.recover_benchmark(
            run_id=run_id, spec={}, state_root=state, **options
        )
        events = [
            json.loads(line)
            for line in (runs / run_id / "recovery-0/observations.events.jsonl")
            .read_text()
            .splitlines()
        ]
        assert {event["thread_id"] for event in events} == {"thread-" + run_id}
    assert profile.pending() is None
    assert not (profile.state / "work").exists()
    reasons = recovered["run-a"].run_metadata["measurements"]["usage"]["reasons"]
    assert "native_state_belongs_to_other_run" not in reasons


@pytest.mark.skipif(sys.version_info[:2] != (3, 13), reason="pinned Plugin SDK needs 3.13")
def test_recovery_without_its_own_native_state_marks_the_other_runs_ownership(
    tmp_path, monkeypatch
):
    candidate = login_candidate(tmp_path)
    state = (tmp_path / "state").resolve()
    profile = pool_slot(state)
    enroll(profile)
    common = {
        "build_output": candidate.build_output,
        "construct": "bare",
        "benchmark_id": "example",
        "bench_root": benchmark_data(tmp_path / "data"),
        "results_dir": tmp_path / "runs",
        "results_repo": tmp_path / "records",
        "state_root": state,
    }
    for run_id in ("run-a", "run-b"):
        with pytest.raises(SystemExit):
            run_benchmark(
                **common,
                run_id=run_id,
                host=die_after_start(
                    DyingHost(
                        docker=SessionDocker(),
                        plugin_cache=state / "plugins",
                        plugin_python=sys.executable,
                    )
                ),
            )
    # A's evidence was lost after B settled it; A must not borrow B's live state.
    shutil.rmtree((tmp_path / "runs/run-a/host") / NATIVE_PRESERVED)
    monkeypatch.setattr(
        recovery,
        "DockerHost",
        lambda **kwargs: DockerHost(docker=FakeDocker(), plugin_cache=state / "plugins"),
    )
    record = recovery.recover_benchmark(
        run_id="run-a",
        spec={},
        state_root=state,
        **{key: common[key] for key in ("bench_root", "results_dir", "results_repo")},
    )
    events = (tmp_path / "runs/run-a/recovery-0/observations.events.jsonl").read_text()
    assert "thread-run-b" not in events
    assert "native_state_belongs_to_other_run" in json.dumps(record.run_metadata["measurements"])
    # B's login and native state stay B's: A's recovery neither settles nor preserves them.
    assert profile.pending()["run_id"] == "run-b"
    assert not (tmp_path / "runs/run-b/host" / NATIVE_PRESERVED).exists()
    assert (profile.state / "work/sessions/rollout-run-b.jsonl").is_file()
    recovery.recover_benchmark(
        run_id="run-b",
        spec={},
        state_root=state,
        **{key: common[key] for key in ("bench_root", "results_dir", "results_repo")},
    )
    assert profile.pending() is None
    assert (tmp_path / "runs/run-b/host" / NATIVE_PRESERVED / "sessions").is_dir()


# ---- direct recovery command --------------------------------------------------------------


class ContainerDocker(FakeDocker):
    def __init__(self, running):
        super().__init__(running=running)
        self.cleaned = []

    def cleanup_run(self, container_name, run_id):
        self.cleaned.append(container_name)
        self.running = False


@pytest.fixture(scope="module")
def killed_template(tmp_path_factory):
    """A direct run killed during execution, built once."""
    root = tmp_path_factory.mktemp("killed")
    opts = options(root)

    class Killed(FixtureHost):
        def run(self, *args, **kwargs):
            raise SystemExit(137)

    with building_runs(), pytest.raises(SystemExit):
        run_benchmark(**{**opts, "host": Killed()}, run_id="killed")
    yield SimpleNamespace(root=root, opts=opts)
    shutil.rmtree(root, ignore_errors=True)


@pytest.fixture
def killed_direct_run(killed_template, tmp_path):
    return cloned_options(killed_template, tmp_path)


def invoke_recover(opts, *extra):
    from click.testing import CliRunner

    from silverquillm.cli import main

    return CliRunner().invoke(
        main,
        [
            "recover",
            "killed",
            "--bench-root",
            str(opts["bench_root"]),
            "--results-dir",
            str(opts["results_dir"]),
            "--results-repo",
            str(opts["results_repo"]),
            "--state-root",
            str(opts["state_root"]),
            *extra,
        ],
    )


def test_recover_command_refuses_a_running_container_then_recovers_once(
    tmp_path, monkeypatch, killed_direct_run
):
    opts = killed_direct_run
    docker = ContainerDocker(running=True)
    monkeypatch.setattr(
        recovery, "DockerHost", lambda **kwargs: SimpleNamespace(docker=docker, plugin_cache=None)
    )
    refused = invoke_recover(opts)
    assert refused.exit_code == 1 and "run_container_still_running" in refused.output
    assert not list(iter_run_records(opts["results_repo"]))

    # The image is gone: recovery must not inspect or run it.
    from silverquillm.karn import definition

    monkeypatch.setattr(
        definition,
        "inspect_image",
        lambda reference: pytest.fail("recovery inspected the candidate image"),
    )
    first = invoke_recover(opts, "--stop")
    assert first.exit_code == 0, first.output
    report = json.loads(first.output)
    assert report["run_id"] == "killed" and report["execution"] == "interrupted"
    assert docker.stopped and not docker.running
    records = list(iter_run_records(opts["results_repo"]))
    assert [record.run_id for _, record in records] == ["killed"]

    again = invoke_recover(opts, "--stop")
    assert again.exit_code == 0 and json.loads(again.output)["run_id"] == "killed"
    assert len(list(iter_run_records(opts["results_repo"]))) == 1


def test_recover_refuses_a_run_that_is_still_executing(tmp_path, killed_direct_run):
    from silverquillm.karn.execution import run_lock

    opts = killed_direct_run
    with (
        run_lock(Path(opts["results_dir"]).resolve() / "killed"),
        pytest.raises(KarnError, match="run_in_progress"),
    ):
        recovery.recover_benchmark(
            run_id="killed",
            spec={},
            **{
                key: opts[key]
                for key in ("bench_root", "results_dir", "results_repo", "state_root")
            },
        )


def test_recover_reports_a_run_that_never_launched(tmp_path, monkeypatch):
    opts = options(tmp_path)
    (Path(opts["results_dir"]) / "killed").mkdir(parents=True)
    docker = ContainerDocker(running=False)
    monkeypatch.setattr(
        recovery, "DockerHost", lambda **kwargs: SimpleNamespace(docker=docker, plugin_cache=None)
    )
    result = invoke_recover(opts)
    assert result.exit_code == 1
    assert json.loads(result.output) == {
        "execution": "interrupted_before_launch",
        "run_id": "killed",
    }


# ---- signals ----------------------------------------------------------------------------

SIGNAL_RUNNER = textwrap.dedent(
    """
    import pathlib, sys, time
    from silverquillm.karn import execution, provenance
    from silverquillm.karn.host import HostResult

    # The toy benchmark's bench root is a temporary directory, not this package's checkout.
    provenance.require_package_from = lambda bench_root: None

    marker = pathlib.Path(sys.argv[1])

    class BlockingHost:
        docker = None

        def preflight(self, candidate, budget_seconds):
            pass

        def run(self, candidate, workspace, evidence_dir, prompt, **kwargs):
            evidence_dir.mkdir(parents=True)
            result = HostResult(
                kwargs["run_id"], candidate.identity(), "fixture", str(workspace),
                str(evidence_dir), kwargs["budget_seconds"],
            )
            marker.write_text("started")
            try:
                while True:
                    time.sleep(0.05)
            except KeyboardInterrupt:
                # DockerHost.run stops and confirms the container on this path.
                result.status, result.workspace_stopped = "interrupted", True
                (marker.parent / "stopped").write_text("container stopped")
            kwargs["after_stop"](result, None)
            return result

    execution.DockerHost = lambda **kwargs: BlockingHost()
    from tests.grader_fixtures import local_grader
    execution.select_grader = lambda image_id, reference=None, **kwargs: local_grader(**kwargs)
    load = execution.load_candidate
    execution.load_candidate = lambda path, construct, **kwargs: load(
        path, construct, image_inspector=lambda reference: {"Id": reference}
    )
    from silverquillm.cli import main

    main(sys.argv[2:])
    """
)


@pytest.mark.parametrize("number", [signal.SIGTERM, signal.SIGHUP])
def test_terminating_signals_take_the_interrupted_path_and_write_a_record(tmp_path, number):
    opts = options(tmp_path)
    marker = tmp_path / "started"
    process = subprocess.Popen(
        [
            sys.executable,
            "-c",
            SIGNAL_RUNNER,
            str(marker),
            "run",
            "--build-output",
            str(opts["build_output"]),
            "--construct",
            "bare",
            "--benchmark",
            "example",
            "--bench-root",
            str(opts["bench_root"]),
            "--results-dir",
            str(opts["results_dir"]),
            "--results-repo",
            str(opts["results_repo"]),
            "--state-root",
            str(opts["state_root"]),
            # This checkout may be dirty.
            "--allow-dirty",
        ],
        cwd=REPO,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    deadline = time.monotonic() + 60
    while not marker.exists():
        assert process.poll() is None, process.communicate()
        assert time.monotonic() < deadline
        time.sleep(0.05)
    process.send_signal(number)
    output, errors = process.communicate(timeout=120)
    assert process.returncode == 130, errors.decode()
    assert (tmp_path / "stopped").read_text() == "container stopped"
    assert json.loads(output)["execution"] == "interrupted"
    records = list(iter_run_records(opts["results_repo"]))
    assert len(records) == 1
    assert records[0][1].run_metadata["execution"]["status"] == "interrupted"
    assert records[0][1].run_metadata["provenance"]["allow_dirty"] is True
    assert records[0][1].run_metadata["provenance"]["recipe_revision"] is None
    assert (
        "recipe_revision_unrecorded"
        not in records[0][1].run_metadata["provenance"]["dirty_reasons"]
    )


def test_signal_handlers_are_restored_and_repeats_do_not_abort_cleanup():
    from silverquillm.karn.interruption import terminate_as_interrupt

    before = signal.getsignal(signal.SIGTERM)
    cleaned = []
    with pytest.raises(KeyboardInterrupt), terminate_as_interrupt():
        try:
            os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(1)
        finally:
            os.kill(os.getpid(), signal.SIGTERM)
            cleaned.append(True)
    assert cleaned == [True]
    assert signal.getsignal(signal.SIGTERM) is before


# ---- preflight, telemetry selection, redaction, enrollment paths ---------------------------


class ProbeDocker(FakeDocker):
    def __init__(self, returncode):
        super().__init__()
        self.returncode = returncode

    def command(self, *args, **kwargs):
        self.commands.append(args)
        return SimpleNamespace(returncode=self.returncode, stdout=b"", stderr=b"")


@pytest.mark.parametrize("returncode", [0, 1])
def test_restricted_network_requires_python3_in_the_image_before_launch(tmp_path, returncode):
    candidate = make_candidate(tmp_path, network={"mode": "restricted", "https_hosts": []})
    docker = ProbeDocker(returncode)
    host = DockerHost(docker=docker)
    if returncode:
        with pytest.raises(KarnError, match="restricted_network_requires_python3"):
            host.preflight(candidate, 60)
    else:
        host.preflight(candidate, 60)
    (probe,) = docker.commands
    assert (
        probe[:4] == ("run", "--runtime", "runc", "--rm")
        and "none" in probe
        and candidate.image_id in probe
    )
    DockerHost(docker=ProbeDocker(1)).preflight(make_candidate(tmp_path / "open"), 60)


def test_run_refuses_an_unusable_host_before_creating_evidence(tmp_path):
    class Refusing(FixtureHost):
        def preflight(self, candidate, budget_seconds):
            raise KarnError("restricted_network_requires_python3")

    opts = options(tmp_path, host=Refusing())
    with pytest.raises(KarnError, match="restricted_network_requires_python3"):
        run_benchmark(**opts)
    assert not Path(opts["results_dir"]).exists()


def test_native_telemetry_is_explicit_with_a_documented_codex_home_fallback(tmp_path):
    from silverquillm.karn.batching import load_batch
    from silverquillm.karn.execution import select_native_telemetry

    plain = make_candidate(tmp_path / "plain")
    native = make_candidate(tmp_path / "native")
    native.runtime["environment"]["CODEX_HOME"] = "/native"
    assert select_native_telemetry(plain, "auto")["enabled"] is False
    assert select_native_telemetry(native, "auto") == {
        "requested": "auto",
        "enabled": True,
        "source": "native_home_heuristic",
        "adapter": "codex",
    }
    assert select_native_telemetry(native, "none")["enabled"] is False
    assert select_native_telemetry(native, "codex")["source"] == "operator"
    with pytest.raises(KarnError, match="native_telemetry_requires_codex_home"):
        select_native_telemetry(plain, "codex")
    claude = make_candidate(tmp_path / "claude")
    claude.runtime["environment"]["CLAUDE_CONFIG_DIR"] = "/native"
    assert select_native_telemetry(claude, "auto")["adapter"] == "claude"
    # The relay may be off, but the Claude transcripts are still the journals read.
    assert select_native_telemetry(claude, "none") == {
        "requested": "none",
        "enabled": False,
        "source": "operator",
        "adapter": "claude",
    }
    with pytest.raises(KarnError, match="native_telemetry_requires_claude_config_dir"):
        select_native_telemetry(native, "claude")
    claude.runtime["environment"]["CODEX_HOME"] = "/other"
    with pytest.raises(KarnError, match="native_telemetry_home_ambiguous"):
        select_native_telemetry(claude, "auto")
    record = run_benchmark(**options(tmp_path / "run"), native_telemetry="none")
    assert record.run_metadata["native_telemetry"]["requested"] == "none"
    spec = '[[runs]]\nbuild_output="b"\nconstruct="bare"\nbenchmark="example"\n'
    path = tmp_path / "telemetry.toml"
    path.write_text('format="karn-v5"\n' + spec + 'native_telemetry="codex"\n')
    assert load_batch(path)["runs"][0]["native_telemetry"] == "codex"
    path.write_text('format="karn-v5"\n' + spec + 'native_telemetry="always"\n')
    with pytest.raises(KarnError, match="invalid_karn_run_spec"):
        load_batch(path)


def test_a_run_spec_cannot_name_a_login(tmp_path):
    from silverquillm.karn.batching import load_batch

    path = tmp_path / "login.toml"
    path.write_text(
        'format="karn-v5"\n[[runs]]\nbuild_output="b"\nconstruct="bare"\nbenchmark="example"\n'
        'login="x"\n'
    )
    with pytest.raises(KarnError, match="^invalid_karn_run_spec:login.toml$"):
        load_batch(path)


@pytest.mark.parametrize(
    "slots, valid",
    [
        ("[6, 7, 8]", True),
        ("[1]", True),
        ("[]", False),
        ("[0]", False),
        ("[-1]", False),
        ("[2, 2]", False),
        ('["slot-2"]', False),
        ("[true]", False),
        ("[1.0]", False),
        ("3", False),
        # The last number whose slot-N fits a 64-character slot name, and the first that not.
        (f"[{10**59 - 1}]", True),
        (f"[{10**59}]", False),
    ],
)
def test_a_batch_may_name_the_login_slots_its_runs_take(tmp_path, slots, valid):
    from silverquillm.karn.batching import load_batch, slot_names
    from silverquillm.karn.login_pool import SLOT_NAME

    path = tmp_path / "slots.toml"
    path.write_text(
        f'format="karn-v5"\nslots={slots}\n'
        '[[runs]]\nbuild_output="b"\nconstruct="bare"\nbenchmark="example"\n'
    )
    if valid:
        names = slot_names(load_batch(path))
        assert names == tuple(f"slot-{n}" for n in json.loads(slots))
        assert all(SLOT_NAME.fullmatch(name) for name in names)
    else:
        with pytest.raises(KarnError, match="^invalid_batch_slots:slots.toml$"):
            load_batch(path)


def test_a_batch_without_slots_takes_any_slot(tmp_path):
    from silverquillm.karn.batching import load_batch, slot_names

    path = tmp_path / "any.toml"
    path.write_text(
        'format="karn-v5"\n[[runs]]\nbuild_output="b"\nconstruct="bare"\nbenchmark="example"\n'
    )
    assert slot_names(load_batch(path)) is None


def _grouped_batch(tmp_path, labels, slots=None):
    entry = '[[runs]]\nbuild_output="b"\nconstruct="bare"\nbenchmark="example"\n'
    path = tmp_path / "groups.toml"
    path.write_text(
        'format="karn-v5"\n'
        + (f"slots={slots}\n" if slots else "")
        + "".join(
            entry + (f'launch_group="{label}"\n' if label is not None else "") for label in labels
        )
    )
    return path


@pytest.mark.parametrize(
    "labels, slots, error",
    [
        (["p1", "p1", "p2", "p2", None], None, None),
        (["p1", "p1", "p1"], "[1, 2, 3]", None),
        (["p1", "p1", "p2", "p1"], None, "invalid_launch_group"),
        (["p1", None, "p1"], None, "invalid_launch_group"),
        (["p1"], None, "invalid_launch_group"),
        (["p1", "p1", "p1"], "[6, 7]", "invalid_launch_group"),
        (["-bad", "-bad"], None, "invalid_karn_run_spec"),
        (["", ""], None, "invalid_karn_run_spec"),
    ],
)
def test_a_launch_group_is_contiguous_and_fits_the_batchs_slots(tmp_path, labels, slots, error):
    from silverquillm.karn.batching import launch_group_members, load_batch

    path = _grouped_batch(tmp_path, labels, slots)
    if error is None:
        batch = load_batch(path)
        assert launch_group_members(batch, 0) == [i for i, l in enumerate(labels) if l == "p1"]
        assert launch_group_members(batch, len(labels) - 1) in ([len(labels) - 1], [0, 1, 2])
    else:
        with pytest.raises(KarnError, match=f"^{error}:groups.toml$"):
            load_batch(path)


def test_a_launch_group_is_broken_when_a_member_failed_without_running():
    from silverquillm.karn.batching import mark_broken_launch_groups

    def row(index, label, status, **extra):
        return {"index": index, "spec": {"launch_group": label}, "status": status, **extra}

    state = {
        "runs": [
            row(0, "ran", "done", execution_status="completed"),
            row(1, "ran", "failed", execution_status="failed"),
            row(2, "broke", "running"),
            row(3, "broke", "failed", error="interrupted_before_launch"),
            {"index": 4, "spec": {}, "status": "failed", "error": "x"},
        ]
    }
    mark_broken_launch_groups(state)
    assert [r.get("launch_group_broken") for r in state["runs"]] == [None, None, True, True, None]


def test_a_launch_group_is_identified_by_its_label_and_first_entry():
    from silverquillm.karn.batching import mark_broken_launch_groups

    def row(index, start, status, **extra):
        found = {"index": index, "spec": {"launch_group": "p"}, "status": status, **extra}
        if start is not None:
            found["launch_group_start"] = start
        return found

    state = {
        "runs": [
            row(0, None, "done", execution_status="completed"),
            row(1, None, "done", execution_status="completed"),
            row(2, 2, "done", execution_status="completed"),
            row(3, 2, "done", execution_status="completed"),
            row(4, 4, "running"),
            row(5, 4, "failed", error="worker_exited_before_launch"),
        ]
    }
    mark_broken_launch_groups(state)
    # Only the group starting at entry 4 broke; neither the legacy rows nor the pair at 2 did.
    assert [r.get("launch_group_broken") for r in state["runs"]] == [None] * 4 + [True, True]


def test_log_tail_redacts_a_secret_straddling_the_retention_boundary():
    from silverquillm.karn.docker import redacted_tail

    secret = b"refresh-token-value"
    payload = b"a" * 40 + secret + b"b" * 5
    for maximum in range(len(payload) + 2):
        tail = redacted_tail(payload, maximum, {secret})
        assert len(tail) <= maximum
        assert not any(secret[-size:] in tail for size in range(4, len(secret) + 1))
    assert redacted_tail(payload, 20, {secret}) == b"b" * 5
    assert redacted_tail(payload, 64, {secret}).endswith(b"[REDACTED]" + b"b" * 5)


def test_enrollment_resolves_a_symlinked_state_root(tmp_path, monkeypatch):
    from click.testing import CliRunner

    from silverquillm.cli import main
    from silverquillm.karn import commands

    candidate = login_candidate(tmp_path)
    real = tmp_path / "real-state"
    real.mkdir()
    linked = tmp_path / "linked-state"
    linked.symlink_to(real)
    caches, profiles = [], []

    class Recorder:
        def __init__(self, *, plugin_cache):
            caches.append(plugin_cache)

        def enroll_login(self, profile, artifact):
            profiles.append(profile)
            return 0

    monkeypatch.setattr(commands, "DockerHost", Recorder)
    monkeypatch.setattr(
        commands,
        "load_candidate",
        lambda path, construct: load_candidate(
            path, construct, image_inspector=lambda ref: {"Id": ref}
        ),
    )
    result = CliRunner().invoke(
        main,
        [
            "login",
            "--build-output",
            str(candidate.build_output),
            "--construct",
            "bare",
            "--state-root",
            str(linked),
        ],
    )
    assert result.exit_code == 0, result.output
    assert caches == [real.resolve() / "plugins"]
    assert [(p.directory, p.name) for p in profiles] == [
        (real.resolve() / "logins/karn-codex-login/slot-1", "slot-1")
    ]


def login_command(tmp_path, monkeypatch, *, stores=True, status=0):
    """Invoke ``silverquillm login`` with a host that records, and optionally stores, logins."""
    from click.testing import CliRunner

    from silverquillm.cli import main
    from silverquillm.karn import commands

    candidate = login_candidate(tmp_path)
    enrolled = []

    class Recorder:
        def __init__(self, *, plugin_cache):
            pass

        def enroll_login(self, profile, artifact):
            enrolled.append(profile.name)
            if stores:
                enroll(profile)
            return status

    monkeypatch.setattr(commands, "DockerHost", Recorder)
    monkeypatch.setattr(
        commands,
        "load_candidate",
        lambda path, construct: load_candidate(
            path, construct, image_inspector=lambda ref: {"Id": ref}
        ),
    )

    def invoke(*extra):
        return CliRunner().invoke(
            main,
            [
                "login",
                "--build-output",
                str(candidate.build_output),
                "--construct",
                "bare",
                "--state-root",
                str(tmp_path / "state"),
                *extra,
            ],
        )

    return invoke, enrolled


def test_login_enrolls_new_slots_or_reenrolls_a_named_one(tmp_path, monkeypatch):
    invoke, enrolled = login_command(tmp_path, monkeypatch)
    for extra in ((), (), ("--slot", "slot-1")):
        result = invoke(*extra)
        assert result.exit_code == 0, result.output
    assert enrolled == ["slot-1", "slot-2", "slot-1"]
    pool = LoginPool.of(tmp_path / "state", "karn-codex-login")
    assert pool.enrolled() == ["slot-1", "slot-2"]


def test_a_failed_new_enrollment_leaves_no_slot_but_a_named_one_stays(tmp_path, monkeypatch):
    invoke, _ = login_command(tmp_path, monkeypatch, stores=False, status=1)
    assert invoke().exit_code == 1
    assert invoke("--slot", "mine").exit_code == 1
    pool = LoginPool.of(tmp_path / "state", "karn-codex-login")
    assert sorted(p.name for p in pool.root.iterdir() if not p.name.startswith(".")) == ["mine"]
    assert pool.enrolled() == []


def legacy_login(state_root, construct="bare"):
    """A per-construct login enrolled before pools existed; enrollment always took its lock."""
    legacy = LoginProfile(Path(state_root).resolve() / "logins" / construct, construct)
    with legacy.exclusive():
        enroll(legacy)
    return legacy


def test_login_adopts_a_named_legacy_login_into_the_builds_plugin_pool(tmp_path, monkeypatch):
    invoke, enrolled = login_command(tmp_path, monkeypatch)
    legacy = legacy_login(tmp_path / "state")
    result = invoke("--adopt", "bare")
    assert result.exit_code == 0, result.output
    assert "Adopted login slot karn-codex-login/bare" in result.output
    assert enrolled == []
    assert not legacy.directory.exists()
    assert LoginPool.of(tmp_path / "state", "karn-codex-login").enrolled() == ["bare"]
    assert invoke("--adopt", "bare").exit_code == 1
    assert invoke("--adopt", "bare", "--slot", "x").exit_code == 1


def test_a_run_never_adopts_a_legacy_login_by_itself(tmp_path):
    opts = options(tmp_path)
    with_login_plugin(
        load_candidate(opts["build_output"], "bare", image_inspector=lambda ref: {"Id": ref})
    )
    legacy = legacy_login(opts["state_root"])
    with pytest.raises(KarnError, match="login_pool_empty:karn-codex-login"):
        run_benchmark(**opts)
    assert legacy.directory.exists()
    assert not Path(opts["results_dir"]).exists()


def test_a_batch_entry_interrupted_before_a_slot_claim_stays_pending(tmp_path):
    directory = batch(tmp_path / "batches", entries=1)
    opts = login_options(tmp_path / "fixture")
    (directory / "trial.toml").write_text(
        'format="karn-v5"\n[[runs]]\nbuild_output='
        + json.dumps(str(opts["build_output"]))
        + '\nconstruct="bare"\nbenchmark="example"\n'
    )

    def execute(**kwargs):
        raise KeyboardInterrupt

    runner = scheduler(opts["bench_root"], directory, executor=execute)
    runner.options["state_root"] = Path(opts["state_root"]).resolve()
    with held_elsewhere(pool_slot(opts["state_root"])), pytest.raises(KeyboardInterrupt):
        runner.run_until_idle()
    state = json.loads((directory / "state/trial.json").read_text())
    assert state["runs"] == []
    runner = scheduler(
        opts["bench_root"],
        directory,
        executor=lambda **kwargs: run_benchmark(**kwargs, host=FixtureHost()),
    )
    runner.options["state_root"] = Path(opts["state_root"]).resolve()
    assert runner.run_until_idle() == 1
    state = json.loads((directory / "state/trial.json").read_text())
    assert [row["status"] for row in state["runs"]] == ["done"]


def pooled_batch(directory, build_output, entries=2):
    """A batch whose entries use the fixture's login plugin."""
    spec = (
        "[[runs]]\nbuild_output="
        + json.dumps(str(build_output))
        + '\nconstruct="bare"\nbenchmark="example"\n'
    )
    (directory / "pooled.toml").write_text('format="karn-v5"\n' + spec * entries)


def test_an_unusable_pool_defers_only_its_batch_and_other_batches_run(tmp_path):
    directory = batch(tmp_path / "batches", entries=1)
    opts = options(tmp_path / "fixture")
    with_login_plugin(
        load_candidate(opts["build_output"], "bare", image_inspector=lambda ref: {"Id": ref})
    )
    pooled_batch(directory, opts["build_output"])
    executed = []

    def execute(**kwargs):
        if kwargs["build_output"] == Path(opts["build_output"]):
            return run_benchmark(**kwargs, host=FixtureHost())
        executed.append(kwargs["run_id"])
        return completed(**kwargs)

    runner = scheduler(
        opts["bench_root"], directory, executor=execute, replay_without_state=["trial", "pooled"]
    )
    runner.options["state_root"] = Path(opts["state_root"]).resolve()
    assert runner.run_until_idle() == 1
    assert json.loads((directory / "state/pooled.json").read_text())["runs"] == []
    trial = json.loads((directory / "state/trial.json").read_text())
    assert [row["status"] for row in trial["runs"]] == ["done"]
    assert "pooled: login_pool_empty:karn-codex-login; entries stay pending" in runner.warnings

    # Nothing else can run, so a one-shot pass reports the pool as its error.
    with pytest.raises(KarnError, match="login_pool_empty:karn-codex-login"):
        runner.run_until_idle()
    # Once a login is enrolled, the next pass runs the deferred entries.
    enroll(pool_slot(opts["state_root"]))
    assert runner.run_until_idle() == 2
    pooled = json.loads((directory / "state/pooled.json").read_text())
    assert [row["status"] for row in pooled["runs"]] == ["done", "done"]


def test_a_pool_of_only_damaged_logins_starts_no_batch_entry(tmp_path):
    directory = tmp_path / "batches"
    directory.mkdir()
    opts = options(tmp_path / "fixture")
    with_login_plugin(
        load_candidate(opts["build_output"], "bare", image_inspector=lambda ref: {"Id": ref})
    )
    pooled_batch(directory, opts["build_output"])
    damaged = pool_slot(opts["state_root"])
    enroll(damaged)
    (damaged.directory / "secret.json").write_text("{")
    launched = []

    def execute(**kwargs):
        launch = kwargs.pop("on_launch")
        return run_benchmark(
            **kwargs, host=FixtureHost(), on_launch=lambda: (launched.append(1), launch())
        )

    runner = scheduler(
        opts["bench_root"], directory, executor=execute, replay_without_state=["pooled"]
    )
    runner.options["state_root"] = Path(opts["state_root"]).resolve()
    with pytest.raises(KarnError, match="login_pool_unusable:karn-codex-login"):
        runner.run_until_idle()
    assert json.loads((directory / "state/pooled.json").read_text())["runs"] == []
    assert launched == [] and not Path(opts["results_dir"]).exists()
    assert "pooled: login_pool_unusable:karn-codex-login; entries stay pending" in runner.warnings
    assert (damaged.directory / "secret.json").read_text() == "{"


def test_serve_keeps_polling_while_a_pool_is_unusable(tmp_path, monkeypatch):
    directory = tmp_path / "batches"
    directory.mkdir()
    opts = options(tmp_path / "fixture")
    with_login_plugin(
        load_candidate(opts["build_output"], "bare", image_inspector=lambda ref: {"Id": ref})
    )
    pooled_batch(directory, opts["build_output"], entries=1)
    runner = scheduler(
        opts["bench_root"],
        directory,
        executor=lambda **kwargs: run_benchmark(**kwargs, host=FixtureHost()),
        replay_without_state=["pooled"],
    )
    runner.options["state_root"] = Path(opts["state_root"]).resolve()
    passes = []

    def sleep(seconds):
        passes.append(seconds)
        if len(passes) == 1:
            enroll(pool_slot(opts["state_root"]))
        else:
            raise StopIteration

    monkeypatch.setattr(runner, "_pause", sleep)
    with pytest.raises(StopIteration):
        runner.serve(poll_seconds=0.01)
    pooled = json.loads((directory / "state/pooled.json").read_text())
    assert [row["status"] for row in pooled["runs"]] == ["done"]


def test_a_vanished_new_slot_does_not_mask_the_enrollment_error(tmp_path, monkeypatch):
    from click.testing import CliRunner

    from silverquillm.cli import main
    from silverquillm.karn import commands

    candidate = login_candidate(tmp_path)

    class Failing:
        def __init__(self, *, plugin_cache):
            pass

        def enroll_login(self, profile, artifact):
            shutil.rmtree(profile.directory)
            raise KarnError("login_plugin:setup_failed")

    monkeypatch.setattr(commands, "DockerHost", Failing)
    monkeypatch.setattr(
        commands,
        "load_candidate",
        lambda path, construct: load_candidate(
            path, construct, image_inspector=lambda ref: {"Id": ref}
        ),
    )
    result = CliRunner().invoke(
        main,
        [
            "login",
            "--build-output",
            str(candidate.build_output),
            "--construct",
            "bare",
            "--state-root",
            str(tmp_path / "state"),
        ],
    )
    assert result.exit_code == 1
    assert "login_plugin:setup_failed" in result.output


@pytest.fixture
def python_image():
    checked = subprocess.run(
        ["docker", "image", "inspect", "python:3.13-slim"], capture_output=True, check=False
    )
    if checked.returncode:
        pytest.skip("requires already available python:3.13-slim; tests do not pull")
    return json.loads(checked.stdout)[0]["Id"]


@pytest.mark.integration
@pytest.mark.skipif(sys.version_info[:2] != (3, 13), reason="pinned Plugin SDK needs 3.13")
def test_real_killed_direct_run_is_recovered_once_by_command(tmp_path, python_image):
    import uuid

    from click.testing import CliRunner

    from silverquillm.cli import main

    candidate = make_candidate(
        tmp_path,
        image=python_image,
        main=[
            "python3",
            "-c",
            "import pathlib, time; pathlib.Path('/workspace/partial.py').write_text('x'); time.sleep(300)",
        ],
    )
    shutil.copytree(FIXTURES / "login-build/plugins", candidate.build_output / "plugins")
    manifest = json.loads(
        (candidate.build_output / "plugins/karn-codex-login-0.1.0/install.json").read_text()
    )["manifest"]
    candidate.runtime["plugins"] = [
        {
            "id": manifest["id"],
            "version": manifest["version"],
            "source": "catalog",
            "artifact": digest(canonical(manifest, ascii_only=True)),
        }
    ]
    candidate.definition_path.write_bytes(canonical(candidate.definition))
    state = (tmp_path / "state").resolve()
    profile = pool_slot(state)
    enroll(profile)
    run_id = "killed-" + uuid.uuid4().hex[:12]
    name = "sq-run-" + run_id
    opts = {
        "bench_root": benchmark_data(tmp_path / "data"),
        "results_dir": tmp_path / "runs",
        "results_repo": tmp_path / "records",
        "state_root": state,
    }
    try:
        with pytest.raises(SystemExit):
            run_benchmark(
                **opts,
                build_output=candidate.build_output,
                construct="bare",
                benchmark_id="example",
                budget_seconds=300,
                run_id=run_id,
                host=die_after_start(
                    DyingHost(plugin_cache=state / "plugins", plugin_python=sys.executable)
                ),
            )
        inspected = subprocess.run(
            ["docker", "inspect", "-f", "{{.State.Running}}", name],
            capture_output=True,
            text=True,
            check=False,
        )
        assert inspected.stdout.strip() == "true"
        assert profile.pending()["run_id"] == run_id

        def recover(*extra):
            arguments = ["recover", run_id, *extra]
            for key, value in opts.items():
                arguments += ["--" + key.replace("_", "-"), str(value)]
            return CliRunner().invoke(main, arguments)

        refused = recover()
        assert refused.exit_code == 1 and "run_container_still_running" in refused.output
        first = recover("--stop")
        assert first.exit_code == 0, first.output
        assert json.loads(first.output)["run_id"] == run_id
        gone = subprocess.run(["docker", "inspect", name], capture_output=True, check=False)
        assert gone.returncode != 0
        assert profile.pending() is None and not (profile.state / "work").exists()
        second = recover("--stop")
        assert second.exit_code == 0 and json.loads(second.output)["run_id"] == run_id
        assert [record.run_id for _, record in iter_run_records(opts["results_repo"])] == [run_id]
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, check=False)


def test_login_is_released_before_grading(tmp_path):
    from silverquillm.evaluator import FullEvalResult

    opts = login_options(tmp_path)
    profile = pool_slot(Path(opts["state_root"]).resolve())
    acquired = []

    def evaluator(*args, **kwargs):
        with profile.exclusive():
            acquired.append(True)
        return FullEvalResult()

    run_benchmark(**opts, evaluator=evaluator)
    assert acquired == [True]


@pytest.mark.parametrize("failure", [RuntimeError("boom"), KarnError("invalid_canonical_json")])
def test_an_unrecoverable_row_fails_and_the_scheduler_continues(tmp_path, failure):
    directory = batch(tmp_path / "batches")

    def interrupted(**kwargs):
        kwargs["on_login_selected"](None)
        kwargs["on_launch"]()
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        scheduler(tmp_path, directory, executor=interrupted).run_until_idle()

    def broken(**kwargs):
        raise failure

    executed = []

    def execute(**kwargs):
        executed.append(kwargs["run_id"])
        return completed(**kwargs)

    assert scheduler(tmp_path, directory, executor=execute, recoverer=broken).run_until_idle() == 1
    state = json.loads((directory / "state/trial.json").read_text())
    expected = "recovery_failed:" + (
        str(failure) if isinstance(failure, KarnError) else "RuntimeError"
    )
    assert [(row["status"], row.get("error")) for row in state["runs"]] == [
        ("failed", expected),
        ("done", None),
    ]
    assert executed == [state["runs"][1]["run_id"]]


def test_a_recoverer_interrupt_still_propagates(tmp_path):
    directory = batch(tmp_path / "batches")

    def interrupted(**kwargs):
        kwargs["on_login_selected"](None)
        kwargs["on_launch"]()
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        scheduler(tmp_path, directory, executor=interrupted).run_until_idle()

    def interrupted_recovery(**kwargs):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        scheduler(tmp_path, directory, recoverer=interrupted_recovery).run_until_idle()
    state = json.loads((directory / "state/trial.json").read_text())
    assert [row["status"] for row in state["runs"]] == ["running"]


# ---- authentication settlement on recovery ------------------------------------------------


def published_bytes(results_repo: Path) -> dict:
    return {
        str(path.relative_to(results_repo)): path.read_bytes()
        for path in sorted(Path(results_repo).rglob("*.json"))
    }


class RecoveryDocker(FakeDocker):
    """Recovery must never launch a workload or need the candidate image."""

    def inspect_image(self, reference):
        raise AssertionError("recovery inspected the candidate image")

    def stop_and_confirm(self, name, run_id):
        self.commands.append(("stop", name, run_id))
        super().stop_and_confirm(name, run_id)


def failing_harvest(monkeypatch):
    from silverquillm.karn import login as login_module

    original = login_module.PluginProcess.invoke

    def invoke(self, hook, *args):
        if hook == "after_container_exit":
            raise KarnError("plugin_harvest_failed")
        return original(self, hook, *args)

    monkeypatch.setattr(login_module.PluginProcess, "invoke", invoke)


def harvest_failed_run(tmp_path, *, run_id="run-a", hold_records=False):
    """A completed, stopped run whose login harvest failed, leaving the profile pending."""
    candidate = login_candidate(tmp_path)
    state = (tmp_path / "state").resolve()
    profile = pool_slot(state)
    enroll(profile)
    common = {
        "bench_root": benchmark_data(tmp_path / "data"),
        "results_dir": tmp_path / "runs",
        "results_repo": tmp_path / "records",
        "state_root": state,
    }
    with pytest.MonkeyPatch.context() as patch:
        failing_harvest(patch)
        record = run_benchmark(
            **common,
            build_output=candidate.build_output,
            construct="bare",
            benchmark_id="example",
            run_id=run_id,
            host=DockerHost(
                docker=SessionDocker(), plugin_cache=state / "plugins", plugin_python=sys.executable
            ),
        )
    assert record.run_metadata["execution"]["workspace_stopped"]
    assert "login_harvest_failed" in record.run_metadata["execution"]["observation_errors"]
    assert profile.pending()["run_id"] == run_id
    # Recovery settles exactly the slot the run input names.
    run_input = json.loads((tmp_path / "runs" / run_id / "run-input.json").read_text())
    assert run_input["login"] == "karn-codex-login/bare"
    return SimpleNamespace(
        candidate=candidate, profile=profile, common=common, record=record, run_id=run_id
    )


@pytest.fixture(scope="module")
def harvest_failed_template(tmp_path_factory):
    """``harvest_failed_run``, built once."""
    root = tmp_path_factory.mktemp("harvest-failed")
    with building_runs():
        harvest_failed_run(root)
    yield root
    shutil.rmtree(root, ignore_errors=True)


@pytest.fixture
def harvest_failed(harvest_failed_template, tmp_path):
    """A clone of the harvest-failed run in this test's ``tmp_path``, as ``harvest_failed_run``
    returns it."""
    clone_tree(harvest_failed_template, tmp_path)
    state = (tmp_path / "state").resolve()
    retained = json.loads((tmp_path / "runs/run-a/run-record.json").read_text())
    return SimpleNamespace(
        candidate=load_candidate(
            tmp_path / "build", "bare", image_inspector=lambda ref: {"Id": ref}
        ),
        profile=pool_slot(state),
        common={
            "bench_root": tmp_path / "data",
            "results_dir": tmp_path / "runs",
            "results_repo": tmp_path / "records",
            "state_root": state,
        },
        record=KarnRunRecord(retained["manifest"], retained["scores"]),
        run_id="run-a",
    )


def recovery_docker(monkeypatch, state):
    docker = RecoveryDocker()
    monkeypatch.setattr(
        recovery,
        "DockerHost",
        lambda **kwargs: DockerHost(docker=docker, plugin_cache=state / "plugins"),
    )
    return docker


def recover_run_id(run, run_id=None):
    return recovery.recover_benchmark(run_id=run_id or run.run_id, spec={}, **run.common)


@pytest.mark.skipif(sys.version_info[:2] != (3, 13), reason="pinned Plugin SDK needs 3.13")
def test_recovery_settles_a_published_runs_failed_harvest_once_without_replay(
    tmp_path, monkeypatch, harvest_failed
):
    run = harvest_failed
    published = published_bytes(run.common["results_repo"])
    docker = recovery_docker(monkeypatch, run.common["state_root"])
    first = recover_run_id(run)
    assert first.run_id == run.run_id and first.manifest == run.record.manifest
    assert run.profile.pending() is None
    assert not (run.profile.state / "work").exists()
    preserved = tmp_path / "runs" / run.run_id / "host" / NATIVE_PRESERVED
    assert (preserved / f"sessions/rollout-{run.run_id}.jsonl").is_file()
    assert published_bytes(run.common["results_repo"]) == published
    assert not {"create", "start"} & {command[0] for command in docker.commands}
    second = recover_run_id(run)
    assert second.manifest == first.manifest
    assert published_bytes(run.common["results_repo"]) == published


@pytest.mark.skipif(sys.version_info[:2] != (3, 13), reason="pinned Plugin SDK needs 3.13")
def test_recovery_settles_and_publishes_a_retained_only_record(tmp_path, monkeypatch):
    import fcntl

    from silverquillm.karn import records

    monkeypatch.setattr(records.write_record, "__kwdefaults__", {"lock_seconds": 0.2})
    results = tmp_path / "records/results"
    results.mkdir(parents=True)
    holder = os.open(results, os.O_RDONLY | os.O_DIRECTORY)
    fcntl.flock(holder, fcntl.LOCK_EX)
    try:
        with pytest.raises(RecordWritePendingError):
            harvest_failed_run(tmp_path)
    finally:
        os.close(holder)
    profile = pool_slot((tmp_path / "state").resolve())
    assert profile.pending()["run_id"] == "run-a"
    assert not list(iter_run_records(tmp_path / "records"))
    recovery_docker(monkeypatch, (tmp_path / "state").resolve())
    retained = json.loads((tmp_path / "runs/run-a/run-record.json").read_text())
    record = recovery.recover_benchmark(
        run_id="run-a",
        spec={},
        bench_root=tmp_path / "data",
        results_dir=tmp_path / "runs",
        results_repo=tmp_path / "records",
        state_root=tmp_path / "state",
    )
    assert record.manifest == retained["manifest"]
    assert [r.run_id for _, r in iter_run_records(tmp_path / "records")] == ["run-a"]
    assert profile.pending() is None


@pytest.mark.skipif(sys.version_info[:2] != (3, 13), reason="pinned Plugin SDK needs 3.13")
def test_recovery_uses_the_retained_plugin_after_the_build_and_cache_change(
    tmp_path, monkeypatch, harvest_failed
):
    run = harvest_failed
    shutil.rmtree(run.candidate.build_output / "plugins")
    shutil.rmtree(run.common["state_root"] / "plugins")
    recovery_docker(monkeypatch, run.common["state_root"])
    recover_run_id(run)
    assert run.profile.pending() is None


@pytest.mark.skipif(sys.version_info[:2] != (3, 13), reason="pinned Plugin SDK needs 3.13")
def test_a_failed_settlement_keeps_the_login_pending_and_is_reported(
    tmp_path, monkeypatch, harvest_failed
):
    from click.testing import CliRunner

    from silverquillm.cli import main

    run = harvest_failed
    published = published_bytes(run.common["results_repo"])
    journal = run.profile.pending()
    recovery_docker(monkeypatch, run.common["state_root"])
    with pytest.MonkeyPatch.context() as patch:
        failing_harvest(patch)
        with pytest.raises(recovery.LoginSettlementPendingError) as pending:
            recover_run_id(run)
        arguments = ["recover", run.run_id]
        for key, value in run.common.items():
            arguments += ["--" + key.replace("_", "-"), str(value)]
        reported = CliRunner().invoke(main, arguments)
    assert pending.value.record.manifest == run.record.manifest
    assert "login_harvest_pending" in str(pending.value) or "plugin_harvest_failed" in str(
        pending.value
    )
    assert reported.exit_code == 1 and "login_settlement_pending" in reported.output
    assert run.profile.pending() == journal
    assert published_bytes(run.common["results_repo"]) == published
    # A plugin other than the one this run used is refused, never substituted.
    run.profile.journal({**journal, "plugin_artifact": "sha256:" + "0" * 64})
    with pytest.raises(recovery.LoginSettlementPendingError, match="requires_previous_plugin"):
        recover_run_id(run)
    run.profile.journal(journal)
    recover_run_id(run)
    assert run.profile.pending() is None
    assert published_bytes(run.common["results_repo"]) == published


@pytest.mark.skipif(sys.version_info[:2] != (3, 13), reason="pinned Plugin SDK needs 3.13")
def test_a_busy_login_leaves_settlement_pending_without_changing_the_record(
    tmp_path, monkeypatch, harvest_failed
):
    run = harvest_failed
    published = published_bytes(run.common["results_repo"])
    journal = run.profile.pending()
    recovery_docker(monkeypatch, run.common["state_root"])
    with (
        run.profile.exclusive(),
        pytest.raises(recovery.LoginSettlementPendingError, match="login_in_use"),
    ):
        recover_run_id(run)
    assert run.profile.pending() == journal
    assert published_bytes(run.common["results_repo"]) == published
    recover_run_id(run)
    assert run.profile.pending() is None


@pytest.mark.skipif(sys.version_info[:2] != (3, 13), reason="pinned Plugin SDK needs 3.13")
def test_any_settlement_failure_still_publishes_the_retained_record(
    tmp_path, monkeypatch, held_records
):
    held_records.hold()
    with pytest.raises(RecordWritePendingError):
        harvest_failed_run(tmp_path)
    held_records.release()
    profile = pool_slot((tmp_path / "state").resolve())
    journal = profile.pending()
    recovery_docker(monkeypatch, (tmp_path / "state").resolve())

    def timed_out(*args, **kwargs):
        raise subprocess.TimeoutExpired("pip", 180)

    monkeypatch.setattr(recovery, "install_plugin", timed_out)
    with pytest.raises(recovery.LoginSettlementPendingError, match="TimeoutExpired") as pending:
        recovery.recover_benchmark(
            run_id="run-a",
            spec={},
            bench_root=tmp_path / "data",
            results_dir=tmp_path / "runs",
            results_repo=tmp_path / "records",
            state_root=tmp_path / "state",
        )
    assert [r.run_id for _, r in iter_run_records(tmp_path / "records")] == ["run-a"]
    assert pending.value.record.run_id == "run-a"
    assert profile.pending() == journal


@pytest.mark.skipif(sys.version_info[:2] != (3, 13), reason="pinned Plugin SDK needs 3.13")
def test_a_status_failure_after_settlement_is_not_reported_as_pending(
    tmp_path, monkeypatch, harvest_failed
):
    from silverquillm.karn import login as login_module

    run = harvest_failed
    recovery_docker(monkeypatch, run.common["state_root"])

    def unavailable(self):
        raise KarnError("plugin_status_unavailable")

    monkeypatch.setattr(login_module.PluginProcess, "status", unavailable)
    recover_run_id(run)
    assert run.profile.pending() is None


@pytest.mark.skipif(sys.version_info[:2] != (3, 13), reason="pinned Plugin SDK needs 3.13")
def test_recovery_leaves_another_runs_pending_login_alone(tmp_path, monkeypatch, harvest_failed):
    run = harvest_failed
    recovery_docker(monkeypatch, run.common["state_root"])
    recover_run_id(run)
    with pytest.raises(SystemExit):
        run_benchmark(
            **run.common,
            build_output=run.candidate.build_output,
            construct="bare",
            benchmark_id="example",
            run_id="run-b",
            host=die_after_start(
                DyingHost(
                    docker=SessionDocker(),
                    plugin_cache=run.common["state_root"] / "plugins",
                    plugin_python=sys.executable,
                )
            ),
        )
    journal = run.profile.pending()
    assert journal["run_id"] == "run-b"
    docker = recovery_docker(monkeypatch, run.common["state_root"])
    recover_run_id(run)
    assert run.profile.pending() == journal
    assert not (tmp_path / "runs/run-b/host" / NATIVE_PRESERVED).exists()
    assert (run.profile.state / "work/sessions/rollout-run-b.jsonl").is_file()
    assert not any(command[1:] == ("sq-run-run-b", "run-b") for command in docker.commands)


# ---- scheduler publication retries --------------------------------------------------------


@pytest.fixture
def held_records(tmp_path, monkeypatch):
    """Take the results lock, as a concurrent writer would, until the test releases it."""
    import fcntl

    from silverquillm.karn import records

    monkeypatch.setattr(records.write_record, "__kwdefaults__", {"lock_seconds": 0.2})
    results = tmp_path / "records/results"
    held = []

    def hold():
        results.mkdir(parents=True, exist_ok=True)
        held.append(os.open(results, os.O_RDONLY | os.O_DIRECTORY))
        fcntl.flock(held[-1], fcntl.LOCK_EX)

    def release():
        os.close(held.pop())

    yield SimpleNamespace(hold=hold, release=release)
    for descriptor in held:
        os.close(descriptor)


class UnstoppedHost(FixtureHost):
    """The workload's writers could not be confirmed stopped, so its record is not final."""

    def run(self, *args, **kwargs):
        result = super().run(*args, **kwargs)
        result.status, result.workspace_stopped = "host_failed", False
        return result


@pytest.fixture(scope="module")
def unstopped_template(tmp_path_factory):
    """A published run whose writers were not confirmed stopped, built once."""
    root = tmp_path_factory.mktemp("unstopped")
    opts = options(root)
    with building_runs():
        run_benchmark(**{**opts, "host": UnstoppedHost()}, run_id="unstopped")
    yield SimpleNamespace(root=root, opts=opts)
    shutil.rmtree(root, ignore_errors=True)


@pytest.fixture
def unstopped(unstopped_template, tmp_path):
    return cloned_options(unstopped_template, tmp_path)


def batch_with(tmp_path, build_output: Path, entries: int = 2) -> Path:
    directory = tmp_path / "batches"
    directory.mkdir()
    spec = (
        "[[runs]]\nbuild_output="
        + json.dumps(str(build_output))
        + '\nconstruct="bare"\nbenchmark="example"\n'
    )
    (directory / "trial.toml").write_text('format="karn-v5"\n' + spec * entries)
    return directory


def batch_scheduler(tmp_path, directory, executor):
    return KarnScheduler(
        directory,
        bench_root=tmp_path / "data",
        results_dir=tmp_path / "runs",
        results_repo=tmp_path / "records",
        state_root=tmp_path / "state",
        replay_without_state=["trial"],
        executor=executor,
        worker_factory=ThreadWorker,
    )


def dying_first_entry(host):
    """The first entry's runner dies mid-run, leaving its row running."""

    def execute(**kwargs):
        run_benchmark(**kwargs, host=host)
        raise SystemExit(137)

    return execute


class Killed(FixtureHost):
    def run(self, *args, **kwargs):
        raise SystemExit(137)


@pytest.mark.parametrize("host", [Killed, UnstoppedHost])
def test_scheduler_recovery_under_record_contention_publishes_later_without_replay(
    tmp_path, monkeypatch, held_records, host
):
    opts = options(tmp_path)
    directory = batch_with(tmp_path, opts["build_output"])
    with pytest.raises(SystemExit):
        batch_scheduler(tmp_path, directory, dying_first_entry(host())).run_until_idle()
    state_path = directory / "state/trial.json"
    first = json.loads(state_path.read_text())["runs"][0]
    assert first["status"] == "running"
    held_records.hold()
    monkeypatch.setattr(
        recovery,
        "DockerHost",
        lambda **kwargs: SimpleNamespace(docker=FakeDocker(), plugin_cache=None),
    )
    executed = []

    def execute(**kwargs):
        executed.append(kwargs["run_id"])
        return run_benchmark(**kwargs, host=FixtureHost())

    snapshots = []
    for _ in range(2):  # recovery itself contends, then a later retry fails again
        batch_scheduler(tmp_path, directory, execute).run_until_idle()
        rows = json.loads(state_path.read_text())["runs"]
        assert rows[0]["record_write_pending"] is True
        assert (rows[0]["status"], rows[0]["execution_status"]) == ("failed", "interrupted")
        assert rows[0]["error"] == "prior_runner_interrupted"
        assert rows[0]["execution_run_id"] == first["run_id"]
        snapshots.append(
            (
                rows[0].get("recovery_record"),
                sorted(
                    path.read_bytes()
                    for path in (tmp_path / "runs" / first["run_id"]).rglob("run-record.json")
                ),
            )
        )
    assert snapshots[0] == snapshots[1]
    assert len(executed) == 1 and first["run_id"] not in executed
    assert rows[1]["record_write_pending"] is True
    if host is UnstoppedHost:
        assert rows[0]["recovery_of"] == first["run_id"]
        assert rows[0]["recovery_record"] != first["run_id"]
    before = published_bytes(tmp_path / "records")
    held_records.release()
    (directory / "trial.toml").unlink()  # retries never need the batch file
    batch_scheduler(tmp_path, directory, execute).run_until_idle()
    rows = json.loads(state_path.read_text())["runs"]
    assert not any("record_write_pending" in row for row in rows)
    assert rows[0]["error"] == "prior_runner_interrupted" and "error" not in rows[1]
    assert len(executed) == 1
    published = {r.run_id: r for _, r in iter_run_records(tmp_path / "records")}
    recovered = published[rows[0].get("recovery_record", first["run_id"])]
    assert recovered.run_metadata["execution"]["status"] == "interrupted"
    assert rows[1]["run_id"] in published
    retained = [
        json.loads(path.read_text())["manifest"]
        for path in (tmp_path / "runs" / first["run_id"]).rglob("run-record.json")
        if json.loads(path.read_text())["manifest"]["run_id"] == recovered.run_id
    ]
    assert retained == [recovered.manifest]
    after = published_bytes(tmp_path / "records")
    assert all(after[key] == value for key, value in before.items())


def test_scheduler_retries_login_settlement_without_replay(tmp_path):
    directory = batch(tmp_path / "batches", entries=1)
    harvest_failed = SimpleNamespace(
        run_id="x",
        run_metadata={
            "execution": {"status": "completed", "observation_errors": ["login_harvest_failed"]}
        },
        candidate=SimpleNamespace(to_dict=dict),
    )
    executed = []

    def execute(**kwargs):
        executed.append(kwargs["run_id"])
        return harvest_failed

    scheduler(tmp_path, directory, executor=execute).run_until_idle()
    state = json.loads((directory / "state/trial.json").read_text())
    assert state["runs"][0]["login_settlement_pending"] == "login_harvest_failed"
    assert state["runs"][0]["status"] == "done"

    def still_pending(**kwargs):
        raise recovery.LoginSettlementPendingError("login_harvest_pending", harvest_failed)

    scheduler(tmp_path, directory, executor=execute, recoverer=still_pending).run_until_idle()
    state = json.loads((directory / "state/trial.json").read_text())
    assert state["runs"][0]["login_settlement_pending"] == (
        "login_settlement_pending:login_harvest_pending"
    )
    settled = []
    scheduler(
        tmp_path,
        directory,
        executor=execute,
        recoverer=lambda **kwargs: settled.append(kwargs["run_id"]),
    ).run_until_idle()
    state = json.loads((directory / "state/trial.json").read_text())
    assert "login_settlement_pending" not in state["runs"][0]
    assert settled == [state["runs"][0]["run_id"]] and len(executed) == 1


def test_a_crash_between_retaining_and_linking_republishes_the_same_record(
    tmp_path, monkeypatch, held_records, unstopped
):
    opts = unstopped
    monkeypatch.setattr(
        recovery,
        "DockerHost",
        lambda **kwargs: SimpleNamespace(docker=FakeDocker(), plugin_cache=None),
    )
    common = {key: opts[key] for key in ("bench_root", "results_dir", "results_repo", "state_root")}
    written = recovery._write_atomically

    def crash_on_link(path, *args, **kwargs):
        if Path(path).name == "recovery-record.json":
            raise KeyboardInterrupt
        return written(path, *args, **kwargs)

    monkeypatch.setattr(recovery, "_write_atomically", crash_on_link)
    with pytest.raises(KeyboardInterrupt):
        recovery.recover_benchmark(run_id="unstopped", spec={}, **common)
    monkeypatch.setattr(recovery, "_write_atomically", written)
    [retained] = (tmp_path / "runs/unstopped").glob("recovery-*/run-record.json")
    retained_id = json.loads(retained.read_text())["manifest"]["run_id"]
    record = recovery.recover_benchmark(run_id="unstopped", spec={}, **common)
    assert record.run_id == retained_id
    assert len(list((tmp_path / "runs/unstopped").glob("recovery-*/run-record.json"))) == 1
    assert recovery.recover_benchmark(run_id="unstopped", spec={}, **common).run_id == retained_id


def test_a_tampered_recovery_link_is_never_followed(tmp_path, monkeypatch, unstopped):
    opts = unstopped
    monkeypatch.setattr(
        recovery,
        "DockerHost",
        lambda **kwargs: SimpleNamespace(docker=FakeDocker(), plugin_cache=None),
    )
    common = {key: opts[key] for key in ("bench_root", "results_dir", "results_repo", "state_root")}
    genuine = recovery.recover_benchmark(run_id="unstopped", spec={}, **common)
    run_dir = tmp_path / "runs/unstopped"
    [retained] = run_dir.glob("recovery-*/run-record.json")
    forged = json.loads(retained.read_text())
    forged["manifest"]["run_id"] = "forged"
    outside = tmp_path / "outside.json"
    outside.write_text(json.dumps(forged))
    (run_dir / "recovery-record.json").write_text(
        json.dumps(
            {
                "run_id": "forged",
                "candidate_hash": genuine.candidate.hash,
                "recovery_of": "unstopped",
                "retained": str(outside),
            }
        )
    )
    shutil.rmtree(tmp_path / "records/results" / genuine.candidate.hash / genuine.run_id)
    record = recovery.recover_benchmark(run_id="unstopped", spec={}, **common)
    assert record.run_id == genuine.run_id
    assert "forged" not in {r.run_id for _, r in iter_run_records(tmp_path / "records")}


def test_a_recovery_link_cannot_name_a_record_outside_the_results_repository(
    tmp_path, monkeypatch, unstopped
):
    opts = unstopped
    recovering_without_workloads(monkeypatch)
    common = {key: opts[key] for key in ("bench_root", "results_dir", "results_repo", "state_root")}
    genuine = recovery.recover_benchmark(run_id="unstopped", spec={}, **common)
    forged = KarnRunRecord({**genuine.manifest, "run_id": "forged"}, genuine.scores)
    write_record(tmp_path / "outside", forged)
    (tmp_path / "runs/unstopped/recovery-record.json").write_text(
        json.dumps(
            {
                "run_id": "forged",
                "candidate_hash": "../../outside/results/" + genuine.candidate.hash,
                "recovery_of": "unstopped",
            }
        )
    )
    assert recovery.recover_benchmark(run_id="unstopped", spec={}, **common) == genuine


def test_a_published_recovery_is_returned_without_rereading_the_original(
    tmp_path, monkeypatch, unstopped
):
    opts = unstopped
    recovering_without_workloads(monkeypatch)
    common = {key: opts[key] for key in ("bench_root", "results_dir", "results_repo", "state_root")}
    genuine = recovery.recover_benchmark(run_id="unstopped", spec={}, **common)
    (tmp_path / "runs/unstopped/run-record.json").write_text("{not json")
    assert recovery.recover_benchmark(run_id="unstopped", spec={}, **common) == genuine


# ---- unconfirmed observations whose first publication was blocked ------------------------


def graded_runs(monkeypatch) -> list:
    """The run directory of every grading, whether by a run, a recovery or a scheduler."""
    graded = []
    evaluate = ContainerGrader.evaluate_run

    def counted(self, run_dir, *args, **kwargs):
        graded.append(Path(run_dir).name)
        return evaluate(self, run_dir, *args, **kwargs)

    monkeypatch.setattr(ContainerGrader, "evaluate_run", counted)
    return graded


def recovering_without_workloads(monkeypatch):
    monkeypatch.setattr(
        recovery,
        "DockerHost",
        lambda **kwargs: SimpleNamespace(docker=RecoveryDocker(), plugin_cache=None),
    )


def unstopped_behind_a_held_lock(tmp_path, monkeypatch, held_records):
    """Run an UnstoppedHost execution whose very first publication finds the results locked."""
    opts = options(tmp_path)
    held_records.hold()
    with pytest.raises(RecordWritePendingError) as blocked:
        run_benchmark(**{**opts, "host": UnstoppedHost()}, run_id="unstopped")
    assert blocked.value.record.run_id == "unstopped"
    assert not list(iter_run_records(tmp_path / "records"))
    recovering_without_workloads(monkeypatch)
    common = {key: opts[key] for key in ("bench_root", "results_dir", "results_repo", "state_root")}
    return (tmp_path / "runs/unstopped/run-record.json").read_bytes(), common


def assert_original_published_unchanged(tmp_path, original: bytes, published: dict):
    retained = json.loads(original)
    assert (tmp_path / "runs/unstopped/run-record.json").read_bytes() == original
    record = published["unstopped"]
    assert (record.manifest, record.scores) == (retained["manifest"], retained["scores"])
    execution = record.run_metadata["execution"]
    assert (execution["status"], execution["workspace_stopped"]) == ("host_failed", False)
    assert {reason for score in record.scores.values() for reason in score["missing_reasons"]} == {
        "workspace_writers_not_confirmed_stopped"
    }
    location = tmp_path / "records/results" / record.candidate.hash / "unstopped"
    assert (location / "manifest.json").read_bytes() == canonical(retained["manifest"]) + b"\n"


def test_an_unconfirmed_blocked_observation_is_kept_and_reconciled_by_one_linked_recovery(
    tmp_path, monkeypatch, held_records
):
    graded = graded_runs(monkeypatch)
    original, common = unstopped_behind_a_held_lock(tmp_path, monkeypatch, held_records)
    linked = set()
    for _ in range(2):  # recovery contends, then a retry contends again
        with pytest.raises(RecordWritePendingError) as blocked:
            recovery.recover_benchmark(run_id="unstopped", spec={}, **common)
        assert blocked.value.record.run_metadata["recovery_of"] == "unstopped"
        linked.add(blocked.value.record.run_id)
        assert (tmp_path / "runs/unstopped/run-record.json").read_bytes() == original
        assert not list(iter_run_records(tmp_path / "records"))
    held_records.release()
    record = recovery.recover_benchmark(run_id="unstopped", spec={}, **common)
    assert {record.run_id} == linked and record.run_id != "unstopped"
    assert record.run_metadata["execution_run_id"] == "unstopped"
    assert record.run_metadata["execution"]["workspace_stopped"] is True
    assert any(score["evaluated"] for score in record.scores.values())
    published = {r.run_id: r for _, r in iter_run_records(tmp_path / "records")}
    assert set(published) == {"unstopped", record.run_id}
    assert published[record.run_id] == record
    assert_original_published_unchanged(tmp_path, original, published)
    assert recovery.recover_benchmark(run_id="unstopped", spec={}, **common) == record
    assert len(list((tmp_path / "runs/unstopped").glob("recovery-*/run-record.json"))) == 1
    assert graded == ["unstopped"]


@pytest.mark.parametrize("interrupted_at", ["link", "original", "recovery"])
def test_an_interrupted_reconciliation_resumes_without_new_ids_or_grading(
    tmp_path, monkeypatch, held_records, interrupted_at
):
    graded = graded_runs(monkeypatch)
    original, common = unstopped_behind_a_held_lock(tmp_path, monkeypatch, held_records)
    held_records.release()
    written, publish = recovery._write_atomically, recovery.write_record

    def crash_on_link(path, *args, **kwargs):
        if Path(path).name == "recovery-record.json":
            raise KeyboardInterrupt
        return written(path, *args, **kwargs)

    def crash_publishing(repo, record, **kwargs):
        if (record.run_id == "unstopped") == (interrupted_at == "original"):
            raise KeyboardInterrupt
        return publish(repo, record, **kwargs)

    if interrupted_at == "link":
        monkeypatch.setattr(recovery, "_write_atomically", crash_on_link)
    else:
        monkeypatch.setattr(recovery, "write_record", crash_publishing)
    with pytest.raises(KeyboardInterrupt):
        recovery.recover_benchmark(run_id="unstopped", spec={}, **common)
    monkeypatch.setattr(recovery, "_write_atomically", written)
    monkeypatch.setattr(recovery, "write_record", publish)
    [retained] = (tmp_path / "runs/unstopped").glob("recovery-*/run-record.json")
    retained_bytes = retained.read_bytes()
    before = {r.run_id for _, r in iter_run_records(tmp_path / "records")}
    assert before == ({"unstopped"} if interrupted_at == "recovery" else set())
    record = recovery.recover_benchmark(run_id="unstopped", spec={}, **common)
    assert record.run_id == json.loads(retained_bytes)["manifest"]["run_id"]
    assert retained.read_bytes() == retained_bytes
    published = {r.run_id: r for _, r in iter_run_records(tmp_path / "records")}
    assert set(published) == {"unstopped", record.run_id}
    assert_original_published_unchanged(tmp_path, original, published)
    assert graded == ["unstopped"]


def test_scheduler_reconciles_an_unconfirmed_blocked_run_once_and_keeps_the_batch_moving(
    tmp_path, monkeypatch, held_records
):
    opts = options(tmp_path)
    directory = batch_with(tmp_path, opts["build_output"])
    graded = graded_runs(monkeypatch)
    executed = []

    def execute(**kwargs):
        host = UnstoppedHost() if not executed else FixtureHost()
        launch = kwargs.pop("on_launch")
        return run_benchmark(
            **kwargs,
            host=host,
            on_launch=lambda: (executed.append(kwargs["run_id"]), launch()),
        )

    held_records.hold()
    batch_scheduler(tmp_path, directory, execute).run_until_idle()
    state_path = directory / "state/trial.json"
    first, second = json.loads(state_path.read_text())["runs"]
    assert (first["status"], first["execution_status"]) == ("failed", "host_failed")
    assert first["error"] == "record_write_pending" and first["record_write_pending"] is True
    assert "recovery_record" not in first
    assert (second["status"], second["record_write_pending"]) == ("done", True)
    original = (tmp_path / "runs" / first["run_id"] / "run-record.json").read_bytes()
    recovering_without_workloads(monkeypatch)
    seen = []
    for _ in range(2):  # the recovery is retained but blocked, then a retry is blocked again
        batch_scheduler(tmp_path, directory, execute).run_until_idle()
        rows = json.loads(state_path.read_text())["runs"]
        assert rows[0]["record_write_pending"] is True and rows[1]["record_write_pending"] is True
        assert (rows[0]["status"], rows[0]["execution_status"]) == ("failed", "interrupted")
        assert rows[0]["error"] == "prior_runner_interrupted"
        assert rows[0]["recovery_of"] == rows[0]["execution_run_id"] == first["run_id"]
        assert rows[0]["recovery_record"] != first["run_id"]
        seen.append(rows[0])
    assert seen[0] == seen[1]
    held_records.release()
    (directory / "trial.toml").unlink()  # retries never need the batch file
    batch_scheduler(tmp_path, directory, execute).run_until_idle()
    rows = json.loads(state_path.read_text())["runs"]
    assert not any("record_write_pending" in row for row in rows)
    assert rows[0] == {
        key: value for key, value in seen[0].items() if key != "record_write_pending"
    }
    assert "error" not in rows[1]
    published = {r.run_id: r for _, r in iter_run_records(tmp_path / "records")}
    linked = published[rows[0]["recovery_record"]]
    assert set(published) == {first["run_id"], linked.run_id, second["run_id"]}
    assert linked.run_metadata["recovery_of"] == first["run_id"]
    retained = json.loads(original)
    assert (tmp_path / "runs" / first["run_id"] / "run-record.json").read_bytes() == original
    assert published[first["run_id"]].manifest == retained["manifest"]
    assert published[first["run_id"]].scores == retained["scores"]
    assert executed == [first["run_id"], second["run_id"]]
    assert graded == [second["run_id"], first["run_id"]]


# ---- a package from another checkout ------------------------------------------------------

#: The real guard; the unit environment lifts it for each test.
REQUIRE_PACKAGE_FROM = provenance.require_package_from


def from_another_checkout(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(provenance, "require_package_from", REQUIRE_PACKAGE_FROM)
    monkeypatch.setattr(provenance, "PACKAGE", tmp_path / "elsewhere" / "silverquillm")


def from_bench_root(monkeypatch, bench_root: Path) -> None:
    monkeypatch.setattr(provenance, "PACKAGE", Path(bench_root) / "silverquillm")


def tree_bytes(root: Path) -> dict:
    return {
        path.relative_to(root): path.read_bytes() if path.is_file() else None
        for path in sorted(Path(root).rglob("*"))
    }


def untouchable(**kwargs):
    pytest.fail("a refused scheduler must neither execute nor recover")


@pytest.mark.parametrize("allow_dirty", [False, True])
def test_a_scheduler_on_another_checkouts_package_creates_no_queue_state(
    tmp_path, monkeypatch, allow_dirty
):
    directory = batch(tmp_path / "batches")
    before = tree_bytes(directory)
    from_another_checkout(monkeypatch, tmp_path)
    refused = scheduler(
        tmp_path, directory, executor=untouchable, recoverer=untouchable, allow_dirty=allow_dirty
    )
    with pytest.raises(provenance.PackageSourceError, match="package_source_mismatch"):
        refused.run_until_idle()
    with pytest.raises(provenance.PackageSourceError, match="package_source_mismatch"):
        refused.serve(poll_seconds=0)
    assert tree_bytes(directory) == before

    from_bench_root(monkeypatch, tmp_path)
    assert scheduler(tmp_path, directory, executor=completed).run_until_idle() == 2
    state = json.loads((directory / "state/trial.json").read_text())
    assert [row["status"] for row in state["runs"]] == ["done", "done"]


@pytest.mark.parametrize("allow_dirty", [False, True])
def test_a_scheduler_on_another_checkouts_package_leaves_running_rows_for_recovery(
    tmp_path, monkeypatch, allow_dirty
):
    directory = batch(tmp_path / "batches")

    def interrupted(**kwargs):
        kwargs["on_login_selected"](None)
        kwargs["on_launch"]()
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        scheduler(tmp_path, directory, executor=interrupted).run_until_idle()
    before = tree_bytes(directory)
    assert [row["status"] for row in json.loads(before[Path("state/trial.json")])["runs"]] == [
        "running"
    ]

    from_another_checkout(monkeypatch, tmp_path)
    refused = scheduler(
        tmp_path, directory, executor=untouchable, recoverer=untouchable, allow_dirty=allow_dirty
    )
    with pytest.raises(provenance.PackageSourceError):
        refused.run_until_idle()
    with pytest.raises(provenance.PackageSourceError):
        refused.serve(poll_seconds=0)
    assert tree_bytes(directory) == before

    from_bench_root(monkeypatch, tmp_path)
    recovered, executed = [], []

    def recover(**kwargs):
        recovered.append(kwargs["run_id"])
        return completed(**kwargs)

    def execute(**kwargs):
        executed.append(kwargs["run_id"])
        return completed(**kwargs)

    assert scheduler(tmp_path, directory, executor=execute, recoverer=recover).run_until_idle() == 1
    state = json.loads((directory / "state/trial.json").read_text())
    assert recovered == [state["runs"][0]["run_id"]]
    assert executed == [state["runs"][1]["run_id"]]
    assert [row["status"] for row in state["runs"]] == ["done", "done"]


def test_recovery_on_another_checkouts_package_refuses_a_run_that_never_launched(
    tmp_path, monkeypatch
):
    opts = options(tmp_path)
    run_dir = Path(opts["results_dir"]) / "killed"
    run_dir.mkdir(parents=True)
    docker = ContainerDocker(running=False)
    monkeypatch.setattr(
        recovery, "DockerHost", lambda **kwargs: SimpleNamespace(docker=docker, plugin_cache=None)
    )
    from_another_checkout(monkeypatch, tmp_path)
    with pytest.raises(provenance.PackageSourceError):
        recovery.recover_benchmark(
            run_id="killed",
            spec={},
            **{
                key: opts[key]
                for key in ("bench_root", "results_dir", "results_repo", "state_root")
            },
        )
    assert list(run_dir.iterdir()) == []
    assert docker.commands == []


def test_recovery_on_another_checkouts_package_leaves_an_interrupted_run_ungraded(
    tmp_path, monkeypatch
):
    opts = options(tmp_path)

    class Killed(FixtureHost):
        def run(self, *args, **kwargs):
            raise SystemExit(137)

    with pytest.raises(SystemExit):
        run_benchmark(**{**opts, "host": Killed()}, run_id="killed")
    docker = ContainerDocker(running=False)
    monkeypatch.setattr(
        recovery, "DockerHost", lambda **kwargs: SimpleNamespace(docker=docker, plugin_cache=None)
    )
    common = {key: opts[key] for key in ("bench_root", "results_dir", "results_repo", "state_root")}
    before = {key: tree_bytes(common[key]) for key in ("results_dir", "results_repo")}
    from_another_checkout(monkeypatch, tmp_path)
    monkeypatch.setattr(recovery, "grader_for", lambda *a, **k: pytest.fail("recovery graded"))
    with pytest.raises(provenance.PackageSourceError):
        recovery.recover_benchmark(run_id="killed", spec={}, **common)
    assert {key: tree_bytes(common[key]) for key in ("results_dir", "results_repo")} == before
    assert docker.commands == []


@pytest.mark.skipif(sys.version_info[:2] != (3, 13), reason="pinned Plugin SDK needs 3.13")
def test_recovery_on_another_checkouts_package_settles_and_publishes_nothing(
    tmp_path, monkeypatch, harvest_failed
):
    run = harvest_failed
    docker = recovery_docker(monkeypatch, run.common["state_root"])
    before = {key: tree_bytes(run.common[key]) for key in ("results_dir", "results_repo")}
    from_another_checkout(monkeypatch, tmp_path)
    with pytest.raises(provenance.PackageSourceError):
        recover_run_id(run)
    assert {key: tree_bytes(run.common[key]) for key in ("results_dir", "results_repo")} == before
    assert run.profile.pending()["run_id"] == run.run_id
    assert docker.commands == []

    from_bench_root(monkeypatch, run.common["bench_root"])
    first = recover_run_id(run)
    assert first.manifest == run.record.manifest and run.profile.pending() is None
    assert recover_run_id(run).manifest == first.manifest


@pytest.mark.skipif(sys.version_info[:2] != (3, 13), reason="pinned Plugin SDK needs 3.13")
def test_recovery_on_another_checkouts_package_publishes_no_retained_record(tmp_path, monkeypatch):
    import fcntl

    from silverquillm.karn import records

    monkeypatch.setattr(records.write_record, "__kwdefaults__", {"lock_seconds": 0.2})
    results = tmp_path / "records/results"
    results.mkdir(parents=True)
    holder = os.open(results, os.O_RDONLY | os.O_DIRECTORY)
    fcntl.flock(holder, fcntl.LOCK_EX)
    try:
        with pytest.raises(RecordWritePendingError):
            harvest_failed_run(tmp_path)
    finally:
        os.close(holder)
    profile = pool_slot((tmp_path / "state").resolve())
    recovery_docker(monkeypatch, (tmp_path / "state").resolve())
    common = {
        "bench_root": tmp_path / "data",
        "results_dir": tmp_path / "runs",
        "results_repo": tmp_path / "records",
        "state_root": tmp_path / "state",
    }
    before = {key: tree_bytes(common[key]) for key in ("results_dir", "results_repo")}
    from_another_checkout(monkeypatch, tmp_path)
    with pytest.raises(provenance.PackageSourceError):
        recovery.recover_benchmark(run_id="run-a", spec={}, **common)
    assert {key: tree_bytes(common[key]) for key in ("results_dir", "results_repo")} == before
    assert not list(iter_run_records(tmp_path / "records"))
    assert profile.pending()["run_id"] == "run-a"

    from_bench_root(monkeypatch, common["bench_root"])
    recovery.recover_benchmark(run_id="run-a", spec={}, **common)
    assert [r.run_id for _, r in iter_run_records(tmp_path / "records")] == ["run-a"]
    assert profile.pending() is None
