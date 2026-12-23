"""A review through the run path: launch, Findings, record, recovery, batches and the monitor.

Every implementation and Finding here is invented (ADR-027).
"""

from __future__ import annotations

import copy
import json
import os
import re
import sys
from itertools import pairwise
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from silverquillm.cli import main
from silverquillm.karn import execution, recovery
from silverquillm.karn.definition import KarnError, canonical, decode_definition, load_candidate
from silverquillm.karn.execution import run_benchmark
from silverquillm.karn.host import DockerHost, HostResult
from silverquillm.karn.login_pool import LoginPool
from silverquillm.karn.records import KarnRunRecord
from silverquillm.monitor import Monitor
from silverquillm.monitor.details import record_detail, workspace_view
from silverquillm.monitor.headless import snapshot_document
from silverquillm.results_repo import InvalidRunRecordError, iter_run_records
from silverquillm.review.findings import MAX_FINDINGS_BYTES, WITHHELD, read_findings
from silverquillm.review.layout import Layout
from silverquillm.review.runs import ReviewTask, check_workspace_mounts

from .retained_runs import building
from .review_fixtures import as_review
from .test_karn_end_to_end import grader_image  # noqa: F401 -- fixtures
from .test_karn_execution import FixtureHost
from .test_karn_host import FakeDocker, make_candidate
from .test_karn_lifecycle import (
    ContainerDocker,
    SessionDocker,
    completed,
    enroll,
    held_elsewhere,
    pool_slot,
    scheduler,
    with_login_plugin,
)
from .test_monitor import valid_record
from .test_review_formats import FINDING
from .test_review_staging import staged, template  # noqa: F401 -- fixtures

VALID = json.dumps({"findings": [FINDING]})
UNGRADED = {"test_toolchain", "grading_isolation", "grading_inputs", "git_history"}


class Reviewer(FixtureHost):
    """Leaves *output* in the output mount, then ends as *status*."""

    def __init__(self, output=VALID, **kwargs):
        super().__init__(**kwargs)
        self.output = output

    def run(self, candidate, workspace, evidence_dir, prompt, **kwargs):
        self.prompt, self.arguments = prompt, kwargs
        self.staged = sorted(path.name for path in workspace.iterdir())
        output = evidence_dir / "mounts/output"
        output.mkdir(parents=True)
        if callable(self.output):
            self.output(output)
        elif self.output is not None:
            (output / "findings.json").write_text(self.output)
        evidence_dir.rename(evidence_dir.with_name("moved"))
        result = super().run(candidate, workspace, evidence_dir, prompt, **kwargs)
        (evidence_dir.with_name("moved") / "mounts").rename(evidence_dir / "mounts")
        return result


@pytest.fixture
def review(staged, tmp_path, monkeypatch):  # noqa: F811
    """Run options for a review of r01; any use of the grader fails the test."""

    def never(*args, **kwargs):
        raise AssertionError("a review needs no grader")

    monkeypatch.setattr(execution, "select_grader", never)
    monkeypatch.setattr(execution, "prepare_toolchain", never)
    monkeypatch.setattr(recovery, "_recovery_grader", never)
    monkeypatch.setattr(recovery, "load_benchmark", never)
    candidate = make_candidate(tmp_path / "candidate-build")
    return {
        "build_output": candidate.build_output,
        "construct": "bare",
        "benchmark_id": "fra-review",
        "review_item": "r01",
        "bench_root": staged.bench_root,
        "results_dir": tmp_path / "runs",
        "results_repo": staged.repo,
        "state_root": tmp_path / "state",
        "host": Reviewer(),
        "run_id": "review-1",
    }


def execution_of(record):
    row = record.run_metadata["execution"]
    return row["status"], row["failure_stage"], row["error"]


def test_a_review_records_its_findings_and_is_never_graded(review, staged):  # noqa: F811
    record = run_benchmark(**review)
    host, metadata = review["host"], record.run_metadata
    assert host.staged == ["implementation", "test-results"]
    assert "/output/findings.json" in host.prompt
    assert host.arguments["workspace_read_only"] is True
    assert host.arguments["test_toolchain"] is None

    assert record.benchmark == "fra-review" and execution_of(record) == ("completed", None, None)
    assert metadata["review"]["item"] == "r01"
    assert metadata["review"]["findings_status"] == "valid"
    assert metadata["review"]["findings"][0]["cause"] == FINDING["cause"]
    assert metadata["benchmark_input"]["review_item"] == "r01"
    assert metadata["grading_source"] is None and not UNGRADED & metadata.keys()
    assert [score["missing_reasons"] for score in record.scores.values()] == [["review_run"]] * 3

    run_dir = review["results_dir"] / "review-1"
    run_input = json.loads((run_dir / "run-input.json").read_text())
    assert run_input["review_item"] == "r01"
    assert run_input["benchmark_identity"]["review_item"] == "r01"
    assert not (run_dir / "snapshots").exists() and not (run_dir / "workspace_final").exists()
    published = [r for _, r in iter_run_records(staged.repo) if r.run_id == "review-1"]
    assert [r.manifest for r in published] == [record.manifest]


def symlinked(output):
    (output.parent / "secret.json").write_text(VALID)
    (output / "findings.json").symlink_to(output.parent / "secret.json")


def linked(output):
    (output.parent / "secret.json").write_text(VALID)
    os.link(output.parent / "secret.json", output / "findings.json")


@pytest.mark.parametrize(
    ("output", "status"),
    [
        (None, "missing"),
        ("not json", "malformed"),
        ('{"findings": [{}]}', "malformed"),
        (" " * (MAX_FINDINGS_BYTES + 1), "malformed"),
        (symlinked, "malformed"),
        (linked, "malformed"),
        (lambda output: os.mkfifo(output / "findings.json"), "malformed"),
        (lambda output: (output / "findings.json").mkdir(), "malformed"),
        (lambda output: output.rmdir(), "missing"),
    ],
    ids=["none", "text", "fields", "large", "symlink", "hardlink", "fifo", "directory", "mount"],
)
def test_a_review_without_valid_findings_failed(review, output, status):
    record = run_benchmark(**{**review, "host": Reviewer(output)})
    assert execution_of(record) == ("failed", "findings", "findings_" + status)
    block = record.run_metadata["review"]
    assert block["findings_status"] == status and block["findings"] is None


@pytest.mark.parametrize("ended", ["deadline", "failed", "interrupted", "host_failed"])
def test_another_ending_keeps_its_status_and_any_findings(review, ended):
    record = run_benchmark(**{**review, "host": Reviewer(status=ended)})
    assert execution_of(record)[0] == ended
    assert record.run_metadata["review"]["findings_status"] == "valid"
    empty = run_benchmark(**{**review, "run_id": "r2", "host": Reviewer(None, status=ended)})
    assert execution_of(empty)[0] == ended
    assert empty.run_metadata["review"]["findings_status"] == "missing"


def test_a_harvest_that_breaks_never_completes(review, monkeypatch):
    def broken(*args):
        raise RuntimeError("disk")

    monkeypatch.setattr(execution, "harvest", broken)
    record = run_benchmark(**review)
    assert execution_of(record) == ("failed", "findings", "findings_not_harvested")
    assert record.run_metadata["collection_error"]["stage"] == "harvest"
    assert "review" not in record.run_metadata


def stage_once_then(monkeypatch, error):
    """The item proves ready, then staging it for the run itself raises *error*."""
    stage, staged_before = ReviewTask.stage, []

    def failing(self, destination):
        if staged_before:
            raise error
        staged_before.append(destination)
        return stage(self, destination)

    monkeypatch.setattr(ReviewTask, "stage", failing)


def test_staging_that_fails_records_no_findings(review, monkeypatch):
    stage_once_then(monkeypatch, KarnError("archive_gone"))
    record = run_benchmark(**review)
    assert execution_of(record) == ("host_failed", "staging", "archive_gone")
    assert "review" not in record.run_metadata


def without(pattern):
    return lambda repo: next(repo.glob(pattern)).unlink()


def names_another(repo):
    path = Layout(repo).item("r01")
    path.write_text(json.dumps({**json.loads(path.read_text()), "id": "r02"}))


@pytest.mark.parametrize(
    "damage",
    [
        without("workspaces/*/*/workspace.json"),
        without("workspaces/*/*/workspace.patch"),
        without("results/*/*/manifest.json"),
        without("reviews/fra-review/items/r01/test-results.json"),
        names_another,
    ],
    ids=["archive", "patch", "record", "test-results", "another-item"],
)
def test_an_item_that_is_not_ready_takes_no_login_and_leaves_no_run(review, monkeypatch, damage):
    def acquired(*args, **kwargs):
        raise AssertionError("a login was taken")

    monkeypatch.setattr(LoginPool, "acquire", acquired)
    with_login(review)
    damage(review["results_repo"])
    with pytest.raises(KarnError):
        run_benchmark(**review)
    assert not review["results_dir"].exists()


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"review_item": None}, "review_item_required"),
        ({"benchmark_id": "example"}, "review_item_not_applicable"),
        ({"review_item": "../r01"}, "invalid_review_item"),
        ({"review_item": "r99"}, "review_item_unavailable:r99"),
    ],
)
def test_a_wrong_item_is_refused_before_anything_exists(review, changes, message):
    with pytest.raises(KarnError, match=message):
        run_benchmark(**{**review, **changes})
    assert not review["results_dir"].exists()


def mount(runtime, name):
    return next(row for row in runtime["mounts"] if row["name"] == name)


def hide(row):
    """Keep the mount on the host: the container never sees it."""
    del row["target"]
    row["exposure"] = "host"


def bootstrap_file(runtime, moved):
    """A whole bootstrap whose *moved* file lies in the Workspace, the other one outside it."""
    names = {"identity_input": "identity", "handoff": "handoff"}
    where = {key: "workspace" if key == moved else "bootstrap" for key in names}
    runtime["bootstrap"] = {
        "argv": ["/usr/bin/python3"],
        "protocol": "identity-v2",
        "home": "/home/agent",
        "shell": "/bin/bash",
        **{key: f"/{where[key]}/{name}.json" for key, name in names.items()},
    }
    runtime["files"] += [
        {
            "name": name,
            "mount": where[key],
            "path": name + ".json",
            "direction": "input" if key == "identity_input" else "status",
            "schema": True,
        }
        for key, name in names.items()
    ]


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (
            lambda runtime: runtime["mounts"].remove(mount(runtime, "workspace")),
            "review_needs_a_workspace_mount",
        ),
        (
            lambda runtime: hide(mount(runtime, "workspace")),
            "review_needs_a_workspace_mount",
        ),
        (
            lambda runtime: mount(runtime, "bootstrap").update(purpose="output"),
            "review_needs_one_writable_output_mount",
        ),
        (
            lambda runtime: mount(runtime, "bootstrap").update(target="/workspace/scratch"),
            "review_workspace_holds_host_path:bootstrap",
        ),
        (
            lambda runtime: mount(runtime, "input").update(target="/workspace/input"),
            "review_workspace_holds_host_path:input",
        ),
        (lambda runtime: bootstrap_file(runtime, "handoff"), "holds_host_path:handoff"),
        (lambda runtime: bootstrap_file(runtime, "identity_input"), "holds_host_path:identity"),
        (
            lambda runtime: runtime["files"][0].update(mount="workspace"),
            "review_workspace_holds_host_path:prompt",
        ),
        (
            lambda runtime: runtime["environment"].update(CODEX_HOME="/workspace/.codex"),
            "review_workspace_holds_host_path:CODEX_HOME",
        ),
        (
            lambda runtime: next(
                row for row in runtime["files"] if row["direction"] == "output"
            ).update(path="findings.json"),
            "review_findings_file_is_declared:",
        ),
    ],
)
def test_a_construct_that_cannot_review_safely_is_refused(review, change, message):
    path = next(Path(review["build_output"]).rglob("definition.json"))
    definition = json.loads(path.read_bytes())
    change(definition["runtime"])
    path.write_bytes(canonical(definition))
    decode_definition(path.read_bytes())  # A definition Karn's own rules accept.
    with pytest.raises(KarnError, match=message):
        run_benchmark(**review)
    assert not review["results_dir"].exists()


@pytest.mark.parametrize("result", ["result.json", "findings.json"])
def test_a_mount_only_the_host_sees_changes_nothing(review, result):
    path = next(Path(review["build_output"]).rglob("definition.json"))
    definition = json.loads(path.read_bytes())
    runtime = definition["runtime"]
    state = {**mount(runtime, "output"), "name": "state", "purpose": "state"}
    hide(state)
    runtime["mounts"].append(state)
    next(row for row in runtime["files"] if row["direction"] == "output").update(path=result)
    path.write_bytes(canonical(definition))
    decode_definition(path.read_bytes())
    if result == "result.json":
        assert run_benchmark(**review).run_metadata["execution"]["status"] == "completed"
    else:
        with pytest.raises(KarnError, match="review_findings_file_is_declared:result"):
            run_benchmark(**review)
        assert not review["results_dir"].exists()


def test_a_bootstrap_outside_the_workspace_is_accepted(tmp_path):
    check_workspace_mounts(make_candidate(tmp_path, bootstrap=True).runtime)


def test_the_host_mounts_the_workspace_read_only_only_when_asked(tmp_path):
    candidate = make_candidate(tmp_path)

    def launched(name, **kwargs):
        docker = FakeDocker()
        result = DockerHost(docker=docker).run(
            candidate, tmp_path / name, tmp_path / (name + "-run"), "task", **kwargs
        )
        create = [str(part) for part in docker.commands[0]]
        binds = [value for flag, value in pairwise(create) if flag == "--mount"]
        mounts = {
            target: "readonly" in bind.split(",")
            for bind in binds
            for target in re.findall(r"(?:target|dst)=([^,]+)", bind)
        }
        return result.host_configuration, mounts, " ".join(create)

    configuration, mounts, command = launched("review", workspace_read_only=True)
    assert configuration["workspace_read_only"] is True and "PYTHONPATH" not in command
    assert mounts == {"/workspace": True, "/input": True, "/output": False, "/bootstrap": False}
    configuration, mounts, _ = launched("implement")
    assert "workspace_read_only" not in configuration
    assert mounts == {"/workspace": False, "/input": True, "/output": False, "/bootstrap": False}


@pytest.mark.integration
def test_a_real_container_cannot_write_the_workspace(review, tmp_path, grader_image):  # noqa: F811
    """A definition that asks for a writable Workspace still gets a read-only one."""
    main = f"""
import json, os, pathlib
source = next(p for p in pathlib.Path("/workspace/implementation").rglob("*.py"))
tries = [lambda: open("/workspace/new", "w"), lambda: open(source, "a"), lambda: os.unlink(source),
         lambda: os.chmod(source, 0o777), lambda: open("/workspace/implementation/.git/x", "w")]
refused = 0
for attempt in tries:
    try:
        attempt()
    except OSError as error:
        refused += error.errno == 30
if refused == len(tries) and "PYTHONPATH" not in os.environ:
    pathlib.Path("/output/findings.json").write_text({VALID!r})
"""
    candidate = make_candidate(tmp_path / "real", image=grader_image, main=["python3", "-c", main])
    with building():
        record = run_benchmark(
            **{**review, "build_output": candidate.build_output, "host": None, "budget_seconds": 60}
        )
    assert execution_of(record) == ("completed", None, None)


# --- The record -----------------------------------------------------------------------------


@pytest.fixture(scope="module")
def recorded():
    record = as_review(valid_record("review-1"), "r01", [FINDING])
    record.validate()
    return record


@pytest.mark.parametrize(
    "change",
    [
        lambda m: m.pop("review"),
        lambda m: m["review"].update(item="r02"),
        lambda m: m["review"].update(findings=[]),
        lambda m: m["execution"].update(workspace_stopped=False),
        lambda m: m["execution"].update(status="failed", failure_stage="findings"),
        lambda m: m.update(grading_isolation={}),
        lambda m: m.update(grading_source={}),
        lambda m: m.update(git_history={}),
        lambda m: m["review"].update(
            findings_status="missing", findings_problem="none", findings=None, findings_digest=None
        ),
    ],
)
def test_an_inconsistent_review_record_is_refused(recorded, change):
    manifest = copy.deepcopy(recorded.manifest)
    change(manifest["run_metadata"])
    with pytest.raises(InvalidRunRecordError):
        KarnRunRecord(manifest, recorded.scores).validate()


def test_a_review_is_missing_every_suite_for_one_reason(recorded):
    for suite in recorded.scores:
        scores = copy.deepcopy(recorded.scores)
        scores[suite]["missing_reasons"] = ["no_usable_workspace_or_snapshot"]
        with pytest.raises(InvalidRunRecordError, match="never graded"):
            KarnRunRecord(recorded.manifest, scores).validate()


def test_only_a_review_carries_findings(recorded, template):  # noqa: F811
    manifest = copy.deepcopy(template.record.manifest)
    KarnRunRecord(manifest, template.record.scores).validate()
    manifest["run_metadata"]["review"] = recorded.run_metadata["review"]
    with pytest.raises(InvalidRunRecordError, match="only a code review run"):
        KarnRunRecord(manifest, template.record.scores).validate()


# --- Recovery and logins --------------------------------------------------------------------


def killed(review, output=VALID, **changes):
    class Killed(Reviewer):
        def run(self, *args, **kwargs):
            super().run(*args, **kwargs)
            raise SystemExit(137)

    with pytest.raises(SystemExit):
        run_benchmark(**{**review, "host": Killed(output), **changes})


def recover(review, monkeypatch):
    docker = ContainerDocker(running=True)
    monkeypatch.setattr(
        recovery, "DockerHost", lambda **kwargs: SimpleNamespace(docker=docker, plugin_cache=None)
    )
    flags = {"--bench-root": "bench_root", "--results-dir": "results_dir",
             "--results-repo": "results_repo", "--state-root": "state_root"}  # fmt: skip
    paths = [part for flag, key in flags.items() for part in (flag, str(review[key]))]
    done = CliRunner().invoke(main, ["recover", "review-1", "--stop", *paths])
    assert done.exit_code == 0, done.output
    return next(r for _, r in iter_run_records(review["results_repo"]) if r.run_id == "review-1")


def test_an_interrupted_review_is_recovered_without_grading_or_findings(review, monkeypatch):
    killed(review)
    record = recover(review, monkeypatch)
    metadata = record.run_metadata
    assert execution_of(record)[0] == "interrupted"
    assert metadata["benchmark_input"]["review_item"] == "r01"
    assert "review" not in metadata
    assert metadata["grading_source"] is None and not UNGRADED & metadata.keys()
    assert [score["missing_reasons"] for score in record.scores.values()] == [["review_run"]] * 3


def test_a_review_killed_while_staging_is_recovered(review, monkeypatch):
    stage_once_then(monkeypatch, SystemExit(137))
    with pytest.raises(SystemExit):
        run_benchmark(**review)
    record = recover(review, monkeypatch)
    assert execution_of(record)[0] == "interrupted" and "review" not in record.run_metadata


def with_login(review):
    """Give the construct its login plugin and enroll one slot, which is returned."""
    with_login_plugin(
        load_candidate(review["build_output"], "bare", image_inspector=lambda ref: {"Id": ref})
    )
    profile = pool_slot(Path(review["state_root"]).resolve())
    enroll(profile)
    return profile


def test_a_refused_or_failed_review_holds_no_login(review):
    profile = with_login(review)
    with pytest.raises(KarnError, match="review_item_unavailable"):
        run_benchmark(**{**review, "review_item": "r99"})
    record = run_benchmark(**{**review, "host": Reviewer(None)})
    assert record.run_metadata["login_profile"] is not None
    assert execution_of(record)[1] == "findings"
    with held_elsewhere(profile):
        pass  # Taking the lock waits for as long as a run holds it.


# --- Secrets --------------------------------------------------------------------------------

SECRET = "synthetic-access_token"  # As the fixture login holds it.
ESCAPED = "".join(f"\\u{ord(character):04x}" for character in SECRET)


def quoting(text):
    return json.dumps({"findings": [{**FINDING, "cause": "QUOTE"}]}).replace("QUOTE", text)


@pytest.mark.parametrize(
    "written",
    [
        quoting(f"The log shows {SECRET}."),
        quoting(ESCAPED),
        json.dumps({"findings": [], SECRET: 1}),
        '{"findings": [], "' + ESCAPED + '": 1}',
        json.dumps({"findings": [{**FINDING, "line": SECRET}]}),
        "not json " + SECRET,
    ],
    ids=["text", "escaped", "key", "escaped-key", "wrong-type", "not-json"],
)
def test_nothing_of_a_file_that_quotes_a_secret_is_kept(tmp_path, written):
    (tmp_path / "findings.json").write_text(written)
    found = read_findings(tmp_path, quotes_secret=lambda data: SECRET.encode() in data)
    assert found.to_record("r01") == {
        "item": "r01",
        "findings_status": "malformed",
        "findings_problem": WITHHELD,
        "findings": None,
        "findings_digest": None,
    }


class WritingDocker(SessionDocker):
    """A container that leaves *findings*, after its CLI rotated the login to *rotated*."""

    def __init__(self, findings, rotated=None):
        super().__init__()
        self.findings, self.rotated = findings, rotated

    def command(self, *args, **kwargs):
        if args[0] == "create":
            self.output = next(
                part.split(",")[1].removeprefix("src=")
                for part in map(str, args)
                if part.startswith("type=bind") and "dst=/output" in part
            )
        if args[0] == "start":
            (Path(self.output) / "findings.json").write_text(self.findings)
            if self.rotated:
                login = Path(self.native) / "auth.json"
                login.write_text(login.read_text().replace(SECRET, self.rotated))
        return super().command(*args, **kwargs)


@pytest.mark.skipif(sys.version_info[:2] != (3, 13), reason="pinned Plugin SDK needs 3.13")
@pytest.mark.parametrize(
    ("findings", "rotated", "kept"),
    [
        (VALID, None, True),
        (quoting(SECRET), None, False),
        (quoting("rotated-access_token"), "rotated-access_token", False),
        (quoting(SECRET), "rotated-access_token", False),
        (VALID, "rotated-access_token", True),
    ],
    ids=["clean", "quoted", "rotated", "quoted-before-rotation", "clean-after-rotation"],
)
def test_a_review_that_quotes_its_login_is_recorded_without_it(review, findings, rotated, kept):
    profile = with_login(review)
    host = DockerHost(
        docker=WritingDocker(findings, rotated),
        plugin_cache=Path(review["state_root"]).resolve() / "plugins",
        plugin_python=sys.executable,
    )
    record = run_benchmark(**{**review, "host": host})
    block = record.run_metadata["review"]
    if kept:
        assert execution_of(record) == ("completed", None, None)
        assert block["findings_status"] == "valid"
    else:
        assert execution_of(record) == ("failed", "findings", "findings_malformed")
        assert block["findings_problem"] == WITHHELD
    assert "access_token" not in json.dumps(record.manifest)
    assert profile.pending() is None


def test_findings_are_withheld_when_the_logins_secrets_are_not_all_known(review):
    with_login(review)
    # This host never harvested the login, so it cannot say what is a secret.
    record = run_benchmark(**review)
    assert execution_of(record) == ("failed", "findings", "findings_malformed")
    assert record.run_metadata["review"]["findings_problem"] == WITHHELD


def test_a_host_result_shows_no_secret_it_can_recognize():
    result = HostResult("run", {}, "name", "/w", "/e", 1)
    result.quotes_secret = lambda data: SECRET.encode() in data
    assert result.quotes_secret(SECRET.encode())
    assert "quotes_secret" not in result.to_dict() and SECRET not in repr(result)


# --- Batches, commands and the monitor ------------------------------------------------------


def write_batch(directory, *entries):
    directory.mkdir(exist_ok=True)
    base = '[[runs]]\nbuild_output="fixture"\nconstruct="bare"\n'
    text = 'format="karn-v5"\n' + "".join(base + entry + "\n" for entry in entries)
    (directory / "trial.toml").write_text(text)
    return directory


def test_the_scheduler_passes_each_entry_its_item(tmp_path):
    directory = write_batch(
        tmp_path / "batches",
        'benchmark="fra-review"\nreview_item="r01"',
        'benchmark="example"',
    )
    seen = []

    def execute(**kwargs):
        seen.append((kwargs["benchmark_id"], kwargs.get("review_item", "absent")))
        return completed(**kwargs)

    scheduler(tmp_path, directory, executor=execute).run_until_idle()
    assert sorted(seen) == [("example", "absent"), ("fra-review", "r01")]


@pytest.mark.parametrize(
    ("entry", "message"),
    [
        ('benchmark="fra-review"', "review_item_required:trial.toml"),
        ('benchmark="example"\nreview_item="r01"', "review_item_not_applicable:trial.toml"),
        ('benchmark="fra-review"\nreview_item="x"', "invalid_review_item:trial.toml"),
        ('benchmark="fra-review"\nreview_item=1', "invalid_review_item:trial.toml"),
    ],
)
def test_a_batch_with_a_wrong_item_is_refused_when_read(tmp_path, entry, message):
    from silverquillm.karn.batching import load_batch

    with pytest.raises(KarnError, match=message):
        load_batch(write_batch(tmp_path / "batches", entry) / "trial.toml")


def test_the_run_command_takes_an_item(review, monkeypatch):
    seen = {}

    def fake(**options):
        seen.update(options)
        raise KarnError("stop_here")

    monkeypatch.setattr(execution, "run_benchmark", fake)
    arguments = ["run", "--build-output", str(review["build_output"]), "--construct", "bare",
                 "--benchmark", "fra-review", "--review-item", "r01",
                 "--bench-root", str(review["bench_root"]), "--results-dir",
                 str(review["results_dir"]), "--results-repo", str(review["results_repo"])]  # fmt: skip
    done = CliRunner().invoke(main, arguments)
    assert "stop_here" in done.output and seen["review_item"] == "r01"


def test_grading_tools_refuse_or_skip_a_review(review, staged, tmp_path):  # noqa: F811
    run_benchmark(**review)
    repo, bench = ["--results-repo", str(staged.repo)], ["--bench-root", str(staged.bench_root)]
    refused = CliRunner().invoke(
        main,
        [
            "regrade",
            "--benchmark",
            "fra-review",
            "--out",
            str(tmp_path / "out"),
            "--results-dir",
            str(review["results_dir"]),
            *repo,
            *bench,
        ],
    )
    assert refused.exit_code != 0 and "review_benchmark_is_never_graded" in refused.output
    archived = CliRunner().invoke(
        main, ["results", "archive", "--run", "review-1", *repo,
               "--results-dir", str(review["results_dir"])],
    )  # fmt: skip
    assert archived.exit_code == 0 and "no_graded_workspace" in archived.output
    checked = CliRunner().invoke(main, ["results", "check", *repo])
    assert checked.exit_code == 0, checked.output
    assert not list((staged.repo / "exclusions").rglob("*review-1*"))


def test_the_monitor_names_the_item_of_live_queued_and_finished_reviews(review, tmp_path):
    record = run_benchmark(**review)
    killed({**review, "run_id": "review-2"})
    batches = write_batch(tmp_path / "batches", 'benchmark="fra-review"\nreview_item="p01"')
    monitor = Monitor(
        given={
            "runs_dir": review["results_dir"],
            "results_repo": review["results_repo"],
            "state_root": review["state_root"],
            "batches_dir": batches,
        },
        environ={"XDG_CONFIG_HOME": str(tmp_path / "config")},
        docker=lambda: ([], None),
        proc_locks=tmp_path / "none",
        follow_output=False,
    )
    document = snapshot_document(monitor.snapshot())
    assert document["counts"]["finished_total"] == 2  # The implementation under review too.
    live = {run["run_id"]: run["review_item"] for run in document["runs"]}
    assert live == {"review-2": "r01"}
    assert [r["review_item"] for b in document["queue"] for r in b["pending"]] == ["p01"]

    run_dir = review["results_dir"] / record.run_id
    detail = record_detail(run_dir / "run-record.json")
    assert detail is not None and workspace_view(run_dir).snapshots == []
