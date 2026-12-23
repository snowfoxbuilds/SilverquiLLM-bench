"""From stored judge answers to what one review reported.

Everything here is pure: the same Findings, Defect List, answers and Benchmark Tier always
give the same result, so counts and scores are derived when wanted and never stored.

An answer counts only while it is current. A defect's answer is current while the entry
still reads as it did when the judge saw it; a ruling changes nothing a judge saw. A
Finding's answers are dropped together, and asked again, when an entry they name was
merged away, split or reworded, when an entry one of its claims became no longer describes
that claim, or, while none of its claims has an entry, when an entry they were not shown as
it reads now turns out to be reported by that Finding.

Asking again must end, also with judges who keep calling a listed claim a separate one: each
time they would open another duplicate. So once a Finding's claims have entries, no new or
widened entry has it asked again, and merging one of its entries into another settles the
claim: the merge is followed.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field

from silverquillm.karn.definition import KarnError, canonical, digest

from .defects import DefectList, entry_digest
from .findings import finding_digest, findings_digest
from .judgments import Judgments
from .prompts import defect_prompt, finding_prompt, parse_defect_answer, parse_finding_answer

BOTH = ("first", "second")
DECIDER = "decider"
UNSTATED = "Not stated apart from the rest of the finding."
#: Each Benchmark Tier, and whether it locks the Defect Lists.
TIERS = {"Beta": False, "Benchmarking": False, "Released": True}


def lists_locked(tier: object) -> bool:
    """Whether *tier* locks the Defect Lists; an unknown tier is refused, never unlocked."""
    if not isinstance(tier, str) or tier not in TIERS:
        raise KarnError("review_tier_unknown")
    return TIERS[tier]


@dataclass(frozen=True)
class Question:
    kind: str
    """``defect``: is this entry reported? ``finding``: which entries does it report?"""
    subject: str | int
    judge: str


@dataclass(frozen=True)
class Incomplete:
    """A review that has no counts yet."""

    missing: tuple[Question, ...]
    """The questions that can be asked now; answering them may raise others."""
    unopened: tuple[int, ...] = ()
    """Findings with a claim that must still become a pending entry; none once lists are locked."""


@dataclass(frozen=True)
class Resolution:
    """What one fully judged review reported, whatever each entry's status is."""

    reported: dict[str, tuple[int, ...]]
    """Each active entry the review reports, once, with the Findings that report it."""
    unlisted: tuple[tuple[int, str], ...] = ()
    """Claims that match nothing on a locked list, as (Finding, claim). They are pending for
    good: no entry can be opened for them. Two Findings may state the same one."""
    opened: dict[int, tuple[str, ...]] = field(default_factory=dict)
    """The entries that stand for Findings' uncovered claims, by Finding."""
    disputed_defects: tuple[str, ...] = ()
    """Entries on which the two judges differed, settled by the decider."""
    disputed_findings: tuple[int, ...] = ()
    """Findings the two judges matched to different entries, or found a different number of
    separate claims in, settled by the decider."""
    uncompared_findings: tuple[int, ...] = ()
    """Findings on which they showed no difference but each stated separate claims in its own
    words, which the decider then stated. No sign of a disagreement."""
    conflicts: tuple[str, ...] = ()
    """Entries on which the two judges agreed, against the standing answers about the Findings."""
    compared: int = 0
    """Entries on which they agreed, so that a conflict was possible."""


def shown(defects: DefectList) -> dict[str, str]:
    """How each entry of the list reads to a judge asked now. Kept with the answer, it tells
    later what changed and what was not there yet, so a replaced entry is in it too."""
    return {
        entry["id"]: defects.listed[entry["id"]].digest
        if entry["id"] in defects.listed
        else _replaced(entry)
        for entry in defects.entries
    }


def _replaced(entry: dict) -> str:
    return digest(canonical(["replaced", entry_digest(entry)]))


def claim_of(findings: list[dict], index: int, value: dict, position: int) -> dict:
    """The Defect List claim for one uncovered claim of a Finding.

    A Finding that claims nothing else speaks for itself. From one that claims more, only the
    judge's statement of this claim is taken, so the entry does not repeat the others.
    """
    finding = findings[index]
    claim = {
        "cards": list(finding["cards"]),
        "locations": [{"path": finding["file"], "line": finding["line"]}],
    }
    if not value["entries"] and len(value["uncovered"]) == 1:
        return {**claim, **{k: finding[k] for k in ("scenario", "expected", "actual", "cause")}}
    stated = value["uncovered"][position]["claim"]
    return {
        **claim,
        "scenario": stated,
        "expected": UNSTATED,
        "actual": UNSTATED,
        "cause": UNSTATED,
    }


def _links(answer: dict) -> dict[str, int]:
    """The entries the answer's uncovered claims became, with each claim's position."""
    claims = answer["value"]["uncovered"]
    return {claim["entry"]: position for position, claim in enumerate(claims) if claim["entry"]}


def _became(answer: dict, defects: DefectList) -> tuple[str, ...]:
    """The entries that stand for the answer's uncovered claims now."""
    return tuple(dict.fromkeys(defects.standing(entry_id)["id"] for entry_id in _links(answer)))


def _unlinked(answer: dict) -> list[str]:
    return [c["claim"] for c in answer["value"]["uncovered"] if c["entry"] is None]


def current_answers(
    findings: list[dict], defects: DefectList, judgments: Judgments | None, version: str
) -> dict[Question, dict]:
    """The stored answers that still hold, by question."""
    if (
        judgments is None
        or judgments.judging_version != version
        or judgments.findings_digest != findings_digest(findings)
    ):
        return {}
    now = {entry_id: entry.digest for entry_id, entry in defects.listed.items()}
    current: dict[Question, dict] = {}
    about: dict[int, list[dict]] = defaultdict(list)
    naming: dict[int, set[str]] = defaultdict(set)
    for answer in judgments.answers:
        subject = answer["subject"]
        if answer["question"] == "finding":
            if finding_digest(findings[subject]) == answer["subject_digest"]:
                about[subject].append(answer)
        elif now.get(subject) == answer["subject_digest"]:
            current[Question("defect", subject, answer["judge"])] = answer
            for index in answer["value"]["findings"]:
                naming[index].add(subject)
    for index, answers in about.items():
        named = () if any(map(_links, answers)) else naming[index]
        if all(
            _links_hold(findings, index, answer, defects)
            and _entries_hold(defects, answer, judgments.lists[answer["list_version"]])
            and all(
                now[entry_id] == judgments.lists[answer["list_version"]].get(entry_id)
                for entry_id in named
            )
            for answer in answers
        ):
            current.update({Question("finding", index, a["judge"]): a for a in answers})
    return current


def _entries_hold(defects: DefectList, answer: dict, there: dict[str, str]) -> bool:
    """Whether each entry the answer covers still says all that the judge was shown of it;
    what was merged into it since only adds to that."""
    for entry_id in answer["value"]["entries"]:
        entry = defects.listed.get(entry_id)
        if entry is None:
            return False
        since = {e["id"] for e in entry.entries[1:] if there.get(e["id"]) != _replaced(e)}
        if there.get(entry_id) != entry.digest_without(since):
            return False
    return True


def _links_hold(findings: list[dict], index: int, answer: dict, defects: DefectList) -> bool:
    """Whether each entry the answer's claims became, or the one it was merged into, still
    describes that claim: once reworded it may mean another fault, and the claim would be lost
    with its text."""
    for entry_id, position in _links(answer).items():
        if defects.entry(entry_id) is None:
            return False
        entry = defects.listed.get(defects.standing(entry_id)["id"])
        claim = claim_of(findings, index, answer["value"], position)
        if entry is None or claim not in entry.claims:
            return False
    return True


@dataclass
class _FindingDirection:
    """The answer that stands for each Finding, and how it came to stand."""

    final: dict[int, dict] = field(default_factory=dict)
    disputed: list[int] = field(default_factory=list)
    uncompared: list[int] = field(default_factory=list)
    missing: list[Question] = field(default_factory=list)

    def claimed(self, entry_id: str) -> bool:
        return any(entry_id in answer["value"]["entries"] for answer in self.final.values())


def _finding_direction(findings: list[dict], current: dict[Question, dict]) -> _FindingDirection:
    """The judges agree on a Finding when they match it to the same entries and neither states
    a separate claim. Two such claims are texts, which nothing here can show to mean the same,
    so the decider answers then too; only a difference that can be seen is a dispute."""
    direction = _FindingDirection()
    for index in range(len(findings)):
        asked = [Question("finding", index, judge) for judge in BOTH]
        missing = [question for question in asked if question not in current]
        if missing:
            direction.missing += missing
            continue
        first, second = (current[question]["value"] for question in asked)
        standing = asked[0]
        if not same_answer(first, second):
            direction.disputed.append(index)
            standing = Question("finding", index, DECIDER)
        elif first["uncovered"]:
            direction.uncompared.append(index)
            standing = Question("finding", index, DECIDER)
        if standing in current:
            direction.final[index] = current[standing]
        else:
            direction.missing.append(standing)
    return direction


def same_answer(first: dict, second: dict) -> bool:
    """Whether two judges' answers about one Finding show no difference."""
    return first["entries"] == second["entries"] and len(first["uncovered"]) == len(
        second["uncovered"]
    )


def resolve(
    findings: list[dict],
    defects: DefectList,
    judgments: Judgments | None,
    version: str,
    tier: str,
) -> Resolution | Incomplete:
    """What the review with *findings* reported of *defects*, or what is still to be judged.

    *version* is the ``judging_version`` in use: answers of any other are not counted. While
    *tier* leaves the lists open, a claim without its entry means judging was interrupted, so
    the review is incomplete; once it locks them, the claim is one of ``unlisted``.
    """
    locked = lists_locked(tier)
    listed = defects.listed
    current = current_answers(findings, defects, judgments, version)
    direction = _finding_direction(findings, current)
    # A link holds only while its entry carries the claim, so that Finding reports the entry
    # and a judge has nothing left to say.
    own: dict[str, set[int]] = defaultdict(set)
    for index, answer in direction.final.items():
        for entry_id in _became(answer, defects):
            own[entry_id].add(index)
    missing, reported = list(direction.missing), {}
    disputed, conflicts, compared = [], [], 0
    for entry_id in listed if findings else ():
        asked = [Question("defect", entry_id, judge) for judge in BOTH]
        unanswered = [question for question in asked if question not in current]
        if unanswered:
            missing += unanswered
            continue
        first, second = (current[question]["value"] for question in asked)
        agreed = first["reported"] == second["reported"]
        either = {*first["findings"], *second["findings"]}
        named = set(first["findings"]) & set(second["findings"]) or either
        if entry_id in own:
            reported[entry_id] = tuple(sorted(own[entry_id] | (named if agreed else set())))
            continue
        settle = not agreed
        if not agreed:
            disputed.append(entry_id)
        elif not direction.missing and (
            (claimed := direction.claimed(entry_id))
            # A Finding whose claims have entries is not asked about later ones.
            or all(
                judgments.lists[direction.final[index]["list_version"]].get(entry_id)
                == listed[entry_id].digest
                for index in named
            )
        ):
            compared += 1
            if claimed != first["reported"]:
                conflicts.append(entry_id)
                settle = True
        if settle:
            decider = Question("defect", entry_id, DECIDER)
            if decider not in current:
                missing.append(decider)
                continue
            named = set(current[decider]["value"]["findings"])
        if named:
            reported[entry_id] = tuple(sorted(named))
    unlisted = [(i, claim) for i, answer in direction.final.items() for claim in _unlinked(answer)]
    if missing or (unlisted and not locked):
        unopened = () if locked else tuple(dict.fromkeys(index for index, _ in unlisted))
        return Incomplete(tuple(missing), unopened)
    opened = {
        index: _became(answer, defects)
        for index, answer in direction.final.items()
        if _links(answer)
    }
    return Resolution(
        reported=reported,
        unlisted=tuple(unlisted),
        opened=opened,
        disputed_defects=tuple(disputed),
        disputed_findings=tuple(direction.disputed),
        uncompared_findings=tuple(direction.uncompared),
        conflicts=tuple(conflicts),
        compared=compared,
    )


def unopened_claims(
    findings: list[dict], defects: DefectList, judgments: Judgments | None, version: str
) -> list[tuple[int, dict]]:
    """Each Finding with a claim that has no entry, and the stored answer stating it."""
    current = current_answers(findings, defects, judgments, version)
    final = _finding_direction(findings, current).final
    return [(index, answer) for index, answer in final.items() if _unlinked(answer)]


def prompt_for(question: Question, findings: list[dict], defects: DefectList) -> str:
    listed = defects.listed
    if question.kind == "defect":
        return defect_prompt(listed[question.subject].claims, findings)
    return finding_prompt(
        findings[question.subject], {entry_id: entry.claims for entry_id, entry in listed.items()}
    )


def read_reply(question: Question, reply: str, findings: list[dict], defects: DefectList) -> dict:
    """The value *reply* gives, or ``ReviewFormatError``: an answer naming a Finding or an
    entry the judge was not shown is no answer."""
    if question.kind == "defect":
        return parse_defect_answer(reply, len(findings))
    return parse_finding_answer(reply, defects.listed.keys())


def subject_digest(question: Question, findings: list[dict], defects: DefectList) -> str:
    if question.kind == "defect":
        return defects.listed[question.subject].digest
    return finding_digest(findings[question.subject])
