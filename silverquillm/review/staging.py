"""Stage a Review Item: the change under review, as a pull request presents it.

The staged Workspace holds two directories and nothing else. ``implementation/`` is a
repository of two commits, the code the implementer started from and their change on top;
``test-results/`` is what a pull request's CI would show. The implementer's own ``AGENTS.md``
stays in the repository, below the reviewer's working directory, so an agent CLI does not take
it for the reviewer's instructions.

Trees are committed with the archive's own plumbing, so no ``.gitattributes`` or
``.gitignore`` in the change alters or hides a file, and a fixed identity and date make both
commit ids a function of the item alone.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from silverquillm.karn.benchmark import (
    Benchmark,
    is_review_config,
    load_benchmark,
    selected_directories,
)
from silverquillm.karn.definition import KarnError, canonical, digest, inside
from silverquillm.karn.records import read_record
from silverquillm.karn.workspace_archive import Scratch, materialize
from silverquillm.results_repo import RESULTS_DIRNAME, InvalidRunRecordError

from .findings import FINDINGS_FILE
from .items import ReviewItem, StoredChange, read_item, read_test_results
from .layout import BENCHMARK_ID, Layout
from .neutral_wording import check, reword
from .results_page import render_test_results
from .stored_change import locked_workspace, rebuild_stored

IMPLEMENTATION = "implementation"
TEST_RESULTS_PAGE = "test-results/results.md"
BRANCH = "main"
BEFORE_MESSAGE = "Workspace before the change"
CHANGE_MESSAGE = "Implement the selected cards"
# The archive's own identity names the benchmark and dates commits to 1970; git shows both.
AUTHOR = {
    "GIT_AUTHOR_NAME": "Developer",
    "GIT_AUTHOR_EMAIL": "developer@example.invalid",
    "GIT_AUTHOR_DATE": "2026-10-01T09:00:00+0000",
    "GIT_COMMITTER_NAME": "Developer",
    "GIT_COMMITTER_EMAIL": "developer@example.invalid",
    "GIT_COMMITTER_DATE": "2026-10-01T09:00:00+0000",
}
CARDS_FIELD = "{{CARDS}}"
FINDINGS_FIELD = "{{FINDINGS_PATH}}"


@dataclass(frozen=True)
class ReviewBenchmark:
    config: dict
    reviewed: Benchmark
    prompt_template: str
    id: str = BENCHMARK_ID

    @property
    def identity(self) -> dict:
        return {
            "id": self.id,
            "configuration_digest": digest(canonical(self.config)),
            "target_set": self.reviewed.target_set,
            "cards": self.reviewed.cards,
        }


def load_review_benchmark(bench_root: Path) -> ReviewBenchmark:
    root = Path(bench_root).resolve() / "benchmarks" / BENCHMARK_ID
    try:
        config = json.loads((root / "config.json").read_text())
        template = (root / "prompt.md").read_text()
        if not is_review_config(config) or config.get("id") != BENCHMARK_ID:
            raise ValueError
        if any(template.count(field) != 1 for field in (CARDS_FIELD, FINDINGS_FIELD)):
            raise ValueError
        reviewed = config["reviews"]
    except (OSError, ValueError, KeyError):
        raise KarnError("benchmark_unavailable:" + BENCHMARK_ID) from None
    return ReviewBenchmark(config, load_benchmark(bench_root, reviewed), template)


def output_mount(runtime: dict) -> dict:
    """The definition's one output mount a candidate can write."""
    mounts = [
        mount
        for mount in runtime["mounts"]
        if mount["purpose"] == "output"
        and mount["access"] == "read_write"
        and mount.get("exposure", "container") == "container"
    ]
    if len(mounts) != 1:
        raise KarnError("review_needs_one_writable_output_mount")
    return mounts[0]


def findings_path(runtime: dict) -> str:
    """Where a candidate writes its Findings, inside its container."""
    return str(PurePosixPath(output_mount(runtime)["target"]) / FINDINGS_FILE)


@dataclass(frozen=True)
class Change:
    """A Review Item's two trees, the second without the item's omitted paths."""

    item: ReviewItem
    python: str | None
    """The Python the implementation was made on; None for a run from before that was recorded."""
    before: Path
    after: Path


def _omit(before: Path, after: Path, omitted: tuple[str, ...]) -> None:
    for relative in omitted:
        path = inside(after, relative)
        if not path.is_file() or (before / relative).exists():
            raise KarnError("review_omitted_path_is_no_added_file:" + relative)
        path.unlink()


@contextmanager
def rebuilt_change(
    benchmark: ReviewBenchmark, results_repo: Path, item_id: str
) -> Iterator[Change]:
    """The item's trees as a reviewer sees them, verified against what the item's source states."""
    repo = Path(results_repo).absolute()
    item = read_item(Layout(repo).item(item_id))
    if item.id != item_id:
        raise KarnError("review_item_names_another:" + item_id)
    with tempfile.TemporaryDirectory(prefix="sq-review-") as root:
        before, after = Path(root) / "before", Path(root) / "after"
        if isinstance(item.source, StoredChange):
            rebuild_stored(repo, item, locked_workspace(benchmark.reviewed), after, before)
            python = item.source.python
        else:
            python = _rebuild_run(benchmark, repo, item, before, after)
        _omit(before, after, item.omitted_paths)
        yield Change(item, python, before, after)


def _rebuild_run(
    benchmark: ReviewBenchmark, repo: Path, item: ReviewItem, before: Path, after: Path
) -> str | None:
    """Rebuild the item's run into the two directories; the Python it was graded on."""
    source = item.source
    try:
        record = read_record(repo / RESULTS_DIRNAME / source.candidate_hash / source.run_id)
    except InvalidRunRecordError:
        raise KarnError("review_item_record_unavailable:" + item.id) from None
    if record.benchmark != benchmark.reviewed.id:
        raise KarnError("review_item_is_of_another_benchmark:" + item.id)
    materialize(repo, record, after, baseline=before)
    return (record.run_metadata.get("grading_isolation") or {}).get("candidate_python")


def _commit(change: Change, repository: Path) -> tuple[str, str]:
    """Write the change into *repository* as two commits; their ids."""
    with tempfile.TemporaryDirectory(prefix="sq-review-git-") as root:
        scratch = Scratch(Path(root))
        scratch.environment.update(AUTHOR)
        before, after = scratch.tree(change.before), scratch.tree(change.after)
        if before == after:
            raise KarnError("review_item_changes_nothing:" + change.item.id)
        first = scratch.git("commit-tree", before, "-m", BEFORE_MESSAGE).decode().strip()
        second = scratch.git("commit-tree", after, "-p", first, "-m", CHANGE_MESSAGE)
        second = second.decode().strip()
        reference = "refs/heads/" + BRANCH
        scratch.git("update-ref", reference, second)
        scratch.write_tree(after, repository)
        _git(repository, "-c", "init.defaultBranch=" + BRANCH, "init", "--quiet", "--template=")
        _git(
            repository, "fetch", "--quiet", "--no-write-fetch-head", "--no-tags",
            "--update-head-ok", str(scratch.git_dir), f"{reference}:{reference}",
        )  # fmt: skip
        # The index comes from the commit, so git compares the files with what was committed.
        _git(repository, "read-tree", "HEAD")
        _git(repository, "update-index", "-q", "--refresh", check=False)
    return first, second


def _git(repository: Path, *arguments: str, check: bool = True) -> None:
    environment = {
        "PATH": os.environ.get("PATH", os.defpath),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
    }
    try:
        done = subprocess.run(
            [
                "git",
                "-C",
                str(repository),
                "-c",
                "core.hooksPath=/dev/null",
                # A reflog would keep the scratch repository's path.
                "-c",
                "core.logAllRefUpdates=false",
                *arguments,
            ],
            env=environment,
            capture_output=True,
            timeout=120,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise KarnError("review_staging_git_failed:" + arguments[0]) from None
    if check and done.returncode:
        raise KarnError("review_staging_git_failed:" + arguments[0])


def stage_review(
    benchmark: ReviewBenchmark,
    results_repo: Path,
    item_id: str,
    destination: Path,
    findings: str,
) -> tuple[str, dict]:
    """Stage *item_id* into the new directory *destination*: the prompt, which sends the
    Findings to the path *findings*, and the run's ``benchmark_input``."""
    results_file = Layout(results_repo).test_results(item_id)
    if not results_file.is_file():
        raise KarnError("review_item_has_no_test_results:" + item_id)
    results = read_test_results(results_file)
    results_page = render_test_results(results).encode()
    destination = Path(destination).absolute()
    with rebuilt_change(benchmark, results_repo, item_id) as change:
        # From the baseline: the author's change must not decide what they were asked to do.
        assigned = [
            f"- {json.loads((change.before / path / 'card_spec.json').read_bytes())['name']} (`{path}`)"
            for path in selected_directories(benchmark.reviewed, change.before)
        ]
        prompt = benchmark.prompt_template.replace(CARDS_FIELD, "\n".join(assigned))
        prompt = prompt.replace(FINDINGS_FIELD, findings)
        check("prompt", prompt.encode())
        check(TEST_RESULTS_PAGE, results_page)
        reword(change.before)
        reword(change.after)
        try:
            destination.mkdir(mode=0o700, parents=True, exist_ok=False)
        except FileExistsError:
            raise KarnError("review_destination_exists") from None
        try:
            before, after = _commit(change, destination / IMPLEMENTATION)
            page = destination / TEST_RESULTS_PAGE
            page.parent.mkdir()
            page.write_bytes(results_page)
        except BaseException:
            shutil.rmtree(destination, ignore_errors=True)
            raise
    return prompt, {
        **benchmark.identity,
        "review_item": item_id,
        # The commits stand for the whole diff, deletions and file modes included, which a
        # digest of the files on disk would miss.
        "workspace_digest": digest(canonical([before, after, digest(results_page)])),
        "baseline_commit": before,
        "change_commit": after,
        "prompt_digest": digest(prompt.encode()),
    }
