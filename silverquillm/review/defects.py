"""Defect Lists: what is wrong with one Review Item, and what was wrongly claimed of it.

An entry that is merged or split stays as a tombstone naming what replaced it, so an id is
never reused and an older judge's answer can still be read. An entry's digest covers its
claim alone: a ruling changes what the entry is worth, never what a judge was asked. The
root cause a confirmed entry names is part of its ruling: no judge sees the id, so giving or
changing one asks nothing again, but like any ruling it makes another version of the list.
So does a merge's ``names_root_cause``, by which the operator says whether the merged claim
names the root cause of the entry it went into, and so do the ``affected_cards`` of a confirmed
entry. An entry is one root cause, and a listed defect for each card that cause affects; when
the change broke an engine behavior and no single card, its ``engine_regression`` says which
behavior, and it is one defect.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import date
from functools import cached_property
from pathlib import Path

from silverquillm.karn.definition import canonical, digest

from .cards import faces
from .documents import (
    CANDIDATE_HASH,
    FORMAT_VERSION,
    RUN_ID,
    boolean,
    fields,
    integer,
    matching,
    one_of,
    quoted,
    read_document,
    refuse,
    rows,
    sorted_unique,
    text,
    write_document,
)
from .layout import ITEM_ID

ENTRY_ID = re.compile(r"d[0-9]{2,4}")
#: Shared by the entries of several Review Items that have one root cause.
ROOT_CAUSE = re.compile(r"c[0-9]{2,3}")
ACTIVE = ("confirmed", "neutral", "false", "pending")
TOMBSTONES = ("merged", "split")
NEUTRAL_REASONS = ("inherited", "out_of_scope")
EVIDENCE_KINDS = ("audited_test", "reproduction", "rule", "source", "audit")
REFUTING_EVIDENCE = ("reproduction", "rule")
CLAIM_TEXTS = ("scenario", "expected", "actual", "cause")
#: The key each status adds to the ones every entry has; a confirmed one also has its
#: ``root_cause``, which :func:`_check_root_causes` checks over the whole list, and a merged
#: one its ``names_root_cause``. ``affected_cards`` may be missing until the cards are known, and
#: is empty only beside an ``engine_regression``.
STATUS_KEY = {
    "confirmed": "in_test_results",
    "neutral": "neutral_reason",
    "merged": "into",
    "split": "into",
}


def _location(value: object, where: str) -> dict:
    location = fields(value, where, {"path", "line"})
    text(location["path"], where + ".path")
    if location["line"] is not None:
        integer(location["line"], where + ".line", minimum=1)
    return location


def _claim(value: object, where: str) -> dict:
    claim = fields(value, where, {"cards", "locations", *CLAIM_TEXTS})
    rows(claim["cards"], where + ".cards", text, minimum=1)
    rows(claim["locations"], where + ".locations", _location)
    for name in CLAIM_TEXTS:
        text(claim[name], f"{where}.{name}")
    return claim


def _evidence(value: object, where: str) -> dict:
    evidence = fields(value, where, {"kind", "value"})
    one_of(evidence["kind"], where + ".kind", EVIDENCE_KINDS)
    text(evidence["value"], where + ".value")
    return evidence


def _origin(value: object, where: str) -> dict:
    origin = fields(value, where, {"kind"}, {"candidate_hash", "run_id", "finding"})
    if one_of(origin["kind"], where + ".kind", ("audited_tests", "finding")) == "finding":
        fields(origin, where, {"kind", "candidate_hash", "run_id", "finding"})
        matching(origin["candidate_hash"], where + ".candidate_hash", CANDIDATE_HASH)
        matching(origin["run_id"], where + ".run_id", RUN_ID)
        integer(origin["finding"], where + ".finding")
    else:
        fields(origin, where, {"kind"})
    return origin


def _ruling(value: object, where: str) -> dict:
    ruling = fields(value, where, {"by", "date", "note"})
    text(ruling["by"], where + ".by", limit=200)
    text(ruling["note"], where + ".note")
    try:
        if date.fromisoformat(ruling["date"]).isoformat() != ruling["date"]:
            raise ValueError
    except (TypeError, ValueError):
        refuse(where + ".date", "must be YYYY-MM-DD")
    return ruling


def _check_affected(entry: dict, where: str) -> None:
    if "affected_cards" in entry:
        cards = _affected_cards(entry["affected_cards"], where + ".affected_cards")
        if not cards and "engine_regression" not in entry:
            refuse(where + ".affected_cards", "needs a card, or an engine_regression beside it")
    if "engine_regression" in entry:
        text(entry["engine_regression"], where + ".engine_regression")
        if entry.get("affected_cards") != []:
            refuse(where + ".engine_regression", "needs an empty affected_cards beside it")


def _affected_cards(value: object, where: str) -> list[str]:
    cards = sorted_unique(rows(value, where, text), where)
    if sum(len(faces(card)) for card in cards) != len(frozenset().union(*map(faces, cards))):
        refuse(where, "names one card twice")
    return cards


def _check_evidence(status: str, reason: str | None, kinds: list[str], where: str) -> None:
    if status == "false" and not set(kinds) & set(REFUTING_EVIDENCE):
        refuse(where, "a false claim needs a reproduction or a rule")
    if (status == "confirmed" or reason == "inherited") and not kinds:
        refuse(where, "a confirmed defect needs evidence")


def _entry(value: object, where: str) -> dict:
    if not isinstance(value, dict):
        refuse(where, "must be an object")
    status = one_of(value.get("status"), where + ".status", (*ACTIVE, *TOMBSTONES))
    common = {"id", "status", "claim", "evidence", "origin", "ruling"}
    entry = fields(
        value,
        where,
        common
        | ({STATUS_KEY[status]} if status in STATUS_KEY else set())
        | ({"names_root_cause"} if status == "merged" else set()),
        {"root_cause"}
        | ({"affected_cards", "engine_regression"} if status == "confirmed" else set()),
    )
    matching(entry["id"], where + ".id", ENTRY_ID)
    _claim(entry["claim"], where + ".claim")
    evidence = rows(entry["evidence"], where + ".evidence", _evidence)
    _origin(entry["origin"], where + ".origin")
    if status == "confirmed":
        boolean(entry["in_test_results"], where + ".in_test_results")
        _check_affected(entry, where)
    elif status == "neutral":
        one_of(entry["neutral_reason"], where + ".neutral_reason", NEUTRAL_REASONS)
    elif status in TOMBSTONES:
        into = rows(
            entry["into"], where + ".into", lambda row, at: matching(row, at, ENTRY_ID), minimum=1
        )
        if len(set(into)) != len(into) or (len(into) == 1) != (status == "merged"):
            refuse(where + ".into", "a merge names one entry, a split two or more different ones")
        if status == "merged":
            boolean(entry["names_root_cause"], where + ".names_root_cause")
    _check_evidence(
        status, entry.get("neutral_reason"), [row["kind"] for row in evidence], where + ".evidence"
    )
    if status == "pending":
        if entry["ruling"] is not None:
            refuse(where + ".ruling", "must be null while the claim is pending")
    else:
        _ruling(entry["ruling"], where + ".ruling")
    return entry


def defects_of(entry: dict) -> int | None:
    """How many listed defects a confirmed entry is; None while it does not say."""
    if "affected_cards" not in entry:
        return None
    return len(entry["affected_cards"]) or 1


def entry_digest(entry: dict) -> str:
    """What a judge's answer about the entry was made on: its id and claim, never its ruling."""
    return digest(canonical({"id": entry["id"], "claim": entry["claim"]}))


@dataclass(frozen=True)
class Listed:
    """An active entry as a judge sees it: its claim, and those of the entries merged into it."""

    entries: list[dict]
    """The entry itself, then those merged into it."""

    @property
    def claims(self) -> list[dict]:
        return [entry["claim"] for entry in self.entries]

    @cached_property
    def digest(self) -> str:
        return self.digest_without(())

    def digest_without(self, merged: Collection[str]) -> str:
        """How it would read had the entries *merged* never been merged into it."""
        own, *others = self.entries
        digests = [entry_digest(e) for e in (own, *(o for o in others if o["id"] not in merged))]
        return digest(canonical(digests)) if len(digests) > 1 else digests[0]


@dataclass(frozen=True)
class DefectList:
    item: str
    entries: list[dict]
    _by_id: dict[str, dict] = field(init=False, repr=False, compare=False)

    def __post_init__(self):
        object.__setattr__(self, "_by_id", {entry["id"]: entry for entry in self.entries})

    @cached_property
    def version(self) -> str:
        """The digest scores and judge answers name the list by."""
        return digest(canonical(self.to_document()))

    def entry(self, entry_id: str) -> dict | None:
        return self._by_id.get(entry_id)

    def active(self, status: str | None = None) -> list[dict]:
        """The entries judges are asked about, or those of one status."""
        wanted = ACTIVE if status is None else (status,)
        return [entry for entry in self.entries if entry["status"] in wanted]

    def without_affected_cards(self) -> list[str]:
        """The confirmed entries that do not say yet how many defects they are."""
        return [e["id"] for e in self.active("confirmed") if "affected_cards" not in e]

    @cached_property
    def listed(self) -> dict[str, Listed]:
        """The active entries by id, as a judge sees them. One that others were merged into
        reads differently from before, so it is asked about again."""
        merged: dict[str, list[dict]] = defaultdict(list)
        for entry in self.entries:
            target = self.standing(entry["id"])
            if target is not entry and target["status"] not in TOMBSTONES:
                merged[target["id"]].append(entry)
        return {e["id"]: Listed([e, *merged[e["id"]]]) for e in self.active()}

    def standing(self, entry_id: str) -> dict:
        """The entry *entry_id* was merged into, or itself; it may have been split since."""
        entry = self._by_id[entry_id]
        while entry["status"] == "merged":
            entry = self._by_id[entry["into"][0]]
        return entry

    def names_root_cause(self, entry_id: str) -> bool:
        """Whether the claim of *entry_id* names the root cause of the entry it stands for now:
        always its own, and another's only when every merge on the way there says so."""
        entry = self._by_id[entry_id]
        while entry["status"] == "merged":
            if not entry["names_root_cause"]:
                return False
            entry = self._by_id[entry["into"][0]]
        return True

    def replacements(self, entry_id: str) -> list[str]:
        """The active entries *entry_id* now stands for: itself, or what replaced it."""
        entry = self._by_id[entry_id]
        if entry["status"] not in TOMBSTONES:
            return [entry_id]
        found = (active for target in entry["into"] for active in self.replacements(target))
        return list(dict.fromkeys(found))

    def next_id(self) -> str:
        """An id no entry has had."""
        return f"d{max((int(entry['id'][1:]) for entry in self.entries), default=0) + 1:02d}"

    def to_document(self) -> dict:
        return {"format_version": FORMAT_VERSION, "item": self.item, "entries": self.entries}


def _check_references(defects: DefectList) -> None:
    """Every tombstone names present entries, and following them ends at active ones."""
    settled: set[str] = set()

    def follow(entry_id: str, trail: tuple[str, ...]) -> None:
        if entry_id in trail:
            refuse("entries", f"{entry_id} is replaced by itself")
        entry = defects.entry(entry_id)
        if entry is None:
            refuse("entries", f"{trail[-1]} names {entry_id}, which is not in the list")
        if entry_id not in settled and entry["status"] in TOMBSTONES:
            for target in entry["into"]:
                follow(target, (*trail, entry_id))
        settled.add(entry_id)

    for entry in defects.entries:
        follow(entry["id"], ())


def _check_root_causes(entries: list[dict]) -> None:
    """Every confirmed entry, and no other, names a root cause, one of its own: one root cause
    is one defect here.

    All entries at fault are named at once, so a list is repaired in one pass.
    """
    problems = []
    named: dict[str, list[str]] = defaultdict(list)
    for entry in entries:
        if entry["status"] != "confirmed":
            if "root_cause" in entry:
                problems.append(f"{entry['id']} is {entry['status']} and must have no root_cause")
            continue
        cause = entry.get("root_cause")
        if "root_cause" not in entry:
            problems.append(f"{entry['id']} is missing root_cause")
        elif not isinstance(cause, str) or ROOT_CAUSE.fullmatch(cause) is None:
            problems.append(f"{entry['id']} has the invalid root_cause {quoted(cause)}")
        else:
            named[cause].append(entry["id"])
    problems += [
        f"{', '.join(ids)} share root_cause {cause}" for cause, ids in named.items() if len(ids) > 1
    ]
    if problems:
        refuse("entries", "; ".join(problems))


def defects_from_document(document: dict) -> DefectList:
    item = matching(document["item"], "item", ITEM_ID)
    entries = rows(document["entries"], "entries", _entry, maximum=900)
    ids = [entry["id"] for entry in entries]
    if len({int(entry_id[1:]) for entry_id in ids}) != len(ids):
        refuse("entries", "an id is used twice")
    _check_root_causes(entries)
    defects = DefectList(item, entries)
    _check_references(defects)
    return defects


def read_defects(path: Path) -> DefectList:
    return defects_from_document(read_document(path, {"item", "entries"}))


def read_item_defects(path: Path, item: str) -> DefectList:
    """*item*'s Defect List, refused when the file says it is another item's."""
    defects = read_defects(path)
    if defects.item != item:
        refuse("item", f"names {defects.item} in the directory of {item}")
    return defects


def write_defects(path: Path, defects: DefectList) -> None:
    document = defects.to_document()
    defects_from_document(document)
    write_document(path, document)
