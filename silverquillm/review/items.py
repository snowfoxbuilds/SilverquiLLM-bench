"""Review Items: which implementation each one is, and its frozen pytest results."""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from silverquillm.karn.workspace_archive import OBJECT_ID

from .documents import (
    CANDIDATE_HASH,
    FORMAT_VERSION,
    RUN_ID,
    fields,
    integer,
    matching,
    one_of,
    read_document,
    refuse,
    relative_path,
    rows,
    sha256,
    sorted_unique,
    text,
    write_document,
    write_new_document,
)
from .layout import ITEM_ID, ROLES

FAMILIES = ("claude", "gpt")
#: Each outcome of a test and the summary count that totals it.
OUTCOMES = {"pass": "passed", "fail": "failed", "skip": "skipped", "error": "errors"}
WITH_MESSAGE = ("fail", "error")
MAX_MESSAGE = 4000
PYTHON_VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")


@dataclass(frozen=True)
class RunSource:
    """A finished run, whose Workspace Archive holds the implementation."""

    candidate_hash: str
    run_id: str

    def to_document(self) -> dict:
        return {"candidate_hash": self.candidate_hash, "run_id": self.run_id}


@dataclass(frozen=True)
class StoredChange:
    """A change no run made, kept beside the item as a diff from an archived baseline.

    Its digests stand in for what a Run Record states about a run's Workspace.
    """

    baseline_tree: str
    baseline_digest: str
    tree: str
    content_digest: str
    patch_digest: str
    python: str
    """The Python its tests run on, which a run's record would tell."""

    def to_document(self) -> dict:
        return {
            "baseline": {"tree": self.baseline_tree, "content_digest": self.baseline_digest},
            "change": {"tree": self.tree, "content_digest": self.content_digest},
            "patch_sha256": self.patch_digest,
            "python": self.python,
        }


Source = RunSource | StoredChange


def _source(value: object) -> Source:
    if not isinstance(value, dict) or "change" not in value:
        run = fields(value, "source", {"candidate_hash", "run_id"})
        return RunSource(
            matching(run["candidate_hash"], "source.candidate_hash", CANDIDATE_HASH),
            matching(run["run_id"], "source.run_id", RUN_ID),
        )
    stored = fields(value, "source", {"baseline", "change", "patch_sha256", "python"})
    trees = []
    for name in ("baseline", "change"):
        where = "source." + name
        tree = fields(stored[name], where, {"tree", "content_digest"})
        trees += [
            matching(tree["tree"], where + ".tree", OBJECT_ID),
            sha256(tree["content_digest"], where + ".content_digest"),
        ]
    return StoredChange(
        *trees,
        sha256(stored["patch_sha256"], "source.patch_sha256"),
        matching(stored["python"], "source.python", PYTHON_VERSION),
    )


@dataclass(frozen=True)
class ReviewItem:
    id: str
    role: str
    source: Source
    implementer_family: str | None
    """None when it is not known, which only a stored change may say."""
    omitted_paths: tuple[str, ...] = ()

    @property
    def scored(self) -> bool:
        return self.role == "scored"

    def to_document(self) -> dict:
        return {
            "format_version": FORMAT_VERSION,
            "id": self.id,
            "role": self.role,
            "source": self.source.to_document(),
            "implementer_family": self.implementer_family,
            "omitted_paths": list(self.omitted_paths),
        }


def item_from_document(document: dict) -> ReviewItem:
    item_id = matching(document["id"], "id", ITEM_ID)
    # The id keeps its letter when an item changes role, since records name the item by it.
    role = one_of(document["role"], "role", ROLES)
    source = _source(document["source"])
    stored = isinstance(source, StoredChange)
    # The Review Set is made of recorded runs, whose origin and grade can be traced.
    if stored and role == "scored":
        refuse("role", "must be practice for a stored change")
    family = document["implementer_family"]
    if family is not None or not stored:
        family = one_of(family, "implementer_family", FAMILIES)
    return ReviewItem(
        id=item_id,
        role=role,
        source=source,
        implementer_family=family,
        omitted_paths=tuple(
            sorted_unique(
                rows(document["omitted_paths"], "omitted_paths", relative_path), "omitted_paths"
            )
        ),
    )


def read_item(path: Path) -> ReviewItem:
    return item_from_document(
        read_document(path, {"id", "role", "source", "implementer_family", "omitted_paths"})
    )


def read_placed_item(path: Path, item_id: str) -> ReviewItem:
    """The Review Item *item_id*, refused when the file says it is another one."""
    item = read_item(path)
    if item.id != item_id:
        refuse("id", f"names {item.id} in the directory of {item_id}")
    return item


def write_item(path: Path, item: ReviewItem) -> None:
    document = item.to_document()
    item_from_document(document)
    write_document(path, document)


def _suite_test(value: object, where: str) -> dict:
    test = fields(value, where, {"test", "outcome"}, {"message"})
    text(test["test"], where + ".test", limit=1024)
    outcome = one_of(test["outcome"], where + ".outcome", OUTCOMES)
    if "message" in test:
        if outcome not in WITH_MESSAGE:
            refuse(where + ".message", "belongs to a failure only")
        text(test["message"], where + ".message", limit=MAX_MESSAGE)
    return dict(test)


def summarize_tests(tests: list[dict]) -> dict[str, int]:
    counts = Counter(test["outcome"] for test in tests)
    return {name: counts[outcome] for outcome, name in OUTCOMES.items()}


def _suite_run(value: object, where: str) -> dict:
    run = fields(value, where, {"summary", "tests"})
    tests = rows(run["tests"], where + ".tests", _suite_test, minimum=1)
    names = [test["test"] for test in tests]
    if len(set(names)) != len(names):
        refuse(where + ".tests", "names a test twice")
    summary = fields(run["summary"], where + ".summary", set(OUTCOMES.values()))
    for name, count in summary.items():
        integer(count, f"{where}.summary.{name}")
    if summary != summarize_tests(tests):
        refuse(where + ".summary", "does not match the tests")
    return {"summary": dict(summary), "tests": tests}


@dataclass(frozen=True)
class PytestResults:
    """A Review Item's whole pytest run before and after its change, shown to every reviewer."""

    grader_image_id: str
    before: dict
    after: dict

    def to_document(self) -> dict:
        return {
            "format_version": FORMAT_VERSION,
            "grader_image_id": self.grader_image_id,
            "before": self.before,
            "after": self.after,
        }


def pytest_results_from_document(document: dict) -> PytestResults:
    return PytestResults(
        grader_image_id=sha256(document["grader_image_id"], "grader_image_id"),
        before=_suite_run(document["before"], "before"),
        after=_suite_run(document["after"], "after"),
    )


def read_test_results(path: Path) -> PytestResults:
    return pytest_results_from_document(read_document(path, {"grader_image_id", "before", "after"}))


def write_test_results(path: Path, results: PytestResults) -> None:
    """Write the results once: every reviewer must see the same ones, so an existing file is
    a ``FileExistsError``."""
    document = results.to_document()
    pytest_results_from_document(document)
    write_new_document(path, document)
