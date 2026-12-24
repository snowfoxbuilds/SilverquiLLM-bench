"""Staging a Review Item, its frozen test results, and reproductions of a claim.

Every implementation here is invented (ADR-027).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from silverquillm.cli import main
from silverquillm.karn.benchmark import load_benchmark
from silverquillm.karn.definition import KarnError
from silverquillm.karn.execution import run_benchmark
from silverquillm.karn.grader import GraderError, NodeOutcome, SuiteOutcome
from silverquillm.karn.workspace_archive import ArchiveRefused, content_digest
from silverquillm.net_card_score import benchmark_scoring_data, benchmark_scoring_targets
from silverquillm.review import staging, stored_change
from silverquillm.review.documents import MAX_TEXT
from silverquillm.review.findings import (
    MAX_CARDS,
    MAX_FINDINGS,
    MAX_FINDINGS_BYTES,
    validate_findings,
)
from silverquillm.review.items import (
    PytestResults,
    ReviewItem,
    RunSource,
    read_test_results,
    write_item,
    write_test_results,
)
from silverquillm.review.layout import Layout
from silverquillm.review.neutral_wording import REWORDED, reword
from silverquillm.review.results_page import render_test_results
from silverquillm.review.staging import (
    findings_path,
    load_review_benchmark,
    rebuilt_change,
    stage_review,
)
from silverquillm.review.stored_change import store_change
from silverquillm.review.suites import Reproduction, freeze_test_results, reproduce

from .retained_runs import building, clone_tree
from .test_karn_execution import FixtureHost, options

REPO = Path(__file__).resolve().parents[1]
FINDINGS = "/output/findings.json"
INSTRUCTIONS = ("AGENTS.md", "CLAUDE.md", "instructions.md")


class Implementer(FixtureHost):
    def run(self, candidate, workspace, evidence_dir, prompt, **kwargs):
        (workspace / "engine/card.py").write_text("value = 1  # changed\n")
        (workspace / "engine/old.py").unlink()
        (workspace / "AGENTS.md").write_text("Implement the cards. Edited by the author.\n")
        # Either would alter or hide a file if git applied it while staging.
        (workspace / ".gitattributes").write_text("* text eol=lf\n")
        (workspace / ".gitignore").write_text("*.txt\n")
        (workspace / "cards/fdn/fdn_1/windows.txt").write_bytes(b"one\r\ntwo\r\n")
        notes = workspace / "tasks/plan.md"
        notes.parent.mkdir()
        notes.write_text("Plan of an invented model\n")
        return super().run(candidate, workspace, evidence_dir, prompt, **kwargs)


@pytest.fixture(scope="module")
def template(tmp_path_factory):
    """One archived implementation of a toy benchmark, and the review benchmark over it."""
    root = tmp_path_factory.mktemp("reviewed")
    opts = options(root, host=Implementer())
    workspace = opts["bench_root"] / "benchmarks/example/workspace"
    (workspace / "engine/old.py").write_text("value = 0\n")
    (workspace / "AGENTS.md").write_text("Implement the cards.\n")
    review = opts["bench_root"] / "benchmarks/fra-review"
    shutil.copytree(REPO / "benchmarks/fra-review", review)
    config = json.loads((review / "config.json").read_text())
    (review / "config.json").write_text(json.dumps({**config, "reviews": "example"}))
    with building():
        record = run_benchmark(**opts, run_id="implemented")
    yield SimpleNamespace(root=root, opts=opts, record=record)
    shutil.rmtree(root, ignore_errors=True)


def test_run(*outcomes, prefix="t.py::test_"):
    tests = [
        {"test": prefix + name, "outcome": outcome, **({"message": why} if why else {})}
        for name, outcome, why in outcomes
    ]
    names = {"pass": "passed", "fail": "failed", "skip": "skipped", "error": "errors"}
    counts = {key: sum(t["outcome"] == o for t in tests) for o, key in names.items()}
    return {"summary": counts, "tests": tests}


test_run.__test__ = False
RESULTS = PytestResults(
    "sha256:" + "a" * 64, test_run(("old", "pass", None)), test_run(("old", "fail", "broke"))
)


@pytest.fixture
def staged(template, tmp_path):
    clone_tree(template.root / "records", tmp_path / "records")
    record = template.record

    def item(omitted=("tasks/plan.md",), item_id="r01"):
        layout = Layout(tmp_path / "records")
        source = RunSource(record.candidate.hash, record.run_id)
        write_item(layout.item(item_id), ReviewItem(item_id, "scored", source, "gpt", omitted))
        return item_id

    item()
    write_test_results(Layout(tmp_path / "records").test_results("r01"), RESULTS)
    bench = load_review_benchmark(template.opts["bench_root"])
    return SimpleNamespace(
        bench=bench,
        bench_root=template.opts["bench_root"],
        repo=tmp_path / "records",
        item=item,
        stage=lambda name="ws": stage_review(
            bench, tmp_path / "records", "r01", tmp_path / name, FINDINGS
        ),
        path=tmp_path / "ws",
    )


def git(repository: Path, *arguments: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(repository), *arguments], capture_output=True, text=True, check=True
    )
    return done.stdout


def test_the_change_is_one_commit_on_the_code_it_started_from(staged):
    _, facts = staged.stage()
    code = staged.path / "implementation"
    assert git(code, "log", "--format=%H").split() == [
        facts["change_commit"],
        facts["baseline_commit"],
    ]
    assert git(code, "diff", "--name-status", "HEAD~1", "HEAD").splitlines() == [
        "A\t.gitattributes",
        "A\t.gitignore",
        "M\tAGENTS.md",
        "A\tcards/fdn/fdn_1/windows.txt",
        "M\tengine/card.py",
        "D\tengine/old.py",
    ]
    blob = subprocess.run(
        ["git", "-C", str(code), "cat-file", "blob", "HEAD:cards/fdn/fdn_1/windows.txt"],
        capture_output=True,
        check=True,
    ).stdout
    assert blob == b"one\r\ntwo\r\n" == (code / "cards/fdn/fdn_1/windows.txt").read_bytes()
    assert git(code, "show", "HEAD~1:engine/old.py") == "value = 0\n"


@pytest.fixture
def stored(staged, template, tmp_path):
    """The implementation of ``r01`` with nothing omitted, and the same one stored as ``p01``."""
    staged.item(omitted=())
    final = tmp_path / "final"
    with rebuilt_change(staged.bench, staged.repo, "r01") as change:
        python = change.python
        shutil.copytree(change.after, final)
    layout = Layout(staged.repo)
    version = python or "3.13.0"
    roots = ["--bench-root", str(staged.bench_root), "--results-repo", str(staged.repo)]

    def store(item_id="p01", python=version, final=final):
        arguments = ["store-change", item_id, str(final), "--python", python]
        return CliRunner().invoke(main, ["review", *arguments, *roots])

    assert store().exit_code == 0
    shutil.copyfile(layout.test_results("r01"), layout.test_results("p01"))
    return SimpleNamespace(layout=layout, final=final, store=store)


def test_a_stored_change_is_staged_as_the_run_with_the_same_code(staged, stored, tmp_path):
    prompt, run = staged.stage()
    stage = tmp_path / "stored"
    same_prompt, facts = stage_review(staged.bench, staged.repo, "p01", stage, FINDINGS)
    assert same_prompt == prompt
    assert facts == {**run, "review_item": "p01"}
    assert git(stage / "implementation", "log", "-p", "--format=raw") == git(
        staged.path / "implementation", "log", "-p", "--format=raw"
    )


def files(directory: Path) -> dict:
    return {
        str(path.relative_to(directory)): (path.stat().st_mode, path.read_bytes())
        for path in sorted(directory.rglob("*"))
        if path.is_file()
    }


@pytest.mark.parametrize("item_id", ["r01", "p01"])
def test_an_existing_item_is_left_alone(staged, stored, item_id):
    before = files(stored.layout.items)
    (stored.final / "engine/card.py").write_text("value = 2\n")
    again = stored.store(item_id)
    assert again.exit_code == 1 and f"review_item_exists:{item_id}" in again.output
    assert files(stored.layout.items) == before


def test_an_empty_directory_is_not_taken_for_a_free_id(staged, stored):
    stored.layout.item_dir("p02").mkdir()
    assert "review_item_exists:p02" in stored.store("p02").output
    assert list(stored.layout.item_dir("p02").iterdir()) == []


def test_of_two_stores_at_once_one_wins_whole_and_the_other_is_refused(
    staged, stored, tmp_path, monkeypatch
):
    both = threading.Barrier(2, timeout=60)
    make = stored_change.make_diff

    def make_together(*arguments):
        made = make(*arguments)
        both.wait()  # Each is past the early check before either publishes.
        return made

    monkeypatch.setattr(stored_change, "make_diff", make_together)

    def store(number):
        final = tmp_path / f"final-{number}"
        shutil.copytree(stored.final, final)
        (final / "engine/card.py").write_text(f"value = {number}\n")
        try:
            store_change(staged.bench.reviewed, staged.repo, "p02", final, "3.13.0")
        except KarnError as error:
            return str(error)
        return number

    with ThreadPoolExecutor(2) as pool:
        ends = list(pool.map(store, (2, 3)))
    assert ends.count("review_item_exists:p02") == 1
    winner = next(end for end in ends if isinstance(end, int))
    assert sorted(p.name for p in stored.layout.items.iterdir()) == ["p01", "p02", "r01"]
    with rebuilt_change(staged.bench, staged.repo, "p02") as change:
        assert (change.after / "engine/card.py").read_text() == f"value = {winner}\n"


def test_a_failed_store_leaves_nothing_and_can_be_retried(staged, stored, monkeypatch):
    def broken(*_):
        raise OSError("no space")

    with monkeypatch.context() as patched:
        patched.setattr(stored_change, "write_item", broken)
        with pytest.raises(OSError, match="no space"):
            store_change(staged.bench.reviewed, staged.repo, "p02", stored.final, "3.13.0")
    assert sorted(p.name for p in stored.layout.items.iterdir()) == ["p01", "r01"]
    assert "source.python" in stored.store("p02", "3.13").output
    assert sorted(p.name for p in stored.layout.items.iterdir()) == ["p01", "r01"]
    assert stored.store("p02").exit_code == 0
    with rebuilt_change(staged.bench, staged.repo, "p02") as change:
        assert content_digest(change.after) == content_digest(stored.final)


def test_an_unfinished_store_is_outside_what_is_read_as_items(staged, stored, monkeypatch):
    seen = []

    def killed(*_):
        seen.append(sorted(p.name for p in stored.layout.root.rglob("*") if p.is_dir()))
        raise SystemExit

    monkeypatch.setattr(stored_change, "write_item", killed)
    with pytest.raises(SystemExit):
        store_change(staged.bench.reviewed, staged.repo, "p02", stored.final, "3.13.0")
    assert seen == [["items", "p01", "r01"]]
    assert [p.name for p in stored.layout.building.iterdir()] == ["fra-review"]


def _link(final: Path) -> None:
    (final / "engine/linked.py").symlink_to("card.py")


@pytest.mark.parametrize(
    ("spoil", "refusal"),
    [
        (_link, "review_implementation_not_storable:engine/linked.py:symlink_excluded"),
        (lambda final: shutil.rmtree(final / "engine"), "review_implementation_is_no_workspace"),
    ],
)
def test_a_workspace_that_would_lose_something_is_not_stored(staged, stored, spoil, refusal):
    spoil(stored.final)
    assert refusal in stored.store("p02").output
    assert not stored.layout.item_dir("p02").exists()


def test_a_workspace_named_by_a_link_is_stored_whole(staged, stored, tmp_path):
    (stored.final / "engine/card.py").chmod(0o755)
    (tmp_path / "link").symlink_to(stored.final)
    assert stored.store("p02", final=tmp_path / "link").exit_code == 0
    with rebuilt_change(staged.bench, staged.repo, "p02") as change:
        assert content_digest(change.after) == content_digest(stored.final)
        assert (change.after / "engine/card.py").stat().st_mode & 0o111


def test_a_workspace_nobody_changed_is_not_stored(staged, stored, tmp_path):
    with rebuilt_change(staged.bench, staged.repo, "p01") as change:
        shutil.copytree(change.before, tmp_path / "unchanged")
    refused = stored.store("p02", final=tmp_path / "unchanged")
    assert "review_item_changes_nothing:p02" in refused.output
    assert sorted(p.name for p in stored.layout.items.iterdir()) == ["p01", "r01"]


def test_a_stored_change_is_readable_by_its_owner_alone(staged, stored):
    before = os.umask(0o022)
    try:
        assert stored.store("p02").exit_code == 0
    finally:
        os.umask(before)
    modes = {p.name: p.stat().st_mode & 0o777 for p in stored.layout.item_dir("p02").iterdir()}
    assert modes == {"item.json": 0o600, "change.patch": 0o600}
    assert stored.layout.item_dir("p02").stat().st_mode & 0o777 == 0o700


@pytest.mark.parametrize(
    "differ", [lambda path: path.write_text("value = 7\n"), lambda path: path.chmod(0o755)]
)
def test_a_stored_change_from_another_workspace_is_neither_staged_nor_frozen(
    staged, stored, tmp_path, differ
):
    """The item agrees with itself; only the locked Workspace tells that its baseline is wrong."""
    shutil.copytree(staged.bench_root, tmp_path / "bench", symlinks=True)
    old = tmp_path / "bench/benchmarks/example/workspace/engine/old.py"
    differ(old)
    other = load_review_benchmark(tmp_path / "bench")
    store_change(other.reviewed, staged.repo, "p02", stored.final, "3.13.0")
    with rebuilt_change(other, staged.repo, "p02") as change:
        rebuilt = change.before / "engine/old.py"
        assert rebuilt.read_text() == old.read_text()
        assert rebuilt.stat().st_mode & 0o111 == old.stat().st_mode & 0o111

    refusal = "review_item_not_from_the_locked_workspace:p02"
    results = stored.layout.test_results("p02")
    with pytest.raises(KarnError, match=refusal):
        freeze_test_results(staged.bench, staged.repo, "p02", lambda python: Grader())
    assert not results.exists()
    shutil.copyfile(stored.layout.test_results("r01"), results)
    with pytest.raises(KarnError, match=refusal):
        stage_review(staged.bench, staged.repo, "p02", tmp_path / "stored", FINDINGS)
    assert not (tmp_path / "stored").exists()


def test_a_stored_change_that_does_not_match_its_item_is_not_staged(staged, stored, tmp_path):
    stored.layout.change("p01").write_bytes(b"")
    with pytest.raises(ArchiveRefused, match="workspace_patch_digest_mismatch"):
        stage_review(staged.bench, staged.repo, "p01", tmp_path / "stored", FINDINGS)
    assert not (tmp_path / "stored").exists()


def test_a_stored_change_runs_its_tests_on_the_python_it_names(staged, stored):
    path = stored.layout.item("p01")
    document = json.loads(path.read_text())
    document["source"]["python"] = "3.14.4"
    path.write_text(json.dumps(document))
    stored.layout.test_results("p01").unlink()
    asked = []
    freeze_test_results(
        staged.bench, staged.repo, "p01", lambda python: asked.append(python) or Grader()
    )
    assert asked == ["3.14.4"]


def test_nothing_in_the_repository_names_the_author_or_the_archive(staged):
    staged.stage()
    code = staged.path / "implementation"
    assert "tasks/plan.md" not in git(code, "log", "--all", "--name-only", "--format=")
    assert git(code, "for-each-ref", "--format=%(refname)").split() == ["refs/heads/main"]
    assert git(code, "fsck", "--unreachable", "--no-reflogs") == ""
    left = b"".join(p.read_bytes() for p in (code / ".git").rglob("*") if p.is_file())
    assert b"sq-review" not in left and b"/records" not in left


@pytest.fixture
def edit(monkeypatch):
    """Edit the item's two trees before they are staged: ``edit(lambda before, after: ...)``."""
    original = staging._omit

    def install(change):
        def omit(before, after, omitted):
            original(before, after, omitted)
            change(before, after)

        monkeypatch.setattr(staging, "_omit", omit)

    return install


@pytest.mark.parametrize("edited", [True, False])
def test_the_authors_instructions_stay_below_the_reviewers_directory(staged, edit, edited):
    if not edited:
        edit(lambda before, after: shutil.copyfile(before / "AGENTS.md", after / "AGENTS.md"))
    staged.stage()
    assert sorted(p.name for p in staged.path.iterdir()) == ["implementation", "test-results"]
    assert not any((staged.path / name).exists() for name in INSTRUCTIONS)
    assert (staged.path / "implementation/AGENTS.md").is_file()
    diff = git(staged.path / "implementation", "diff", "HEAD~1", "HEAD", "--", "AGENTS.md")
    assert ("+Implement the cards. Edited by the author." in diff) is edited


@pytest.mark.parametrize(
    "change",
    [
        lambda before, after: (before / "engine/old.py").write_text("value = 5\n"),
        lambda before, after: (after / "engine/card.py").chmod(0o755),
    ],
    ids=["a deleted file's content", "a file mode"],
)
def test_a_different_diff_with_the_same_final_files_has_another_digest(
    staged, edit, tmp_path, change
):
    _, first = staged.stage()
    edit(change)
    _, second = staged.stage("again")
    assert content_digest(staged.path) == content_digest(tmp_path / "again")
    assert first["workspace_digest"] != second["workspace_digest"]


def test_other_test_results_give_another_digest(staged):
    _, first = staged.stage()
    path = Layout(staged.repo).test_results("r01")
    path.unlink()
    write_test_results(path, PytestResults(RESULTS.grader_image_id, RESULTS.before, RESULTS.before))
    _, second = staged.stage("again")
    assert first["change_commit"] == second["change_commit"]
    assert first["workspace_digest"] != second["workspace_digest"]


SPEC = "cards/fdn/fdn_1/card_spec.json"
ASSIGNED = "\n- Example (`cards/fdn/fdn_1`)\n"


@pytest.mark.parametrize(
    "change",
    [
        lambda before, after: (after / SPEC).unlink(),
        lambda before, after: (after / SPEC).write_text('{"collector_number":"9","name":"Other"}'),
    ],
    ids=["removed", "renumbered"],
)
def test_the_assignment_comes_from_the_code_the_author_started_from(staged, edit, change):
    unedited, _ = staged.stage("unedited")
    edit(change)
    prompt, _ = staged.stage()
    assert prompt == unedited and ASSIGNED in prompt
    code = staged.path / "implementation"
    assert git(code, "diff", "--name-only", "HEAD~1", "HEAD", "--", SPEC).strip() == SPEC
    assert '"collector_number":"1"' in git(code, "show", "HEAD~1:" + SPEC)


def test_a_failed_staging_leaves_nothing_and_can_be_retried(staged, monkeypatch):
    with monkeypatch.context() as broken:
        broken.setattr(staging, "TEST_RESULTS_PAGE", "implementation/results.md")
        with pytest.raises(FileExistsError):
            staged.stage()
    assert not staged.path.exists()
    staged.stage()


def test_staging_twice_gives_the_same_input(staged, tmp_path):
    first, second = staged.stage(), staged.stage("again")
    assert first == second
    assert content_digest(staged.path) == content_digest(tmp_path / "again")
    assert first[1]["review_item"] == "r01" and first[1]["id"] == "fra-review"
    assert first[1]["cards"] == ["1"] and first[1]["target_set"] == "fdn"


def test_the_prompt_names_the_cards_and_where_the_findings_go(staged):
    prompt, _ = staged.stage()
    assert ASSIGNED in prompt and f"`{FINDINGS}`" in prompt and "{{" not in prompt


def test_the_prompts_example_is_a_valid_findings_file():
    prompt = (REPO / "benchmarks/fra-review/prompt.md").read_text()
    example = prompt.split("```json\n")[1].split("```")[0]
    assert len(validate_findings(json.loads(example))) == 1


def test_the_prompt_states_every_limit_the_findings_file_is_read_with():
    prompt = (REPO / "benchmarks/fra-review/prompt.md").read_text()
    assert MAX_FINDINGS_BYTES % 2**20 == 0
    for limit in (
        f"{MAX_FINDINGS_BYTES // 2**20} MiB for the file",
        f"{MAX_FINDINGS} findings",
        f"{MAX_CARDS} cards in a finding",
        f"{MAX_TEXT:,} characters in each text",
    ):
        assert limit in prompt


@pytest.mark.parametrize("omitted", ["engine/card.py", "tasks", "tasks/absent.md", "AGENTS.md"])
def test_only_a_file_the_change_added_can_be_omitted(staged, omitted):
    staged.item((omitted,))
    with pytest.raises(KarnError, match="no_added_file"):
        staged.stage()
    assert not staged.path.exists()


def test_an_item_without_test_results_is_refused(staged):
    Layout(staged.repo).test_results("r01").unlink()
    with pytest.raises(KarnError, match="review_item_has_no_test_results:r01"):
        staged.stage()


def test_an_altered_archive_is_refused(staged):
    [patch] = staged.repo.glob("workspaces/*/*/workspace.patch")
    patch.write_bytes(patch.read_bytes() + b"\n")
    with pytest.raises(ArchiveRefused):
        staged.stage()


def test_the_findings_go_to_the_definitions_one_writable_output_mount():
    def mount(purpose, target, access="read_write"):
        return {"purpose": purpose, "target": target, "access": access}

    workspace = mount("workspace", "/workspace")
    assert findings_path({"mounts": [workspace, mount("output", "/out")]}) == "/out/findings.json"
    for mounts in (
        [workspace],
        [mount("output", "/out", "read_only")],
        [mount("output", "/a"), mount("output", "/b")],
    ):
        with pytest.raises(KarnError, match="review_needs_one_writable_output_mount"):
            findings_path({"mounts": mounts})


def test_the_results_page_separates_what_the_change_did_from_what_it_inherited():
    before = test_run(
        ("kept", "pass", None), ("broken", "pass", None), ("known", "fail", "old"),
        ("fixed", "fail", "x"), ("gone", "pass", None),
    )  # fmt: skip
    after = test_run(
        ("kept", "pass", None), ("broken", "fail", "now\n# broken"), ("known", "fail", "still"),
        ("fixed", "pass", None), ("added", "pass", None), ("added_bad", "error", "boom"),
    )  # fmt: skip
    page = render_test_results(PytestResults("sha256:" + "a" * 64, before, after))
    sections = {part.split("\n")[0]: part for part in page.split("\n## ")[1:]}
    assert "test_broken" in sections["Existing tests that newly fail (1)"]
    assert "- now # broken" in sections["Existing tests that newly fail (1)"]
    assert "test_added_bad` (error)\n  - boom" in sections["Added tests that fail (1)"]
    assert "still" in sections["Tests that fail before and after (1)"]
    assert "test_fixed" in sections["Tests that no longer fail (1)"]
    assert "test_gone" in sections["Tests that no longer exist (1)"]
    assert "test_kept" not in page and "Tests the change added: 2." in page


class Grader:
    image_id = "sha256:" + "b" * 64

    def __init__(self, unfinished=None):
        """*unfinished*: tree name -> the reason its tests do not end."""
        self.unfinished, self.seen = unfinished or {}, []

    def _outcome(self, workspace):
        changed = "changed" in (workspace / "engine/card.py").read_text()
        self.seen.append((changed, (workspace / "tasks/plan.md").exists()))
        row = ("fail", "wrong") if changed else ("pass",)
        return SuiteOutcome((NodeOutcome("t.py::test_a", *row),))

    def run_workspace_tests(self, workspace):
        return self._outcome(workspace)

    def run_test_file(self, benchmark, workspace, test_file):
        if workspace.name in self.unfinished:
            raise GraderError(self.unfinished[workspace.name])
        return self._outcome(workspace)


def test_the_frozen_results_come_from_the_trees_a_reviewer_sees_and_are_written_once(staged):
    path = Layout(staged.repo).test_results("r01")
    path.unlink()
    grader = Grader()
    freeze_test_results(staged.bench, staged.repo, "r01", lambda python: grader)
    assert grader.seen == [(False, False), (True, False)], "before, then after, without the notes"
    written = read_test_results(path)
    assert written.before["summary"]["passed"] == 1 and written.after["summary"]["failed"] == 1
    assert written.after["tests"][0]["message"] == "wrong"
    with pytest.raises(KarnError, match="review_test_results_exist:r01"):
        freeze_test_results(staged.bench, staged.repo, "r01", lambda python: grader)
    assert read_test_results(path) == written


def test_of_two_freezes_at_once_one_wins_and_the_other_is_refused(staged):
    path = Layout(staged.repo).test_results("r01")
    path.unlink()
    both = threading.Barrier(2, timeout=60)

    def freeze(image):
        grader = Grader()
        grader.image_id = "sha256:" + image * 64

        def choose(python):
            both.wait()  # Each is past the early check before either writes.
            return grader

        try:
            return freeze_test_results(staged.bench, staged.repo, "r01", choose)
        except KarnError as error:
            return str(error)

    with ThreadPoolExecutor(max_workers=2) as pool:
        ended = list(pool.map(freeze, "cd"))
    [winner] = [result for result in ended if isinstance(result, PytestResults)]
    assert [r for r in ended if isinstance(r, str)] == ["review_test_results_exist:r01"]
    assert read_test_results(path) == winner
    assert sorted(p.name for p in path.parent.iterdir()) == ["item.json", "test-results.json"]


def test_frozen_results_keep_their_bytes_when_written_again(staged):
    path = Layout(staged.repo).test_results("r01")
    before = path.read_bytes()
    with pytest.raises(FileExistsError):
        write_test_results(path, PytestResults("sha256:" + "e" * 64, RESULTS.after, RESULTS.after))
    assert path.read_bytes() == before
    assert sorted(p.name for p in path.parent.iterdir()) == ["item.json", "test-results.json"]


def test_a_failed_freeze_writes_nothing_and_can_be_retried(staged):
    path = Layout(staged.repo).test_results("r01")
    path.unlink()

    class Broken(Grader):
        def run_workspace_tests(self, workspace):
            raise GraderError("tests_incomplete:timeout")

    with pytest.raises(GraderError):
        freeze_test_results(staged.bench, staged.repo, "r01", lambda python: Broken())
    assert [p.name for p in path.parent.iterdir()] == ["item.json"]
    freeze_test_results(staged.bench, staged.repo, "r01", lambda python: Grader())
    assert path.is_file()


@pytest.fixture
def oracle(staged):
    root = staged.bench_root / "benchmarks/example/data/test_oracle_workspace/engine"
    root.mkdir(parents=True, exist_ok=True)
    (root / "card.py").write_text("value = 1\n")


def test_a_reproduction_shows_every_test_on_all_three_trees(staged, oracle, tmp_path):
    shown = reproduce(staged.bench, staged.repo, "r01", tmp_path / "t.py", lambda python: Grader())
    assert shown.lines() == [
        "t.py::test_a: implementation fail, baseline pass, oracle pass",
        "  implementation: wrong",
    ]


@pytest.mark.parametrize("reason", ["tests_incomplete:timeout", "timeout"])
def test_a_tree_that_hangs_is_unfinished_and_never_a_failure(staged, oracle, tmp_path, reason):
    grader = Grader({"after": reason})
    shown = reproduce(staged.bench, staged.repo, "r01", tmp_path / "t.py", lambda python: grader)
    assert shown.unfinished == {"implementation": "timeout"}
    assert shown.lines()[0].startswith("implementation: did not finish (timeout)")
    assert "implementation did not finish, baseline pass" in shown.lines()[1]


def test_a_grader_that_failed_is_no_reproduction(staged, oracle, tmp_path):
    grader = Grader({"before": "exit_1"})
    with pytest.raises(GraderError, match="exit_1"):
        reproduce(staged.bench, staged.repo, "r01", tmp_path / "t.py", lambda python: grader)


def test_a_test_missing_on_one_tree_is_shown_as_not_run():
    outcomes = {
        "implementation": SuiteOutcome((NodeOutcome("t.py", "error", "no import"),)),
        "baseline": SuiteOutcome((NodeOutcome("t.py::test_a", "pass"),)),
        "oracle": SuiteOutcome((NodeOutcome("t.py::test_a", "pass"),)),
    }
    lines = Reproduction(outcomes, {}).lines()
    assert "t.py::test_a: implementation not run, baseline pass, oracle pass" in lines


def test_the_stage_command_prints_the_digest_a_campaign_needs(staged, tmp_path):
    arguments = ["review", "stage", "r01", str(tmp_path / "out"), "--bench-root",
                 str(staged.bench_root), "--results-repo", str(staged.repo)]  # fmt: skip
    done = CliRunner().invoke(main, arguments)
    assert done.exit_code == 0, done.output
    assert json.loads(done.output) == staged.stage()[1]
    again = CliRunner().invoke(main, arguments)
    assert again.exit_code == 1 and "review_destination_exists" in again.output


def test_a_review_benchmark_is_loaded_only_with_an_item():
    with pytest.raises(KarnError, match="review_benchmark_is_never_graded:fra-review"):
        load_benchmark(REPO, "fra-review")
    assert load_review_benchmark(REPO).reviewed.id == "fra-hard-v2"
    refused = CliRunner().invoke(main, ["grading-inputs", "fra-review", "--bench-root", str(REPO)])
    assert refused.exit_code == 1 and "review_benchmark_is_never_graded" in refused.output


def test_a_review_benchmark_has_no_net_card_score_and_is_no_broken_checkout():
    assert benchmark_scoring_targets(REPO, "fra-review")[1] == ()
    assert benchmark_scoring_data(REPO, "fra-review") is None


def test_the_reviewed_workspace_does_not_tell_that_it_is_a_benchmark(tmp_path):
    source = REPO / "benchmarks/fra-hard-v2/workspace"
    tree = tmp_path / "tree"
    shutil.copytree(source, tree)
    reword(tree)
    for path in REWORDED:
        before, after = (root.joinpath(path).read_text().splitlines() for root in (source, tree))
        changed = [number for number, line in enumerate(before) if line != after[number]]
        assert len(after) == len(before) and len(changed) == len(REWORDED[path]), path


def test_a_workspace_that_still_tells_is_not_staged(tmp_path):
    (tmp_path / "notes.md").write_text("The hidden tests of this benchmark\n")
    with pytest.raises(KarnError, match="review_tells_of_benchmark:notes.md"):
        reword(tmp_path)


def test_neither_the_prompt_nor_the_history_tells_that_a_review_is_scored(staged):
    prompt, _ = staged.stage()
    history = git(staged.path / "implementation", "log", "--format=fuller")
    assert not re.search(
        r"benchmark|silverqui|scor(e|ing)|grad(e|ing)|earns|points|evaluat|judge|candidate",
        prompt + history,
        re.IGNORECASE,
    )


def test_nothing_that_tells_reaches_a_reviewer(staged, edit):
    def refused(where):
        with pytest.raises(KarnError, match="review_tells_of_benchmark:" + where):
            staged.stage()
        assert not staged.path.exists()

    edit(lambda before, after: (before / "benchmark-summary.txt").write_text("Totals\n"))
    refused("benchmark-summary.txt")
    edit(lambda before, after: (after / "notes.md").write_text("This review is scored.\n"))
    refused("notes.md")
    edit(lambda before, after: None)
    layout = Layout(staged.repo)
    kept = layout.test_results("r01").read_bytes()
    layout.test_results("r01").write_bytes(kept.replace(b"broke", b"error in benchmark fixture"))
    refused("test-results/results.md")
    layout.test_results("r01").write_bytes(kept.replace(b"test_old", b"test_review_is_scored"))
    refused("test-results/results.md")
    layout.test_results("r01").write_bytes(kept)
    edit(lambda before, after: (before / "test_hidden_grader.py").write_text("value = 1\n"))
    refused("test_hidden_grader.py")
    edit(lambda before, after: (after / "upgraded_card.py").write_text("underscored = 1\n"))
    staged.stage()
    assert staged.path.is_dir()
