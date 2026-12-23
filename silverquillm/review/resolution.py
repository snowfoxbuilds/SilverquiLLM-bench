"""From stored judge answers to what one review reported.

Everything here is pure: the same Findings, Defect List, answers and Benchmark Tier always
give the same result, so counts and scores are derived when wanted and never stored.

One answer stands for each Finding, and it says both which entries the Finding reports and
which of its claims are separate. Taken from two answers, a fault could be counted twice or
not at all. So where judges disagree about whether a Finding reports an entry, in one
direction or between the two, the decider is asked about that Finding, once it was shown the
entry, and its answer is the one that stands.

An answer counts only while it is current. A defect's answer is current while the entry
still reads as it did when the judge saw it; a ruling changes nothing a judge saw. A
Finding's answers are dropped together, and asked again, when an entry they name was merged
away, split or reworded, or when an entry one of its claims became no longer carries it.
Merging such an entry into another settles the claim: the merge is followed. They are also
asked again when a judge says the Finding reports an entry they were not shown as it reads
now, so that a claim another review made first is matched and not repeated.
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
    """Entries that only one of the two judges found reported, but for the review's own claims."""
    disputed_findings: tuple[int, ...] = ()
    """Findings the two judges matched to different entries, or found a different number of
    separate claims in, settled by the decider."""
    uncompared_findings: tuple[int, ...] = ()
    """Findings on which they showed no difference but each stated separate claims in its own
    words, which the decider then stated. No sign of a disagreement."""
    conflicts: tuple[str, ...] = ()
    """Entries on which the two judges agreed, against what was settled about a Finding alone."""
    compared: int = 0
    """Entries on which they agreed, but for those that a claim of the review became."""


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


def _claim(finding: dict, texts: dict) -> dict:
    return {
        "cards": list(finding["cards"]),
        "locations": [{"path": finding["file"], "line": finding["line"]}],
        **texts,
    }


def _whole(finding: dict) -> dict:
    return _claim(finding, {k: finding[k] for k in ("scenario", "expected", "actual", "cause")})


def _part(finding: dict, stated: str) -> dict:
    unstated = dict.fromkeys(("expected", "actual", "cause"), UNSTATED)
    return _claim(finding, {"scenario": stated, **unstated})


def claim_of(finding: dict, value: dict, position: int) -> dict:
    """The Defect List claim for one uncovered claim of a Finding.

    A Finding that claims nothing else speaks for itself. From one that claims more, only the
    judge's statement of this claim is taken, so the entry does not repeat the others.
    """
    if not value["entries"] and len(value["uncovered"]) == 1:
        return _whole(finding)
    return _part(finding, value["uncovered"][position]["claim"])


def still_carries(defects: DefectList, entry_id: str, finding: dict, stated: str) -> bool:
    """Whether an entry opened for a Finding's claim, or the one it was merged into, still
    describes that claim: once reworded it may mean another fault, and the claim would be
    lost with its text."""
    entry = defects.entry(entry_id)
    return (
        entry is not None
        and defects.standing(entry_id)["id"] in defects.listed
        and entry["claim"] in (_whole(finding), _part(finding, stated))
    )


def _became(answer: dict, defects: DefectList) -> set[str]:
    """The entries that stand for the answer's uncovered claims now."""
    claims = answer["value"]["uncovered"]
    return {
        defects.standing(claim["entry"])["id"] for claim in claims if defects.entry(claim["entry"])
    }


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
    current: dict[Question, dict] = {}
    about: dict[int, list[dict]] = defaultdict(list)
    naming: dict[int, set[str]] = defaultdict(set)
    for answer in judgments.answers:
        subject = answer["subject"]
        if answer["question"] == "finding":
            if finding_digest(findings[subject]) == answer["subject_digest"]:
                about[subject].append(answer)
        elif subject in defects.listed and (
            defects.listed[subject].digest == answer["subject_digest"]
        ):
            current[Question("defect", subject, answer["judge"])] = answer
            for index in answer["value"]["findings"]:
                naming[index].add(subject)
    for index, answers in about.items():
        # Nobody need be shown the entries that this Finding's own claims became.
        named = naming[index].difference(*(_became(answer, defects) for answer in answers))
        if all(
            _entries_hold(defects, answer, judgments.lists[answer["list_version"]])
            and named <= _answered(defects, judgments, answer)
            and all(
                still_carries(defects, claim["entry"], findings[index], claim["claim"])
                for claim in answer["value"]["uncovered"]
                if claim["entry"]
            )
            for answer in answers
        ):
            current.update({Question("finding", index, a["judge"]): a for a in answers})
    return current


def _answered(defects: DefectList, judgments: Judgments, answer: dict) -> set[str]:
    """The entries about which the answer says whether the Finding reports them: those it
    matched, and those the judge was shown as they read now."""
    there = judgments.lists[answer["list_version"]]
    shown_now = {e for e, entry in defects.listed.items() if there.get(e) == entry.digest}
    return shown_now.union(answer["value"]["entries"])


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


@dataclass
class _Settled:
    """The one answer that stands for each Finding, and how the judges came to it."""

    stands: dict[int, dict] = field(default_factory=dict)
    alone: dict[int, dict] = field(default_factory=dict)
    """What stood before the Finding was compared with the answers about the defects."""
    missing: list[Question] = field(default_factory=list)
    disputed_defects: list[str] = field(default_factory=list)
    disputed_findings: list[int] = field(default_factory=list)
    uncompared: list[int] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)
    compared: int = 0


def _settle(
    findings: list[dict], defects: DefectList, judgments: Judgments | None, version: str
) -> _Settled:
    current = current_answers(findings, defects, judgments, version)
    settled = _Settled()
    _settle_findings(settled, findings, current)
    if not findings:
        return settled
    became: dict[int, set[str]] = defaultdict(set)
    for question, answer in current.items():
        if question.kind == "finding":
            became[question.subject] |= _became(answer, defects)
    for entry_id in defects.listed:
        asked = [Question("defect", entry_id, judge) for judge in BOTH]
        unanswered = [question for question in asked if question not in current]
        if unanswered:
            settled.missing += unanswered
            continue
        first, second = (set(current[question]["value"]["findings"]) for question in asked)
        # The judges need not agree on every Finding that reports the entry, only on one.
        both, either = first & second, first | second
        own = {i for i in settled.alone if entry_id in became[i]}
        matched = {i for i, a in settled.alone.items() if entry_id in a["value"]["entries"]}
        # Nobody need say that an entry reports the claim it was opened for.
        against = ((both - matched) | (matched - either)) - own & settled.alone.keys()
        doubtful = (set() if both else either) - own & settled.alone.keys()
        if not own and bool(first) != bool(second):
            settled.disputed_defects.append(entry_id)
        elif not own:
            settled.compared += 1
            if against:
                settled.conflicts.append(entry_id)
        for index in sorted(against | doubtful):
            decider = Question("finding", index, DECIDER)
            answer = current.get(decider)
            if answer is None or entry_id not in _answered(defects, judgments, answer):
                settled.missing.append(decider)
    settled.missing = list(dict.fromkeys(settled.missing))
    return settled


def _settle_findings(
    settled: _Settled, findings: list[dict], current: dict[Question, dict]
) -> None:
    """The judges agree on a Finding when they match it to the same entries and neither states
    a separate claim. Two such claims are texts, which nothing here can show to mean the same,
    so the decider answers then too; only a difference that can be seen is a dispute."""
    for index in range(len(findings)):
        asked = [Question("finding", index, judge) for judge in BOTH]
        missing = [question for question in asked if question not in current]
        if missing:
            settled.missing += missing
            continue
        first, second = (current[question]["value"] for question in asked)
        decider = Question("finding", index, DECIDER)
        settled.alone[index] = current[asked[0]]
        if not same_answer(first, second):
            settled.disputed_findings.append(index)
        elif first["uncovered"]:
            settled.uncompared.append(index)
        else:
            settled.stands[index] = current.get(decider, current[asked[0]])
            continue
        if decider in current:
            settled.stands[index] = settled.alone[index] = current[decider]
        else:
            del settled.alone[index]
            settled.missing.append(decider)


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
    settled = _settle(findings, defects, judgments, version)
    unlisted = [(i, claim) for i, a in sorted(settled.stands.items()) for claim in _unlinked(a)]
    if settled.missing or (unlisted and not locked):
        unopened = () if locked else tuple(dict.fromkeys(index for index, _ in unlisted))
        return Incomplete(tuple(settled.missing), unopened)
    reported: dict[str, set[int]] = defaultdict(set)
    opened = {}
    for index, answer in sorted(settled.stands.items()):
        became = _became(answer, defects)
        if became:
            opened[index] = tuple(sorted(became))
        for entry_id in {*answer["value"]["entries"], *became}:
            reported[entry_id].add(index)
    heard = set().union(*reported.values(), (index for index, _ in unlisted))
    assert heard == set(range(len(findings))), "a Finding reports nothing and claims nothing"
    return Resolution(
        reported={e: tuple(sorted(reported[e])) for e in defects.listed if e in reported},
        unlisted=tuple(unlisted),
        opened=opened,
        disputed_defects=tuple(settled.disputed_defects),
        disputed_findings=tuple(settled.disputed_findings),
        uncompared_findings=tuple(settled.uncompared),
        conflicts=tuple(settled.conflicts),
        compared=settled.compared,
    )


def unopened_claims(
    findings: list[dict], defects: DefectList, judgments: Judgments | None, version: str
) -> list[tuple[int, dict]]:
    """Each Finding with a claim that has no entry, and the answer that stands for it."""
    stands = _settle(findings, defects, judgments, version).stands
    return [(index, answer) for index, answer in stands.items() if _unlinked(answer)]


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
