"""Judge answers about one review, and which judges give them.

Only answers are kept. What they come to (found, missed, false and pending claims, the
judges' disagreements) is derived from them and the current Defect List, so a ruling needs
no new judging and a stored count can never contradict its answers.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .defects import ENTRY_ID
from .documents import (
    CANDIDATE_HASH,
    FORMAT_VERSION,
    RUN_ID,
    boolean,
    fields,
    integer,
    matching,
    one_of,
    read_document,
    refuse,
    rows,
    sha256,
    sorted_unique,
    text,
    write_document,
)
from .findings import MAX_FINDINGS
from .items import FAMILIES
from .layout import ITEM_ID

ROLES = ("first", "second", "decider")
QUESTIONS = ("defect", "finding")


def _finding_index(value: object, where: str) -> int:
    return integer(value, where, maximum=MAX_FINDINGS - 1)


def _entry_id(value: object, where: str) -> str:
    return matching(value, where, ENTRY_ID)


def validate_defect_value(value: object, where: str = "value") -> dict:
    """Whether the Findings report one defect, and which of them do."""
    answer = fields(value, where, {"reported", "findings"})
    named = rows(answer["findings"], where + ".findings", _finding_index)
    sorted_unique(named, where + ".findings")
    if boolean(answer["reported"], where + ".reported") != bool(named):
        refuse(where, "must name the findings exactly when the defect is reported")
    return answer


def _uncovered(value: object, where: str) -> dict:
    claim = fields(value, where, {"claim", "entry"})
    text(claim["claim"], where + ".claim")
    if claim["entry"] is not None:
        _entry_id(claim["entry"], where + ".entry")
    return claim


def validate_finding_value(value: object, where: str = "value") -> dict:
    """The entries one Finding reports, those of them whose root cause it names, and its claims
    that none covers."""
    answer = fields(value, where, {"entries", "causes", "uncovered"})
    for name in ("entries", "causes"):
        sorted_unique(rows(answer[name], f"{where}.{name}", _entry_id), f"{where}.{name}")
    if not set(answer["causes"]) <= set(answer["entries"]):
        refuse(where + ".causes", "must be among the entries the finding reports")
    rows(answer["uncovered"], where + ".uncovered", _uncovered)
    if not answer["entries"] and not answer["uncovered"]:
        refuse(where, "a finding that matches nothing makes a separate claim")
    return answer


def _answer(value: object, where: str) -> dict:
    answer = fields(
        value, where, {"question", "subject", "subject_digest", "judge", "list_version", "value"}
    )
    one_of(answer["judge"], where + ".judge", ROLES)
    sha256(answer["subject_digest"], where + ".subject_digest")
    sha256(answer["list_version"], where + ".list_version")
    if one_of(answer["question"], where + ".question", QUESTIONS) == "defect":
        _entry_id(answer["subject"], where + ".subject")
        validate_defect_value(answer["value"], where + ".value")
    else:
        _finding_index(answer["subject"], where + ".subject")
        validate_finding_value(answer["value"], where + ".value")
    return answer


def answer_key(answer: dict) -> tuple[str, str | int, str]:
    return answer["question"], answer["subject"], answer["judge"]


@dataclass(frozen=True)
class Judgments:
    run_id: str
    candidate_hash: str
    item: str
    findings_digest: str
    judging_version: str
    answers: list[dict]
    lists: dict[str, dict[str, str]]
    """For each Defect List version an answer was asked on, every entry then in it and the
    digest of how it read, which tells what the judge never saw."""

    def named_entries(self) -> set[str]:
        """Every Defect List entry the answers mention."""
        named = {a["subject"] for a in self.answers if a["question"] == "defect"}
        for answer in self.answers:
            if answer["question"] == "finding":
                named.update(answer["value"]["entries"])
                named.update(c["entry"] for c in answer["value"]["uncovered"] if c["entry"])
        return named

    def named_findings(self) -> set[int]:
        named = {a["subject"] for a in self.answers if a["question"] == "finding"}
        for answer in self.answers:
            if answer["question"] == "defect":
                named.update(answer["value"]["findings"])
        return named

    def to_document(self) -> dict:
        return {
            "format_version": FORMAT_VERSION,
            "run_id": self.run_id,
            "candidate_hash": self.candidate_hash,
            "item": self.item,
            "findings_digest": self.findings_digest,
            "judging_version": self.judging_version,
            "answers": self.answers,
            "lists": self.lists,
        }


def judgments_from_document(document: dict) -> Judgments:
    answers = rows(document["answers"], "answers", _answer)
    if len({answer_key(answer) for answer in answers}) != len(answers):
        refuse("answers", "a judge answers one question twice")
    lists = document["lists"]
    if not isinstance(lists, dict) or lists.keys() != {a["list_version"] for a in answers}:
        refuse("lists", "must hold exactly the list versions the answers were asked on")
    for version, entries in lists.items():
        if not isinstance(entries, dict):
            refuse(f"lists.{version}", "must be an object")
        for entry_id, value in entries.items():
            sha256(value, f"lists.{version}.{_entry_id(entry_id, 'lists')}")
    return Judgments(
        run_id=matching(document["run_id"], "run_id", RUN_ID),
        candidate_hash=matching(document["candidate_hash"], "candidate_hash", CANDIDATE_HASH),
        item=matching(document["item"], "item", ITEM_ID),
        findings_digest=sha256(document["findings_digest"], "findings_digest"),
        judging_version=sha256(document["judging_version"], "judging_version"),
        answers=answers,
        lists=lists,
    )


def read_judgments(path: Path) -> Judgments:
    return judgments_from_document(
        read_document(
            path,
            {
                "run_id",
                "candidate_hash",
                "item",
                "findings_digest",
                "judging_version",
                "answers",
                "lists",
            },
        )
    )


def misplaced(
    judged: Judgments, candidate_hash: str, run_id: str, item: str | None = None
) -> str | None:
    """How a judgments file is not about the review it is kept for; None when it is."""
    if (judged.candidate_hash, judged.run_id) != (candidate_hash, run_id):
        return "names another run than its location"
    if item is not None and judged.item != item:
        return f"judges {judged.item}, but the run reviewed {item}"
    return None


def read_review_judgments(path: Path, candidate_hash: str, run_id: str, item: str) -> Judgments:
    """The answers about one review, refused when the file is about another."""
    judged = read_judgments(path)
    problem = misplaced(judged, candidate_hash, run_id, item)
    if problem is not None:
        refuse("", problem)
    return judged


def write_judgments(path: Path, judgments: Judgments) -> None:
    """Write the answers in a fixed order, so judging again changes only what it answered."""
    document = judgments.to_document()
    judgments_from_document(document)
    order = sorted(
        judgments.answers,
        key=lambda a: (a["question"], str(a["subject"]).zfill(8), ROLES.index(a["judge"])),
    )
    write_document(path, {**document, "answers": order})


@dataclass(frozen=True)
class Judge:
    construct: str
    candidate_hash: str
    model: str
    family: str

    def to_dict(self) -> dict:
        return {
            "construct": self.construct,
            "candidate_hash": self.candidate_hash,
            "model": self.model,
            "family": self.family,
        }


@dataclass(frozen=True)
class Judges:
    """The two judges, and the stronger model that settles their differences."""

    first: Judge
    second: Judge
    decider: Judge

    def to_document(self) -> dict:
        judges = {role: getattr(self, role).to_dict() for role in ROLES}
        return {"format_version": FORMAT_VERSION, "judges": judges}


def _judge(value: object, where: str) -> Judge:
    judge = fields(value, where, {"construct", "candidate_hash", "model", "family"})
    return Judge(
        construct=text(judge["construct"], where + ".construct", limit=200),
        candidate_hash=matching(judge["candidate_hash"], where + ".candidate_hash", CANDIDATE_HASH),
        model=text(judge["model"], where + ".model", limit=200),
        family=one_of(judge["family"], where + ".family", FAMILIES),
    )


def judges_from_document(document: dict) -> Judges:
    rows_by_role = fields(document["judges"], "judges", ROLES)
    judges = Judges(**{role: _judge(rows_by_role[role], "judges." + role) for role in ROLES})
    # Agreement means something only between judges that do not share their blind spots.
    if judges.first.family == judges.second.family:
        refuse("judges", "first and second must be of different model families")
    if judges.first.candidate_hash == judges.second.candidate_hash:
        refuse("judges", "first and second must be different candidates")
    return judges


def read_judges(path: Path) -> Judges:
    return judges_from_document(read_document(path, {"judges"}))


def write_judges(path: Path, judges: Judges) -> None:
    document = judges.to_document()
    judges_from_document(document)
    write_document(path, document)
