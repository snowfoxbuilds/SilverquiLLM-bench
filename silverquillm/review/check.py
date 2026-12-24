"""Check every code review file in a Results Repo, alone and against what it names.

The public repository's CI cannot see these files (ADR-027), so this is their only check.
"""

from __future__ import annotations

import tempfile
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from typing import TypeVar

from silverquillm.karn.baseline import stage_baseline
from silverquillm.karn.benchmark import load_benchmark
from silverquillm.karn.definition import KarnError
from silverquillm.karn.records import KarnRunRecord, read_record
from silverquillm.karn.workspace_archive import archive_dir, materialize, read_metadata
from silverquillm.results_repo import RESULTS_DIRNAME, InvalidRunRecordError

from .accuracy import read_labels
from .cards import workspace_card_names
from .defects import DefectList, read_item_defects
from .documents import CANDIDATE_HASH, ReviewFormatError
from .findings import validate_review_block
from .items import ReviewItem, read_item, read_test_results
from .judgments import Judgments, misplaced, read_judges, read_judgments
from .layout import (
    BENCHMARK_ID,
    DEFECTS,
    ITEM,
    ITEM_ID,
    REVIEWED_BENCHMARK,
    TEST_RESULTS,
    Layout,
)

Read = TypeVar("Read")
REBUILDS_AT_ONCE = 4


@dataclass(frozen=True)
class Problem:
    path: str
    message: str


@dataclass
class CheckReport:
    problems: list[Problem] = field(default_factory=list)
    incomplete: list[Problem] = field(default_factory=list)
    """What a Review Item still lacks: expected while a benchmark is being prepared."""
    items: int = 0
    judgments: int = 0


def locked_workspace_digest(bench_root: Path) -> str:
    """The digest of the Workspace every reviewed run must have started from."""
    try:
        with tempfile.TemporaryDirectory(prefix="sq-review-locked-") as scratch:
            benchmark = load_benchmark(bench_root, REVIEWED_BENCHMARK)
            return stage_baseline(benchmark, Path(scratch)).digest
    except (KarnError, OSError) as error:
        raise KarnError(
            f"no usable {REVIEWED_BENCHMARK} Workspace in the bench checkout {bench_root}: {error}"
        ) from None


class _Check:
    def __init__(self, results_repo: Path, bench_root: Path):
        self.repo, self.bench_root = Path(results_repo), Path(bench_root)
        self.layout = Layout(self.repo)
        self.report = CheckReport()
        self.lists: dict[str, DefectList] = {}
        self.sources: dict[Path, KarnRunRecord] = {}
        self.locked: str | None = None

    def problem(self, path: Path, message: str) -> None:
        self.report.problems.append(Problem(str(path.relative_to(self.repo)), message))

    def read(self, path: Path, reader: Callable[[Path], Read]) -> Read | None:
        try:
            return reader(path)
        except KarnError as error:
            self.problem(path, str(error))
            return None

    def run(self) -> CheckReport:
        known = {
            self.layout.items,
            self.layout.judgments,
            self.layout.judges,
            self.layout.labels,
        }
        self.unexpected(self.layout.root, known)
        if self.layout.judges.exists():
            self.read(self.layout.judges, read_judges)
        if self.layout.labels.exists():
            self.read(self.layout.labels, read_labels)
        self.check_items()
        self.check_rebuilds()
        self.check_judgments()
        return self.report

    def unexpected(self, directory: Path, known: set[Path]) -> None:
        for path in sorted(directory.iterdir()):
            if path not in known:
                self.problem(path, "unexpected file")

    def has_directory(self, path: Path) -> bool:
        if path.is_dir():
            return True
        if path.exists() or path.is_symlink():
            self.problem(path, "must be a directory")
        return False

    def check_items(self) -> None:
        if not self.has_directory(self.layout.items):
            return
        if self.layout.item_ids():
            self.locked = locked_workspace_digest(self.bench_root)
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
        self.check_source(path, item)
        return item

    def check_source(self, path: Path, item: ReviewItem) -> None:
        """The source must be a completed run of the reviewed benchmark on its locked Workspace."""
        try:
            record = read_record(self.repo / RESULTS_DIRNAME / item.candidate_hash / item.run_id)
        except InvalidRunRecordError:
            self.problem(path, "the source has no readable Run Record")
            return
        if record.benchmark != REVIEWED_BENCHMARK:
            self.problem(path, f"the source is not a {REVIEWED_BENCHMARK} run")
        if record.run_metadata["execution"]["status"] != "completed":
            self.problem(path, "the source did not complete")
        staged = record.run_metadata["benchmark_input"]
        if not isinstance(staged, dict):
            self.problem(path, "the source's Run Record has no readable benchmark_input")
        elif staged.get("workspace_digest") != self.locked:
            self.problem(path, "the source did not start from the locked Workspace")
        try:
            archive = archive_dir(self.repo, item.candidate_hash, item.run_id)
            baseline = read_metadata(archive)["baseline"]
        except KarnError:
            self.problem(path, "the source has no readable Workspace Archive")
            return
        if baseline.get("content_digest") != self.locked:
            self.problem(
                path, "the source's archive has a baseline other than the locked Workspace"
            )
        self.sources[path] = record

    def check_rebuilds(self) -> None:
        """Rebuild each source, which verifies its patch, baseline and graded content."""

        def refusal(record: KarnRunRecord) -> str | None:
            with tempfile.TemporaryDirectory(prefix="sq-review-check-") as scratch:
                try:
                    materialize(self.repo, record, Path(scratch) / "workspace")
                except (KarnError, OSError) as error:
                    return str(error) if isinstance(error, KarnError) else type(error).__name__
            return None

        with ThreadPoolExecutor(REBUILDS_AT_ONCE) as pool:
            refusals = pool.map(refusal, self.sources.values())
            for path, reason in zip(self.sources, refusals, strict=True):
                if reason is not None:
                    self.problem(path, "the source cannot be rebuilt: " + reason)

    def check_test_results(self, item_id: str) -> None:
        path = self.layout.test_results(item_id)
        if path.exists():
            self.read(path, read_test_results)
        else:
            self.lacks(path)

    def lacks(self, path: Path, what: str = "not yet written") -> None:
        self.report.incomplete.append(Problem(str(path.relative_to(self.repo)), what))

    def check_defects(self, item_id: str) -> None:
        path = self.layout.defects(item_id)
        if not path.exists():
            self.lacks(path)
            return
        defects = self.read(path, lambda path: read_item_defects(path, item_id))
        if defects is None:
            return
        self.lists[item_id] = defects
        for entry in defects.entries:
            if entry["origin"]["kind"] == "finding":
                self.check_origin(path, item_id, entry)
        self.check_affected_cards(path, defects)

    def check_affected_cards(self, path: Path, defects: DefectList) -> None:
        for entry in defects.active("confirmed"):
            unknown = sorted(set(entry.get("affected_cards", ())) - self.card_names)
            if unknown:
                self.problem(
                    path, f"{entry['id']} affects no card of the Workspace: {'; '.join(unknown)}"
                )
        lacking = defects.without_affected_cards()
        if lacking:
            self.lacks(path, "confirmed entries without affected_cards: " + ", ".join(lacking))

    @cached_property
    def card_names(self) -> frozenset[str]:
        return workspace_card_names(self.bench_root, REVIEWED_BENCHMARK)

    def check_origin(self, path: Path, item_id: str, entry: dict) -> None:
        origin = entry["origin"]
        run_id, index = origin["run_id"], origin["finding"]
        block = self.review_of(self.repo / RESULTS_DIRNAME / origin["candidate_hash"] / run_id)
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
        if not self.has_directory(self.layout.judgments):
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
        kept_for = path.parent.name, path.name.removesuffix(".json")
        problem = misplaced(judged, *kept_for)
        if problem is not None:
            self.problem(path, problem)
            return
        block = self.review_of(self.repo / RESULTS_DIRNAME / judged.candidate_hash / judged.run_id)
        if block is None:
            self.problem(path, "judges a run that is no recorded review")
            return
        problem = misplaced(judged, *kept_for, block["item"])
        if problem is not None:
            self.problem(path, problem)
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


def check_reviews(results_repo: Path, bench_root: Path) -> CheckReport:
    """Every problem under ``reviews/fra-review/``; refused when the repository has none, or
    when *bench_root* cannot tell which Workspace its Review Items must have started from."""
    if not Layout(results_repo).root.is_dir():
        raise KarnError(f"no reviews/{BENCHMARK_ID} in {results_repo}")
    return _Check(results_repo, bench_root).run()
