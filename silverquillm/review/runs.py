"""What a Benchmark Run does differently when it reviews a Review Item.

The run path in ``silverquillm.karn`` stays the one every run takes: logins, telemetry, Usage
Limits and cost are the same. A review stages a finished change instead of a task, gets a
read-only Workspace and no test toolchain, and leaves Findings instead of code to grade.
"""

from __future__ import annotations

import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from silverquillm.karn.definition import KarnError

from .findings import read_findings
from .layout import Layout
from .staging import (
    ReviewBenchmark,
    findings_path,
    load_review_benchmark,
    output_mount,
    stage_review,
)


@dataclass(frozen=True)
class ReviewTask:
    """One Review Item as the run path sees a benchmark: an id, an identity and staging."""

    benchmark: ReviewBenchmark
    item: str
    results_repo: Path
    findings: str
    """Where the prompt sends the Findings, inside the candidate's container."""

    @property
    def id(self) -> str:
        return self.benchmark.id

    @property
    def identity(self) -> dict:
        return {**self.benchmark.identity, "review_item": self.item}

    def stage(self, destination: Path) -> tuple[str, dict]:
        return stage_review(
            self.benchmark, self.results_repo, self.item, destination, self.findings
        )


def load_review_task(bench_root: Path, results_repo: Path, item: str, runtime: dict) -> ReviewTask:
    """The review of *item* by a candidate with *runtime*, refused here, before a login is
    held or any evidence exists, when either is not fit for it.

    Staging is what proves an item ready, so it is staged once here and discarded.
    """
    benchmark = load_review_benchmark(bench_root)
    check_workspace_mounts(runtime)
    refuse_declared_findings_file(runtime)
    layout = Layout(results_repo)
    if not layout.item(item).is_file() or not layout.test_results(item).is_file():
        raise KarnError("review_item_unavailable:" + item)
    task = ReviewTask(benchmark, item, Path(results_repo), findings_path(runtime))
    with tempfile.TemporaryDirectory(prefix="sq-review-ready-") as scratch:
        try:
            task.stage(Path(scratch) / "workspace")
        except OSError:
            raise KarnError("review_item_unavailable:" + item) from None
    return task


def _visible_mounts(runtime: dict) -> dict[str, dict]:
    """The mounts the container sees, by name. A host-only one has no target, and no declared
    file may name it."""
    return {
        row["name"]: row
        for row in runtime["mounts"]
        if row.get("exposure", "container") == "container"
    }


def check_workspace_mounts(runtime: dict) -> None:
    """Refuse a definition that shows the reviewer no Workspace, or by which the host would
    mount or write anything below it.

    A mount or file bound there would stay writable over the read-only Workspace, or put
    something of the host's among the files under review.
    """
    mounts = _visible_mounts(runtime)
    workspaces = [row["target"] for row in mounts.values() if row["purpose"] == "workspace"]
    if not workspaces:
        raise KarnError("review_needs_a_workspace_mount")
    placed = [
        (name, row["target"]) for name, row in mounts.items() if row["purpose"] != "workspace"
    ]
    # Includes the bootstrap's identity and handoff, which the host binds one by one: a
    # definition has to declare both as file surfaces.
    for row in runtime["files"]:
        path = PurePosixPath(mounts[row["mount"]]["target"]) / row["path"]
        placed.append((row["name"], path))
    if codex_home := runtime["environment"].get("CODEX_HOME"):
        # The host binds its telemetry configuration there.
        placed.append(("CODEX_HOME", codex_home))
    for name, path in placed:
        if any(PurePosixPath(path).is_relative_to(workspace) for workspace in workspaces):
            raise KarnError("review_workspace_holds_host_path:" + name)


def refuse_declared_findings_file(runtime: dict) -> None:
    """Refuse a definition that declares the Findings file as a file of its own.

    The host would copy a declared result into the record by itself, past the check for login
    secrets and whatever the Findings come to.
    """
    mounts = _visible_mounts(runtime)
    findings = PurePosixPath(findings_path(runtime))
    for row in runtime["files"]:
        if PurePosixPath(mounts[row["mount"]]["target"]) / row["path"] == findings:
            raise KarnError("review_findings_file_is_declared:" + row["name"])


def harvest(
    item: str, runtime: dict, evidence: Path, *, quotes_secret: Callable[[bytes], bool] | None
) -> dict:
    """The record's ``review`` block, read once the candidate's container has stopped.

    *quotes_secret* recognizes the login's secrets; None, when they are not all known, keeps
    nothing of the file.

    The mount's directory on the host is the bench's own; everything in it is the reviewer's,
    so only the one named file is read, through no link and up to a size limit.
    """
    directory = Path(evidence) / "mounts" / output_mount(runtime)["name"]
    found = read_findings(directory, quotes_secret=quotes_secret or (lambda data: True))
    return found.to_record(item)


def settle_outcome(observed, block: dict | None) -> None:
    """A review whose container exited cleanly without valid Findings failed. Any other
    outcome, such as a deadline, stays what it was."""
    status = block["findings_status"] if block is not None else "not_harvested"
    if observed.status == "completed" and status != "valid":
        observed.status, observed.failure_stage = "failed", "findings"
        observed.error = "findings_" + status
