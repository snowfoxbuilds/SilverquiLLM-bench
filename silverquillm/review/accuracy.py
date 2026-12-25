"""How often the judges are right where they agree, against labelled Findings.

``labels.json`` names, for each labelled Finding, every Defect List entry it reports, those
its own claims became included, those of them whose root cause it names, and whether it also
claims something no entry covers. A label that names an entry since merged stands for the one
it was merged into, and for that one's root cause only when the merge says that they are the
same. After a split no code can say which part the Finding reports, so the label is refused.

The two judges are measured by what they answered themselves, each on the list it was shown,
never by what the decider made of it.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from silverquillm.karn.definition import KarnError

from .defects import DefectList, read_item_defects
from .documents import (
    RUN_ID,
    boolean,
    fields,
    integer,
    matching,
    read_document,
    refuse,
    rows,
    sorted_unique,
    text,
)
from .judging import select_reviews
from .judgments import ENTRY_ID, read_judges
from .layout import Layout
from .prompts import judging_version
from .resolution import BOTH, Incomplete, Question, both_claim_apart, current_answers, resolve

THRESHOLD = 0.95


def _label(value: object, where: str) -> dict:
    label = fields(value, where, {"run_id", "finding", "entries", "causes", "unlisted"})
    matching(label["run_id"], where + ".run_id", RUN_ID)
    integer(label["finding"], where + ".finding")
    for name in ("entries", "causes"):
        named = rows(label[name], f"{where}.{name}", lambda v, at: matching(v, at, ENTRY_ID))
        sorted_unique(named, f"{where}.{name}")
    if not set(label["causes"]) <= set(label["entries"]):
        refuse(where + ".causes", "must be among the entries the finding reports")
    boolean(label["unlisted"], where + ".unlisted")
    return label


@dataclass(frozen=True)
class Labels:
    rows: list[dict]
    labelled_by: str | None = None
    """Who made them, in the file's own words; None for a file that does not say."""


def read_labels(path: Path) -> Labels:
    document = read_document(path, {"labels"}, {"labelled_by"})
    if "labelled_by" in document:
        text(document["labelled_by"], "labelled_by")
    labels = rows(document["labels"], "labels", _label, minimum=1)
    if len({(label["run_id"], label["finding"]) for label in labels}) != len(labels):
        refuse("labels", "a finding is labelled twice")
    return Labels(labels, document.get("labelled_by"))


@dataclass
class Direction:
    asked: int = 0
    uncompared: int = 0
    """Agreements that rest on separate claims, which nothing can show to mean the same."""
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
            "uncompared": self.uncompared,
            "agreed": self.agreed,
            "accurate": self.accurate,
            "accuracy": accuracy,
            "meets_threshold": None if accuracy is None else accuracy >= THRESHOLD,
            "wrong": self.wrong,
        }


def _labelled_entries(label: dict, defects: DefectList) -> set[str]:
    """The active entries a label stands for."""
    found = set()
    for entry_id in label["entries"]:
        about = f"{label['run_id']}:{label['finding']}:{entry_id}"
        entry = defects.entry(entry_id)
        if entry is None:
            raise KarnError("label_names_no_entry:" + about)
        entry = defects.standing(entry_id)
        if entry["status"] == "split":
            raise KarnError("label_names_split_entry:" + about)
        found.add(entry["id"])
    return found


def measure_accuracy(results_repo: Path, labels: Labels, tier: str) -> dict:
    """Both directions' accuracy where the first two judges agree, and how often the directions
    contradict each other. A defect's answer is checked only in a review labelled whole, since
    only then is it known which defects no Finding reports."""
    layout = Layout(results_repo)
    version = judging_version(read_judges(layout.judges))
    by_run: dict[str, dict[int, dict]] = defaultdict(dict)
    for label in labels.rows:
        by_run[label["run_id"]][label["finding"]] = label
    findings, defects_asked, causes = Direction(), Direction(), Direction()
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
        if review.problem is not None:
            raise KarnError(f"labelled_review_unusable:{run_id}: {review.problem}")
        defects = read_item_defects(layout.defects(review.item), review.item)
        outcome = resolve(review.findings, defects, review.judgments, version, tier)
        if isinstance(outcome, Incomplete):
            raise KarnError("labelled_review_not_fully_judged:" + run_id)
        conflicts, compared = conflicts + len(outcome.conflicts), compared + outcome.compared
        current = current_answers(review.findings, defects, review.judgments, version)
        truth = {}
        for index, label in labelled.items():
            truth[index] = _labelled_entries(label, defects)
            first, second = (current[Question("finding", index, judge)]["value"] for judge in BOTH)
            if both_claim_apart(first, second):
                findings.asked += 1
                findings.uncompared += 1
                continue
            # Only the naming is measured here, so where the entries themselves are in doubt
            # there is nothing to compare.
            named = {
                defects.standing(entry_id)["id"]
                for entry_id in label["causes"]
                if defects.names_root_cause(entry_id)
            }
            for entry_id in sorted({*first["entries"]} & {*second["entries"]} & truth[index]):
                says = entry_id in first["causes"]
                causes.count(
                    says == (entry_id in second["causes"]),
                    says == (entry_id in named),
                    f"{run_id} finding {index} {entry_id}",
                )
            # Where they agree now, neither judge stated a separate claim: an entry that came
            # later, or a claim no entry covers, is one they missed.
            findings.count(
                index not in outcome.disputed_findings,
                set(first["entries"]) == truth[index] and not label["unlisted"],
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
        "labelled_by": labels.labelled_by,
        "threshold": THRESHOLD,
        "finding_to_list": findings.to_dict(),
        "root_causes_named": causes.to_dict(),
        "defect_to_findings": defects_asked.to_dict(),
        "direction_conflicts": {
            "conflicts": conflicts,
            "compared": compared,
            "rate": conflicts / compared if compared else None,
        },
    }
