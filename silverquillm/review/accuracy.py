"""How often the judges are right where they agree, against Findings labelled by hand.

``labels.json`` names, for each labelled Finding, every Defect List entry it reports, those
its own claims became included. A label may name an entry since merged or split; it then
stands for what replaced it.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from silverquillm.karn.definition import KarnError

from .defects import read_defects
from .documents import RUN_ID, fields, integer, matching, read_document, refuse, rows, sorted_unique
from .judging import select_reviews
from .judgments import ENTRY_ID, read_judges
from .layout import Layout
from .prompts import judging_version
from .resolution import BOTH, Incomplete, Question, current_answers, resolve

THRESHOLD = 0.95


def _label(value: object, where: str) -> dict:
    label = fields(value, where, {"run_id", "finding", "entries"})
    matching(label["run_id"], where + ".run_id", RUN_ID)
    integer(label["finding"], where + ".finding")
    named = rows(label["entries"], where + ".entries", lambda v, at: matching(v, at, ENTRY_ID))
    sorted_unique(named, where + ".entries")
    return label


def read_labels(path: Path) -> list[dict]:
    labels = rows(read_document(path, {"labels"})["labels"], "labels", _label, minimum=1)
    if len({(label["run_id"], label["finding"]) for label in labels}) != len(labels):
        refuse("labels", "a finding is labelled twice")
    return labels


@dataclass
class Direction:
    asked: int = 0
    agreed: int = 0
    accurate: int = 0
    wrong: list[str] = field(default_factory=list)

    def count(self, agreed: bool, right: bool, about: str) -> None:
        self.asked += 1
        self.agreed += agreed
        self.accurate += agreed and right
        if agreed and not right:
            self.wrong.append(about)

    def to_dict(self) -> dict:
        accuracy = self.accurate / self.agreed if self.agreed else None
        return {
            "asked": self.asked,
            "agreed": self.agreed,
            "accurate": self.accurate,
            "accuracy": accuracy,
            "meets_threshold": None if accuracy is None else accuracy >= THRESHOLD,
            "wrong": self.wrong,
        }


def measure_accuracy(results_repo: Path, labels: list[dict], tier: str) -> dict:
    """Both directions' accuracy where the first two judges agree, and how often the directions
    contradict each other. A defect's answer is checked only in a review labelled whole, since
    only then is it known which defects no Finding reports."""
    layout = Layout(results_repo)
    version = judging_version(read_judges(layout.judges))
    by_run: dict[str, dict[int, list[str]]] = defaultdict(dict)
    for label in labels:
        by_run[label["run_id"]][label["finding"]] = label["entries"]
    findings, defects_asked = Direction(), Direction()
    conflicts = compared = 0
    reviews = defaultdict(list)
    for review in select_reviews(results_repo):
        reviews[review.run_id].append(review)
    for run_id, labelled in by_run.items():
        if len(reviews[run_id]) > 1:
            raise KarnError("label_names_two_reviews:" + run_id)
        review = next(iter(reviews[run_id]), None)
        if review is None or max(labelled) >= len(review.findings):
            raise KarnError("label_names_no_judged_finding:" + run_id)
        defects = read_defects(layout.defects(review.item))
        outcome = resolve(review.findings, defects, review.judgments, version, tier)
        if isinstance(outcome, Incomplete):
            raise KarnError("labelled_review_not_fully_judged:" + run_id)
        conflicts, compared = conflicts + len(outcome.conflicts), compared + outcome.compared
        current = current_answers(review.findings, defects, review.judgments, version)
        truth = {}
        for index, entries in labelled.items():
            if any(defects.entry(entry_id) is None for entry_id in entries):
                raise KarnError(f"label_names_no_entry:{run_id}:{index}")
            truth[index] = {active for e in entries for active in defects.replacements(e)}
            first, second = (current[Question("finding", index, judge)]["value"] for judge in BOTH)
            findings.count(
                first["entries"] == second["entries"]
                and len(first["uncovered"]) == len(second["uncovered"]),
                {*first["entries"], *outcome.opened.get(index, ())} == truth[index],
                f"{run_id} finding {index}",
            )
        if len(labelled) == len(review.findings):
            present = set().union(*truth.values())
            for entry in defects.active():
                first, second = (
                    current[Question("defect", entry["id"], judge)]["value"]["reported"]
                    for judge in BOTH
                )
                defects_asked.count(
                    first == second, first == (entry["id"] in present), f"{run_id} {entry['id']}"
                )
    return {
        "threshold": THRESHOLD,
        "finding_to_list": findings.to_dict(),
        "defect_to_findings": defects_asked.to_dict(),
        "direction_conflicts": {
            "conflicts": conflicts,
            "compared": compared,
            "rate": conflicts / compared if compared else None,
        },
    }
