"""Review Items: which archived implementation each one is, and its frozen pytest results."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from pathlib import Path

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
from .layout import ITEM_ID, ROLES, item_role

FAMILIES = ("claude", "gpt")
#: Each outcome of a test and the summary count that totals it.
OUTCOMES = {"pass": "passed", "fail": "failed", "skip": "skipped", "error": "errors"}
WITH_MESSAGE = ("fail", "error")
MAX_MESSAGE = 4000


@dataclass(frozen=True)
class ReviewItem:
    id: str
    role: str
    candidate_hash: str
    run_id: str
    implementer_family: str
    omitted_paths: tuple[str, ...] = ()

    @property
    def scored(self) -> bool:
        return self.role == "scored"

    def to_document(self) -> dict:
        return {
            "format_version": FORMAT_VERSION,
            "id": self.id,
            "role": self.role,
            "source": {"candidate_hash": self.candidate_hash, "run_id": self.run_id},
            "implementer_family": self.implementer_family,
            "omitted_paths": list(self.omitted_paths),
        }


def item_from_document(document: dict) -> ReviewItem:
    item_id = matching(document["id"], "id", ITEM_ID)
    role = one_of(document["role"], "role", ROLES.values())
    if role != item_role(item_id):
        refuse("role", f"{item_id} must be {item_role(item_id)}")
    source = fields(document["source"], "source", {"candidate_hash", "run_id"})
    return ReviewItem(
        id=item_id,
        role=role,
        candidate_hash=matching(source["candidate_hash"], "source.candidate_hash", CANDIDATE_HASH),
        run_id=matching(source["run_id"], "source.run_id", RUN_ID),
        implementer_family=one_of(document["implementer_family"], "implementer_family", FAMILIES),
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
