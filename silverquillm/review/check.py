"""Check every code review file in a Results Repo, alone and against what it names.

The public repository's CI cannot see these files (ADR-027), so this is their only check.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TypeVar

from silverquillm.karn.definition import KarnError
from silverquillm.karn.records import KarnRunRecord, read_record
from silverquillm.karn.workspace_archive import archive_dir, baseline_path, read_metadata
from silverquillm.results_repo import RESULTS_DIRNAME, InvalidRunRecordError

from .defects import DefectList, read_defects
from .documents import CANDIDATE_HASH, ReviewFormatError
from .findings import validate_review_block
from .items import ReviewItem, read_item, read_test_results
from .judgments import Judgments, read_judges, read_judgments
from .layout import BENCHMARK_ID, DEFECTS, ITEM, ITEM_ID, TEST_RESULTS, Layout

Read = TypeVar("Read")


@dataclass(frozen=True)
class Problem:
    path: str
    message: str


@dataclass
class CheckReport:
    problems: list[Problem] = field(default_factory=list)
    incomplete: list[Problem] = field(default_factory=list)
    """Files a Review Item still lacks: expected while a benchmark is being prepared."""
    items: int = 0
    judgments: int = 0


class _Check:
    def __init__(self, results_repo: Path):
        self.repo = Path(results_repo)
        self.layout = Layout(self.repo)
        self.report = CheckReport()
        self.lists: dict[str, DefectList] = {}

    def problem(self, path: Path, message: str) -> None:
        self.report.problems.append(Problem(str(path.relative_to(self.repo)), message))

    def read(self, path: Path, reader: Callable[[Path], Read]) -> Read | None:
        try:
            return reader(path)
        except KarnError as error:
            self.problem(path, str(error))
            return None

    def run(self) -> CheckReport:
        known = {self.layout.items, self.layout.judgments, self.layout.judges}
        self.unexpected(self.layout.root, known)
        if self.layout.judges.exists():
            self.read(self.layout.judges, read_judges)
        self.check_items()
        self.check_judgments()
        return self.report

    def unexpected(self, directory: Path, known: set[Path]) -> None:
        for path in sorted(directory.iterdir()):
            if path not in known:
                self.problem(path, "unexpected file")

    def check_items(self) -> None:
        if not self.layout.items.is_dir():
            return
        sources: dict[tuple[str, str], str] = {}
        for directory in sorted(self.layout.items.iterdir()):
            if not directory.is_dir() or not ITEM_ID.fullmatch(directory.name):
                self.problem(directory, "not a Review Item directory")
                continue
            self.report.items += 1
            self.unexpected(directory, {directory / n for n in (ITEM, TEST_RESULTS, DEFECTS)})
            item = self.check_item(directory.name)
            if item is not None:
                source = item.candidate_hash, item.run_id
                if source in sources:
                    self.problem(directory / ITEM, f"reviews the same run as {sources[source]}")
                sources.setdefault(source, item.id)
            self.check_test_results(directory.name)
            self.check_defects(directory.name)

    def check_item(self, item_id: str) -> ReviewItem | None:
        path = self.layout.item(item_id)
        if not path.exists():
            self.problem(path, "missing")
            return None
        item = self.read(path, read_item)
        if item is None:
            return None
        if item.id != item_id:
            self.problem(path, f"names {item.id} in the directory of {item_id}")
        archive = archive_dir(self.repo, item.candidate_hash, item.run_id)
        try:
            metadata = read_metadata(archive)
            baseline = baseline_path(self.repo, metadata["baseline"]["tree"])
            if (
                metadata["run_id"] != item.run_id
                or metadata["candidate_hash"] != item.candidate_hash
            ):
                self.problem(path, "the source's Workspace Archive names another run")
            elif not baseline.is_file():
                self.problem(path, "the source's baseline is not in this repository")
        except KarnError:
            self.problem(path, "the source has no readable Workspace Archive")
        return item

    def check_test_results(self, item_id: str) -> None:
        path = self.layout.test_results(item_id)
        if path.exists():
            self.read(path, read_test_results)
        else:
            self.lacks(path)

    def lacks(self, path: Path) -> None:
        self.report.incomplete.append(Problem(str(path.relative_to(self.repo)), "not yet written"))

    def check_defects(self, item_id: str) -> None:
        path = self.layout.defects(item_id)
        if not path.exists():
            self.lacks(path)
            return
        defects = self.read(path, read_defects)
        if defects is None:
            return
        if defects.item != item_id:
            self.problem(path, f"names {defects.item} in the directory of {item_id}")
        self.lists[item_id] = defects
        for entry in defects.entries:
            if entry["origin"]["kind"] == "finding":
                self.check_origin(path, item_id, entry)

    def check_origin(self, path: Path, item_id: str, entry: dict) -> None:
        run_id, index = entry["origin"]["run_id"], entry["origin"]["finding"]
        found = sorted((self.repo / RESULTS_DIRNAME).glob(f"*/{run_id}"))
        block = self.review_of(found[0]) if found else None
        if block is None:
            self.problem(path, f"{entry['id']} comes from {run_id}, which is no recorded review")
        elif block["item"] != item_id or index >= len(block["findings"] or ()):
            self.problem(path, f"{entry['id']} comes from a finding {run_id} does not have")

    def review_of(self, record_dir: Path) -> dict | None:
        """The ``review`` block of a recorded review, or None for anything else."""
        try:
            record: KarnRunRecord = read_record(record_dir)
            if record.benchmark != BENCHMARK_ID:
                return None
            return validate_review_block(record.run_metadata.get("review"))
        except (InvalidRunRecordError, ReviewFormatError):
            return None

    def check_judgments(self) -> None:
        if not self.layout.judgments.is_dir():
            return
        for candidate in sorted(self.layout.judgments.iterdir()):
            if not candidate.is_dir() or not CANDIDATE_HASH.fullmatch(candidate.name):
                self.problem(candidate, "not a candidate's judgments")
                continue
            for path in sorted(candidate.iterdir()):
                self.report.judgments += 1
                judged = self.read(path, read_judgments)
                if judged is not None:
                    self.check_judged(path, judged)

    def check_judged(self, path: Path, judged: Judgments) -> None:
        if path != self.layout.judgment(judged.candidate_hash, judged.run_id):
            self.problem(path, "names another run than its location")
            return
        record_dir = self.repo / RESULTS_DIRNAME / judged.candidate_hash / judged.run_id
        block = self.review_of(record_dir)
        if block is None:
            self.problem(path, "judges a run that is no recorded review")
            return
        if block["item"] != judged.item:
            self.problem(path, f"judges {judged.item}, but the run reviewed {block['item']}")
        if block["findings_digest"] != judged.findings_digest:
            self.problem(path, "was made on other findings than the record holds")
        elif any(index >= len(block["findings"]) for index in judged.named_findings()):
            self.problem(path, "names a finding the review does not have")
        defects = self.lists.get(judged.item)
        if defects is None:
            self.problem(path, f"{judged.item} has no readable Defect List")
            return
        unknown = sorted(e for e in judged.named_entries() if defects.entry(e) is None)
        if unknown:
            self.problem(path, "names entries the Defect List lacks: " + ", ".join(unknown))


def check_reviews(results_repo: Path) -> CheckReport:
    """Every problem under ``reviews/fra-review/``; refused when the repository has none."""
    if not Layout(results_repo).root.is_dir():
        raise KarnError(f"no reviews/{BENCHMARK_ID} in {results_repo}")
    return _Check(results_repo).run()
