"""Where the code review benchmark's private files live in the Results Repo (ADR-027)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from silverquillm.karn.definition import KarnError

from .documents import CANDIDATE_HASH, RUN_ID, matching

BENCHMARK_ID = "fra-review"
#: The benchmark whose finished runs are the Review Items.
REVIEWED_BENCHMARK = "fra-hard-v2"
# Opaque, so an id seen in a queue or a record tells nothing about the implementation.
ITEM_ID = re.compile(r"[rp][0-9]{2}")
ROLES = ("scored", "practice")

ITEM = "item.json"
CHANGE = "change.patch"
TEST_RESULTS = "test-results.json"
DEFECTS = "defects.json"
JUDGES = "judges.json"
LABELS = "labels.json"


def check_review_item(benchmark_id: object, item: object) -> None:
    """Refuse a run that names a Review Item exactly when it should not: the code review
    benchmark needs one, and no other benchmark has any."""
    if benchmark_id != BENCHMARK_ID:
        if item is not None:
            raise KarnError("review_item_not_applicable")
    elif item is None:
        raise KarnError("review_item_required")
    elif not isinstance(item, str) or not ITEM_ID.fullmatch(item):
        raise KarnError("invalid_review_item")


@dataclass(frozen=True)
class Layout:
    results_repo: Path

    @property
    def root(self) -> Path:
        return Path(self.results_repo) / "reviews" / BENCHMARK_ID

    @property
    def items(self) -> Path:
        return self.root / "items"

    @property
    def building(self) -> Path:
        """Where an item is put together before it moves among the others: on their filesystem,
        but outside what is read or checked, so an unfinished one is never taken for an item."""
        return self.root.parent

    @property
    def judgments(self) -> Path:
        return self.root / "judgments"

    @property
    def judges(self) -> Path:
        return self.root / JUDGES

    @property
    def labels(self) -> Path:
        """Findings matched by hand, which the judges are measured against."""
        return self.root / LABELS

    def item_dir(self, item_id: str) -> Path:
        return self.items / matching(item_id, "review item", ITEM_ID)

    def item(self, item_id: str) -> Path:
        return self.item_dir(item_id) / ITEM

    def change(self, item_id: str) -> Path:
        """The diff of an item whose source is a stored change."""
        return self.item_dir(item_id) / CHANGE

    def test_results(self, item_id: str) -> Path:
        return self.item_dir(item_id) / TEST_RESULTS

    def defects(self, item_id: str) -> Path:
        return self.item_dir(item_id) / DEFECTS

    def judgment(self, candidate_hash: str, run_id: str) -> Path:
        matching(candidate_hash, "candidate hash", CANDIDATE_HASH)
        return self.judgments / candidate_hash / (matching(run_id, "run id", RUN_ID) + ".json")

    def item_ids(self) -> list[str]:
        """Every Review Item present: the ``r`` ids first, then the ``p`` ids, whatever their role."""
        if not self.items.is_dir():
            return []
        found = [path.name for path in self.items.iterdir() if ITEM_ID.fullmatch(path.name)]
        return sorted(found, key=lambda item: (item[0] != "r", item))
