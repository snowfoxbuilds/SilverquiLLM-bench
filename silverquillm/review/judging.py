"""Judge reviews until each has every answer it needs, opening pending entries on the way.

Each round asks every judge its missing questions at once, stores what came back, and works
out what is still missing. All state is in the Results Repo's files, so a run cut short at
any point is continued by running it again: only what is missing is asked, and an entry
written before its answer was linked is found again instead of opened twice.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
from collections import Counter, defaultdict
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Protocol

from silverquillm.karn.benchmark import is_benchmark_id
from silverquillm.karn.definition import KarnError, canonical, read_regular, strict_json
from silverquillm.karn.exclusions import load_exclusions
from silverquillm.karn.records import KarnRunRecord, read_record
from silverquillm.results_repo import (
    CANDIDATE_DIRNAME,
    MANIFEST_FILENAME,
    RESULTS_DIRNAME,
    InvalidRunRecordError,
)

from .defects import DefectList, read_item_defects, write_defects
from .documents import ReviewFormatError
from .findings import findings_digest, validate_review_block
from .judgments import Judges, Judgments, read_review_judgments, write_judgments
from .layout import BENCHMARK_ID, Layout
from .prompts import MAX_UNCOVERED, judging_version
from .resolution import (
    Incomplete,
    Question,
    Resolution,
    claim_of,
    current_answers,
    lists_locked,
    prompt_for,
    read_reply,
    resolve,
    shown,
    still_carries,
    subject_digest,
    unopened_claims,
)

# One container's worth, so an interrupted run loses little and a container's budget suffices.
MAX_QUESTIONS = 200
# An answer that breaks the format, or none at all, is asked for again this often in one run.
MAX_ASKS = 3
STOP_POLL_SECONDS = 1
# The execution statuses of a run that counts: the Results Repo's `execution_ok`.
EXECUTED = ("completed", "deadline")


@dataclass(frozen=True)
class Asked:
    """What one judge gave back for a group of questions."""

    replies: dict[str, str]
    """The judge's text by question id; a question it did not answer is absent."""
    problems: tuple[str, ...] = ()
    stopped: str | None = None
    """Why asking this judge again now is pointless, such as a spent usage limit."""


class Judging(Protocol):
    """Who answers questions: judge containers, or a test's stand-in."""

    def ask(self, role: str, questions: Sequence[tuple[str, str]]) -> Asked: ...

    def stop(self) -> None:
        """Cut short every ``ask`` under way, each still returning what it has."""


@dataclass
class Review:
    run_id: str
    candidate_hash: str
    item: str
    findings: list[dict]
    judgments: Judgments | None = None
    record: KarnRunRecord | None = field(default=None, repr=False)
    problem: str | None = None
    """Why its stored judgments cannot be used: they are damaged, or another review's."""

    @property
    def key(self) -> tuple[str, str]:
        return self.candidate_hash, self.run_id


@dataclass(frozen=True)
class LeftOut:
    """A recorded review that is neither judged nor scored, and why."""

    run_id: str
    candidate_hash: str
    budget_seconds: int
    reason: str


@dataclass
class JudgingReport:
    complete: list[str] = field(default_factory=list)
    incomplete: dict[str, Incomplete] = field(default_factory=dict)
    opened: dict[str, list[str]] = field(default_factory=lambda: defaultdict(list))
    """The pending entries this run opened, by Review Item."""
    answered: int = 0
    problems: list[str] = field(default_factory=list)
    left_out: list[LeftOut] = field(default_factory=list)


def benchmark_tier(bench_root: Path) -> str:
    """The benchmark's tier; one that is missing or unknown is refused, never unlocked."""
    try:
        path = Path(bench_root) / "benchmarks" / BENCHMARK_ID / "config.json"
        tier = strict_json(read_regular(path))["tier"]
    except (KarnError, KeyError, TypeError):
        raise KarnError("review_tier_unavailable") from None
    lists_locked(tier)
    return tier


def _run_directories(results_repo: Path) -> Iterator[Path]:
    """Every ``results/<candidate-hash>/<run-id>/``, one without its manifest included.

    ``iter_run_dirs`` passes over such a directory, which here would lose a review unnoticed.
    """
    results = Path(results_repo) / RESULTS_DIRNAME
    for candidate in sorted(results.iterdir()) if results.is_dir() else ():
        if candidate.is_dir() and not candidate.name.startswith("."):
            for run in sorted(candidate.iterdir()):
                if run.is_dir() and run.name != CANDIDATE_DIRNAME and not run.name.startswith("."):
                    yield run


def _review_manifest(directory: Path) -> dict | None:
    """The manifest of a record of this benchmark, told without validating every other one.

    One that is missing or does not tell its benchmark is refused: it may be a review, and
    passing over it would lose its claims and change a score unnoticed."""
    path = directory / MANIFEST_FILENAME
    try:
        if path.is_symlink() or not path.is_file():
            raise ValueError("no regular file")
        manifest = json.loads(path.read_text())
        if not isinstance(manifest, dict) or not is_benchmark_id(manifest.get("benchmark")):
            raise ValueError("names no benchmark")
        if manifest["benchmark"] != BENCHMARK_ID:
            return None
        budget = manifest.get("budget_seconds")
        if type(budget) is not int or budget < 1:
            raise ValueError("budget_seconds is no positive integer")
    except (OSError, ValueError, RecursionError) as error:
        raise KarnError(f"manifest_unreadable:{path}: {error}") from None
    return manifest


def _staged_item(manifest: dict) -> str | None:
    value: object = manifest
    for name in ("run_metadata", "benchmark_input", "review_item"):
        value = value.get(name) if isinstance(value, dict) else None
    return value if isinstance(value, str) else None


def _with_judgments(layout: Layout, review: Review) -> Review:
    path = layout.judgment(review.candidate_hash, review.run_id)
    if path.exists() or path.is_symlink():
        try:
            judged = read_review_judgments(path, *review.key, review.item)
            if judged.findings_digest == findings_digest(review.findings) and any(
                index >= len(review.findings) for index in judged.named_findings()
            ):
                raise KarnError("names a finding the review does not have")
            review.judgments = judged
        except (KarnError, OSError) as error:
            review.problem = "unusable judgments: " + _reason(error)
    return review


def scan_reviews(
    results_repo: Path, *, runs=(), items=(), candidates=()
) -> tuple[list[Review], list[LeftOut]]:
    """The recorded reviews that are judged and scored, in item and run order, and the others.

    A review counts when no exclusion names it, it executed, and it left valid Findings: the
    claims of any other would cost the operator rulings that no score uses. *runs* and
    *candidates* are ids, hashes or prefixes of them.
    """
    layout, excluded = Layout(results_repo), load_exclusions(results_repo)
    found, left_out = [], []
    for directory in _run_directories(results_repo):
        if (runs and not directory.name.startswith(tuple(runs))) or (
            candidates and not directory.parent.name.startswith(tuple(candidates))
        ):
            continue
        manifest = _review_manifest(directory)
        if manifest is None or (items and _staged_item(manifest) not in (None, *items)):
            continue
        reason = review = None
        if directory.name in excluded:
            reason = "excluded:" + excluded[directory.name].reason
        else:
            try:
                record = read_record(directory)
                status = record.run_metadata["execution"]["status"]
                # A run that ended before its Findings were read has no review to look at.
                if status not in EXECUTED:
                    reason = "execution_" + status
                else:
                    block = validate_review_block(record.run_metadata.get("review"))
                    if block["findings_status"] != "valid":
                        reason = "findings_" + block["findings_status"]
                    else:
                        review = _with_judgments(
                            layout,
                            Review(
                                record.run_id,
                                record.candidate.hash,
                                block["item"],
                                block["findings"],
                                record=record,
                            ),
                        )
            except (InvalidRunRecordError, KarnError) as error:
                # Leaving a damaged review out would leave its claims out of the lists unnoticed.
                raise KarnError(f"review_unreadable:{directory.name}: {error}") from None
        if review is not None:
            found.append(review)
        else:
            budget = manifest["budget_seconds"]
            left_out.append(LeftOut(directory.name, directory.parent.name, budget, reason))
    return sorted(found, key=lambda review: (review.item, review.run_id)), left_out


def select_reviews(results_repo: Path) -> list[Review]:
    """The recorded reviews that are judged and scored."""
    return scan_reviews(results_repo)[0]


def _refuse_unjudged(runs, found: list[Review], left_out: list[LeftOut]) -> None:
    """Refuse a named run that will not be judged, saying why. A prefix that also matches
    reviews to judge selects those."""
    for run in runs:
        reasons = [f"{row.run_id}: {row.reason}" for row in left_out if row.run_id.startswith(run)]
        exact = any(row.run_id == run for row in left_out)
        if exact or not any(review.run_id.startswith(run) for review in found):
            if reasons:
                raise KarnError("review_not_judged:" + "; ".join(reasons))
            raise KarnError("review_selection_matched_nothing:" + run)


def with_answers(
    review: Review, defects: DefectList, version: str, values: dict[Question, dict]
) -> Judgments:
    """The review's judgments with *values* added, all asked on *defects*, and every answer
    that no longer holds dropped."""
    kept = current_answers(review.findings, defects, review.judgments, version)
    kept.update(
        {
            question: {
                "question": question.kind,
                "subject": question.subject,
                "subject_digest": subject_digest(question, review.findings, defects),
                "judge": question.judge,
                "list_version": defects.version,
                "value": value,
            }
            for question, value in values.items()
        }
    )
    answers = list(kept.values())
    known = {
        **(review.judgments.lists if review.judgments else {}),
        defects.version: shown(defects),
    }
    return Judgments(
        run_id=review.run_id,
        candidate_hash=review.candidate_hash,
        item=review.item,
        findings_digest=findings_digest(review.findings),
        judging_version=version,
        answers=answers,
        lists={name: known[name] for name in {answer["list_version"] for answer in answers}},
    )


def _claims_again(
    defects: DefectList, own: list[dict], matched: list[str], made: list[dict]
) -> list[dict]:
    """The separate claims *made* of a Finding as they are stored, each with the entry it
    already has among the Finding's *own*, or none.

    A Finding asked again may state its claims in other words. As many as it has unmatched
    entries are taken for those entries' claims, or judges who never match an entry they were
    shown would open another each time. A Finding never has more entries than one answer may
    state claims, so asking ends whatever the judges say.
    """
    spare = [e for e in own if defects.standing(e["id"])["id"] not in matched]
    if len(made) <= len(spare) or (own and len(own) + len(made) > MAX_UNCOVERED):
        return [{"claim": e["claim"]["scenario"], "entry": e["id"]} for e in spare or own]
    known = {canonical(entry["claim"]): entry["id"] for entry in own}
    return [{"claim": c["scenario"], "entry": known.get(canonical(c))} for c in made]


def open_entries(
    review: Review, defects: DefectList, version: str
) -> tuple[DefectList, Judgments, list[str]]:
    """The list with a pending entry for each of the review's unlisted claims, the answers
    linked to them, and the ids that are new.

    The list must be written first. A run stopped before the answers were leaves entries that
    name this Finding: those are linked, not repeated, unless one was reworded or split since,
    when the Finding is asked about again on the list as it is.
    """
    entries, new = list(defects.entries), []
    linked: dict[int, dict | None] = {}
    for index, answer in unopened_claims(review.findings, defects, review.judgments, version):
        origin = {
            "kind": "finding",
            "candidate_hash": review.candidate_hash,
            "run_id": review.run_id,
            "finding": index,
        }
        there = review.judgments.lists[answer["list_version"]]
        own, changed = [], False
        for entry in defects.entries:
            if entry["origin"] == origin:
                stated = entry["claim"]["scenario"]
                if still_carries(defects, entry["id"], review.findings[index], stated):
                    own.append(entry)
                else:
                    changed = changed or entry["id"] not in there
        if changed:
            linked[index] = None
            continue
        value = answer["value"]
        made = [
            claim_of(review.findings[index], value, position)
            for position in range(len(value["uncovered"]))
        ]
        claims = _claims_again(defects, own, value["entries"], made)
        for claim, wording in zip(claims, made, strict=False):
            if claim["entry"] is None:
                claim["entry"] = DefectList(defects.item, entries).next_id()
                entries.append(
                    {
                        "id": claim["entry"],
                        "status": "pending",
                        "claim": wording,
                        "evidence": [],
                        "origin": origin,
                        "ruling": None,
                    }
                )
                new.append(claim["entry"])
        linked[index] = {**answer, "value": {**value, "uncovered": claims}}
    answers = []
    for answer in review.judgments.answers:
        about = answer["subject"] if answer["question"] == "finding" else None
        if about in linked:
            replacement = linked[about]
            if replacement is None:
                continue
            if replacement["judge"] == answer["judge"]:
                answer = replacement
        answers.append(answer)
    named = {answer["list_version"] for answer in answers}
    judgments = replace(
        review.judgments,
        answers=answers,
        lists={name: held for name, held in review.judgments.lists.items() if name in named},
    )
    return DefectList(defects.item, entries), judgments, new


def _reason(error: Exception) -> str:
    return str(error) if isinstance(error, KarnError) else type(error).__name__


@contextlib.contextmanager
def _exclusive(directory: Path) -> Iterator[None]:
    """One judging run at a time: two would each open entries for the same claims."""
    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise KarnError("judging_in_progress") from None
        yield
    finally:
        os.close(descriptor)


class _Run:
    def __init__(self, layout: Layout, reviews: list[Review], judging, version, tier, report):
        self.layout, self.reviews, self.judging = layout, reviews, judging
        self.version, self.tier, self.log = version, tier, report
        self.asks: Counter = Counter()
        self.stopped: set[str] = set()
        self.closed: set[str] = set()
        """Items whose list took no entry, which is not tried again in this run."""
        self.report = JudgingReport()
        self.unsaved: set[tuple] = set()
        """Reviews whose answers cannot be read or stored, so none are asked for."""
        for review in reviews:
            if review.problem is not None:
                self.unsaved.add(review.key)
                self.report.problems.append(f"{review.run_id}: {review.problem}")
        self.unreadable: dict[str, str] = {}

    def lists(self) -> dict[str, DefectList]:
        """The items' readable lists, read afresh each round: the operator may rule on entries
        while judges are at work, and a file being edited may be whole again next time."""
        found, self.unreadable = {}, {}
        for item in self.items():
            try:
                found[item] = read_item_defects(self.layout.defects(item), item)
            except (KarnError, OSError) as error:
                self.unreadable[item] = _reason(error)
        return found

    def items(self) -> list[str]:
        return list(dict.fromkeys(review.item for review in self.reviews))

    def outcome(self, review: Review, defects: DefectList) -> Resolution | Incomplete:
        return resolve(review.findings, defects, review.judgments, self.version, self.tier)

    def save(self, review: Review, judgments: Judgments) -> bool:
        """Store the review's answers. One review's failure is its own: others are stored."""
        path = self.layout.judgment(review.candidate_hash, review.run_id)
        try:
            write_judgments(path, judgments)
        except (KarnError, OSError) as error:
            self.unsaved.add(review.key)
            self.report.problems.append(f"{review.run_id}: answers not stored: {_reason(error)}")
            return False
        review.judgments = judgments
        return True

    def open_pending(self, lists: dict[str, DefectList]) -> bool:
        """Open entries for one settled review of each item. The item's other reviews are then
        asked about them before their own claims are, so a claim they share opens once."""
        again = False
        for item, defects in lists.items():
            for review in self.reviews:
                if review.item != item or item in self.closed or review.key in self.unsaved:
                    continue
                outcome = self.outcome(review, defects)
                if isinstance(outcome, Incomplete) and outcome.unopened and not outcome.missing:
                    again = self.open_for(review, defects) or again
                    break
        return again

    def open_for(self, review: Review, defects: DefectList) -> bool:
        """Open the review's entries. False when that failed; True to look at everything again,
        also when the operator changed the list meanwhile and nothing was written."""
        path = self.layout.defects(review.item)
        changed, judgments, new = open_entries(review, defects, self.version)
        try:
            if new:
                # The version covers rulings too, so a ruling just saved is not written over.
                if read_item_defects(path, review.item).version != defects.version:
                    return True
                write_defects(path, changed)
                self.report.opened[review.item] += new
        except (KarnError, OSError) as error:
            self.closed.add(review.item)
            self.report.problems.append(f"{review.item}: no entry opened: {_reason(error)}")
            return False
        self.save(review, judgments)
        return True

    def questions(self, lists: dict[str, DefectList]) -> dict[str, list[tuple[Review, Question]]]:
        """What to ask each judge now, at most one container's worth each."""
        batches: dict[str, list[tuple[Review, Question]]] = defaultdict(list)
        for review in self.reviews:
            if review.item not in lists or review.key in self.unsaved:
                continue
            outcome = self.outcome(review, lists[review.item])
            for question in outcome.missing if isinstance(outcome, Incomplete) else ():
                batch = batches[question.judge]
                key = self.key(review, question, lists[review.item])
                if (
                    question.judge not in self.stopped
                    and self.asks[key] < MAX_ASKS
                    and len(batch) < MAX_QUESTIONS
                ):
                    batch.append((review, question))
        return {role: batch for role, batch in batches.items() if batch}

    @staticmethod
    def key(review: Review, question: Question, defects: DefectList) -> tuple:
        # On another list a Finding is another question, with its own tries.
        about = defects.version if question.kind == "finding" else ""
        return review.key, question, subject_digest(question, review.findings, defects), about

    def round(self, lists: dict[str, DefectList], batches) -> None:
        """Ask every judge its batch at once, and store the answers even when interrupted."""
        asked = {
            role: [
                (f"q{n:04d}", prompt_for(question, review.findings, lists[review.item]))
                for n, (review, question) in enumerate(batch, 1)
            ]
            for role, batch in batches.items()
        }
        for role, questions in asked.items():
            self.log(f"asking the {role} judge {len(questions)} questions")
        with ThreadPoolExecutor(max_workers=len(asked)) as pool:
            futures = {
                role: pool.submit(self.judging.ask, role, questions)
                for role, questions in asked.items()
            }
            interruption = self.finish(list(futures.values()))
        values: dict[tuple, dict[Question, dict]] = defaultdict(dict)
        failure = None
        for role, future in futures.items():
            try:
                result = future.result()
            except (KarnError, OSError) as error:
                result = Asked({}, stopped=str(error) or type(error).__name__)
            except Exception as error:  # noqa: BLE001 -- raised below, once answers are stored.
                failure = failure or error
                continue
            self.take(role, batches[role], result, lists, values)
        for review in self.reviews:
            if review.key in values:
                given = values[review.key]
                if self.save(review, with_answers(review, lists[review.item], self.version, given)):
                    self.report.answered += len(given)
        if interruption or failure:
            raise interruption or failure

    def finish(self, futures: list[Future]) -> KeyboardInterrupt | None:
        try:
            wait(futures)
            return None
        except KeyboardInterrupt as interruption:
            # A container may be about to start, so stopping is repeated until all are done.
            while wait(futures, timeout=0).not_done:
                self.judging.stop()
                wait(futures, timeout=STOP_POLL_SECONDS)
            return interruption

    def take(self, role: str, batch, result: Asked, lists, values) -> None:
        self.report.problems += [f"{role}: {problem}" for problem in result.problems]
        if result.stopped is not None:
            self.stopped.add(role)
            self.report.problems.append(f"{role}: stopped: {result.stopped}")
        for n, (review, question) in enumerate(batch, 1):
            defects = lists[review.item]
            self.asks[self.key(review, question, defects)] += 1
            reply = result.replies.get(f"q{n:04d}")
            if reply is None:
                continue
            try:
                value = read_reply(question, reply, review.findings, defects)
            except ReviewFormatError as error:
                about = f"{review.run_id} {question.kind} {question.subject}"
                self.report.problems.append(f"{role}: {about}: refused answer: {error}")
                continue
            values[review.key][question] = value

    def run(self) -> JudgingReport:
        while True:
            lists = self.lists()
            if not lists_locked(self.tier) and self.open_pending(lists):
                continue
            batches = self.questions(lists)
            if not batches:
                break
            self.round(lists, batches)
        for item, reason in self.unreadable.items():
            self.report.problems.append(f"{item}: unreadable Defect List: {reason}")
        for review in self.reviews:
            outcome = (
                self.outcome(review, lists[review.item])
                if review.item in lists and review.problem is None
                else Incomplete(())
            )
            if isinstance(outcome, Incomplete):
                self.report.incomplete[review.run_id] = outcome
            else:
                self.report.complete.append(review.run_id)
        return self.report


def judge_reviews(
    results_repo: Path,
    judging: Judging,
    *,
    in_use: Judges,
    tier: str,
    runs=(),
    items=(),
    report: Callable[[str], None] = lambda message: None,
) -> JudgingReport:
    """Ask the judges in use everything the selected reviews still need.

    *in_use* names the judges that *judging* asks. The caller verified their builds against it,
    so it is not read again: answers must carry the judges that gave them.
    Defect Lists gain pending entries unless *tier* locks them. An interruption is raised
    again once the answers already given are stored.
    """
    lists_locked(tier)
    layout = Layout(results_repo)
    if not layout.root.is_dir():
        raise KarnError(f"no reviews/{BENCHMARK_ID} in {results_repo}")
    with _exclusive(layout.root):
        version = judging_version(in_use)
        reviews, left_out = scan_reviews(results_repo, runs=runs, items=items)
        _refuse_unjudged(runs, reviews, left_out)
        judged = _Run(layout, reviews, judging, version, tier, report).run()
        judged.left_out = left_out
        return judged
