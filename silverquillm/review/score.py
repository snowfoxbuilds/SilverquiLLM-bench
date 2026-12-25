"""Review Counts and Review F1, derived when read and never stored.

    recall    = (Defects Found + Root Causes Named) / (listed defects + root causes)
    precision = Right Claims / (Right Claims + False Claims)

Review F1 is their harmonic mean. A Right Claim is a confirmed entry a review reports, one
whatever the number of its cards, so that it weighs as much as a False Claim.

A confirmed entry is one root cause and a listed defect for each card it affects. Naming the
cause finds every one of them, since whoever fixes it fixes them all. Otherwise a review finds
the affected cards that its Findings of the entry name, and one when they name none: it did
find a defect, and it showed no more than one.

One review has counts only. The score is a candidate's over the whole Review Set: each scored
Review Item's counts are averaged over the candidate's reviews of it, then summed. A root
cause may lie behind defects of several items and is one point all the same: the share of an
item's reviews that name it is averaged over the items that have it, so that neither their
number nor uneven repeats change its weight. Whatever keeps an item from being counted makes
the score unavailable, with the reason: a number over part of the Review Set would read like
one over all of it.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path

from silverquillm.karn.definition import DIGEST, KarnError, canonical, digest

from .cards import named_among
from .defects import NEUTRAL_REASONS, DefectList, read_item_defects
from .items import ReviewItem, read_placed_item
from .judging import Review, scan_reviews
from .judgments import read_judges
from .layout import Layout
from .prompts import judging_version
from .resolution import Incomplete, Resolution, lists_locked, resolve

#: The scored Review Items a Review F1 is over (CODE-REVIEW-BENCHMARK.md).
REVIEW_SET_SIZE = 10
#: What a run was given, as its record's ``benchmark_input`` names it.
WORKSPACE, PROMPT = "workspace_digest", "prompt_digest"
UNKNOWN_FAMILY = "unknown"
FAMILY_PREFIXES = {"claude-": "claude", "gpt-": "gpt"}


def model_family(model: str | None) -> str:
    """The family of a requested model, by its name; ``provider/model`` names count too.

    The login or CLI would not tell: some constructs run one family's model behind the
    other's CLI.
    """
    name = (model or "").rpartition("/")[2]
    return next((f for p, f in FAMILY_PREFIXES.items() if name.startswith(p)), UNKNOWN_FAMILY)


@dataclass(frozen=True)
class FoundEntry:
    """A confirmed entry that a review reports, and which of its defects that finds."""

    id: str
    cards: tuple[str, ...]
    """The affected cards found; none when the review names neither one of them nor the cause."""
    affected: int | None
    """How many cards the entry affects; None while its list does not say."""

    @property
    def defects(self) -> int | None:
        return None if self.affected is None else max(len(self.cards), 1)


@dataclass(frozen=True)
class ReviewCounts:
    """What one review came to. Every id is a distinct Defect List entry, or root cause."""

    found: tuple[FoundEntry, ...]
    missed: tuple[str, ...]
    listed_defects: int | None
    """None, as are the defects found, while an entry does not say which cards it affects."""
    causes_named: tuple[str, ...]
    """The root causes, of found defects only, that the review names."""
    false: tuple[str, ...]
    pending: tuple[str, ...]
    unlisted: int
    """Pending claims no entry can be opened for, because release locked the list."""
    neutral: Mapping[str, tuple[str, ...]]
    in_test_results: tuple[str, ...]
    """The found entries that the test results shown to the reviewer already expose."""

    @property
    def defects_found(self) -> int | None:
        if self.listed_defects is None:
            return None
        return sum(entry.defects for entry in self.found)

    def to_dict(self) -> dict:
        return {
            "defects_found": self.defects_found,
            "listed_defects": self.listed_defects,
            "entries_found": {
                entry.id: {
                    "defects": entry.defects,
                    "of": entry.affected,
                    "cards": list(entry.cards),
                }
                for entry in self.found
            },
            "entries_missed": list(self.missed),
            "root_causes_named": list(self.causes_named),
            "false_claims": list(self.false),
            "pending_claims": list(self.pending),
            "pending_claims_unlisted": self.unlisted,
            "neutral": {reason: list(entries) for reason, entries in self.neutral.items()},
            "found_in_test_results": list(self.in_test_results),
        }


def _found_entry(entry: dict, findings: Sequence[dict], resolution: Resolution) -> FoundEntry:
    affected = entry.get("affected_cards")
    if affected is None:
        return FoundEntry(entry["id"], (), None)
    if entry["id"] in resolution.causes_named:
        found = affected
    else:
        reporting = (findings[index] for index in resolution.reported[entry["id"]])
        found = named_among(affected, (card for finding in reporting for card in finding["cards"]))
    return FoundEntry(entry["id"], tuple(sorted(found)), len(affected))


def _listed_defects(defects: DefectList) -> int | None:
    if defects.without_affected_cards():
        return None
    return sum(len(entry["affected_cards"]) for entry in defects.active("confirmed"))


def review_counts(
    findings: Sequence[dict], resolution: Resolution, defects: DefectList
) -> ReviewCounts:
    def reported(status: str) -> list[dict]:
        return [entry for entry in defects.active(status) if entry["id"] in resolution.reported]

    def ids(entries: Iterable[dict]) -> tuple[str, ...]:
        return tuple(entry["id"] for entry in entries)

    found, neutral = reported("confirmed"), reported("neutral")
    return ReviewCounts(
        found=tuple(_found_entry(entry, findings, resolution) for entry in found),
        missed=ids(e for e in defects.active("confirmed") if e["id"] not in resolution.reported),
        listed_defects=_listed_defects(defects),
        causes_named=tuple(e["root_cause"] for e in found if e["id"] in resolution.causes_named),
        false=ids(reported("false")),
        pending=ids(reported("pending")),
        unlisted=len(resolution.unlisted),
        neutral={
            reason: ids(e for e in neutral if e["neutral_reason"] == reason)
            for reason in NEUTRAL_REASONS
        },
        in_test_results=ids(e for e in found if e["in_test_results"]),
    )


@dataclass
class _Sum:
    """Counts summed over Review Items, each already a mean over its reviews."""

    items: int = 0
    listed: int = 0
    listed_entries: int = 0
    listed_in_test_results: int = 0
    found: Fraction = Fraction(0)
    entries_found: Fraction = Fraction(0)
    false: Fraction = Fraction(0)
    pending: Fraction = Fraction(0)
    in_test_results: Fraction = Fraction(0)
    neutral: Counter = field(default_factory=Counter)
    causes: dict[str, list[Fraction]] = field(default_factory=lambda: defaultdict(list))
    """For each root cause, the share of reviews that name it in each item that has it."""

    def add(self, defects: DefectList, reviews: Sequence[ReviewCounts]) -> None:
        def mean(count) -> Fraction:
            return Fraction(sum(count(review) for review in reviews), len(reviews))

        confirmed = defects.active("confirmed")
        self.items += 1
        self.listed += _listed_defects(defects)
        self.listed_entries += len(confirmed)
        self.listed_in_test_results += sum(entry["in_test_results"] for entry in confirmed)
        self.found += mean(lambda r: r.defects_found)
        self.entries_found += mean(lambda r: len(r.found))
        self.false += mean(lambda r: len(r.false))
        self.pending += mean(lambda r: len(r.pending) + r.unlisted)
        self.in_test_results += mean(lambda r: len(r.in_test_results))
        for reason in NEUTRAL_REASONS:
            self.neutral[reason] += mean(lambda r, reason=reason: len(r.neutral[reason]))
        for cause in {entry["root_cause"] for entry in confirmed}:
            self.causes[cause].append(mean(lambda r, cause=cause: cause in r.causes_named))

    @property
    def causes_named(self) -> Fraction:
        return sum((sum(shares) / len(shares) for shares in self.causes.values()), Fraction(0))

    @property
    def recall(self) -> Fraction | None:
        return _share(self.found + self.causes_named, self.listed + len(self.causes))

    @property
    def precision(self) -> Fraction | None:
        return _share(self.entries_found, self.entries_found + self.false)

    def f_score(self, precision_weight: int = 1) -> Fraction | None:
        """The weighted harmonic mean of recall and precision; None when nothing is listed."""
        if self.recall is None:
            return None
        if not self.entries_found:
            return Fraction(0)
        weights = 1 + precision_weight
        return weights / (precision_weight / self.precision + 1 / self.recall)

    def to_dict(self) -> dict:
        neutral = sum(self.neutral.values(), Fraction(0))
        return {
            "review_f1": _number(self.f_score()),
            "review_f0_5": _number(self.f_score(precision_weight=4)),
            "recall": _number(self.recall),
            "precision": _number(self.precision),
            "neutral_share": _number(_share(neutral, self.entries_found + self.false + neutral)),
            "neutral": {reason: float(self.neutral[reason]) for reason in NEUTRAL_REASONS},
            "items": self.items,
            "listed_defects": self.listed,
            "defects_found": float(self.found),
            "listed_entries": self.listed_entries,
            "entries_found": float(self.entries_found),
            "listed_root_causes": len(self.causes),
            "root_causes_named": float(self.causes_named),
            "false_claims": float(self.false),
            "defect_recall": _number(_share(self.found, self.listed)),
            "root_cause_recall": _number(_share(self.causes_named, len(self.causes))),
        }


def _share(part: Fraction, whole: Fraction | int) -> Fraction | None:
    return Fraction(part) / whole if whole else None


def _number(value: Fraction | None) -> float | None:
    return None if value is None else float(value)


def _rate(part: int, whole: int) -> float | None:
    return part / whole if whole else None


def judge_health(judged: Iterable[tuple[Review, Resolution, DefectList]]) -> dict:
    """How often the two judges differed, and how often the two directions contradict.

    Each rate is over the cases that could have gone wrong: an entry that stands for a review's
    own claim is not among them. Findings on which both judges stated separate claims are
    counted apart, since nothing tells whether those claims are the same. Disputes about
    root causes are apart too, over the Findings whose entries they agreed on.
    """
    totals: Counter = Counter()
    for review, resolution, defects in judged:
        uncompared = resolution.uncompared_findings
        own = {entry_id for entries in resolution.opened.values() for entry_id in entries}
        totals["disputed_defects"] += len(resolution.disputed_defects)
        totals["defects"] += len(defects.listed.keys() - own) if review.findings else 0
        totals["disputed_findings"] += len(resolution.disputed_findings)
        totals["uncompared_findings"] += len(uncompared)
        totals["findings"] += len(review.findings) - len(uncompared)
        totals["disputed_causes"] += len(resolution.disputed_causes)
        totals["causes"] += resolution.compared_causes
        totals["conflicts"] += len(resolution.conflicts)
        totals["agreed"] += resolution.compared

    def part(name: str, count: str, whole: str) -> dict:
        rate = _rate(totals[count], totals[whole])
        return {name: totals[count], "compared": totals[whole], "rate": rate}

    return {
        "defect_to_findings": part("disputed", "disputed_defects", "defects"),
        "finding_to_list": {
            **part("disputed", "disputed_findings", "findings"),
            "uncompared": totals["uncompared_findings"],
        },
        "root_causes_named": part("disputed", "disputed_causes", "causes"),
        "direction_conflicts": part("conflicts", "conflicts", "agreed"),
    }


def review_f1(
    items: Mapping[str, ReviewItem],
    lists: Mapping[str, DefectList],
    reviews: Sequence[tuple[Review, Resolution | Incomplete | None]],
    family: str,
    set_size: int | None = None,
    final: bool = False,
) -> dict:
    """One candidate's score over the scored *items*, or why there is none; *set_size* is how
    many the Review Set must have, and *final* whether the Defect Lists are locked.

    A final score names its unruled claims differently: none of them can be ruled on any more,
    so they neither make it provisional nor may read as still open.

    *reviews* are of one candidate at one budget. An outcome is None when the review's item
    has no Defect List. Practice items and their reviews are left out.
    """
    scored = [item for item in items.values() if item.scored]
    by_item: dict[str, list] = defaultdict(list)
    for review, outcome in reviews:
        by_item[review.item].append((review, outcome))

    prompts = _all_given((r for item in scored for r, _ in by_item[item.id]), PROMPT)
    problems = {
        "no_scored_items": [] if scored else ["none"],
        "wrong_review_set_size": []
        if set_size in (None, len(scored))
        else [f"{len(scored)} instead of {set_size}"],
        "items_without_defect_list": [item.id for item in scored if item.id not in lists],
        "entries_without_affected_cards": [
            f"{item.id}: {', '.join(lacking)}"
            for item in scored
            if item.id in lists and (lacking := lists[item.id].without_affected_cards())
        ],
        "items_without_review": [item.id for item in scored if not by_item[item.id]],
        "items_with_several_workspaces": [
            item.id
            for item in scored
            if len(_all_given((r for r, _ in by_item[item.id]), WORKSPACE)) > 1
        ],
        "several_prompts": prompts if len(prompts) > 1 else [],
        "reviews_not_fully_judged": [
            f"{review.run_id}: {stuck}" if (stuck := _stuck(review, outcome)) else review.run_id
            for item in scored
            for review, outcome in by_item[item.id]
            if review.problem or isinstance(outcome, Incomplete)
        ],
        "reviews_without_digest": [
            f"{review.run_id}: {name}"
            for item in scored
            for review, _ in by_item[item.id]
            for name in (WORKSPACE, PROMPT)
            if _given(review, name) is None
        ],
    }
    if not any(problems.values()) and not any(
        lists[item.id].active("confirmed") for item in scored
    ):
        problems["no_listed_defects"] = [item.id for item in scored]
    problems = {reason: names for reason, names in problems.items() if names}
    if problems:
        return {"available": False, "reason": next(iter(problems)), "problems": problems}

    total, own, other = _Sum(), _Sum(), _Sum()
    judged = []
    for item in scored:
        defects = lists[item.id]
        counts = [
            review_counts(review.findings, outcome, defects) for review, outcome in by_item[item.id]
        ]
        total.add(defects, counts)
        (own if item.implementer_family == family else other).add(defects, counts)
        judged += [(review, outcome, defects) for review, outcome in by_item[item.id]]
    repeats = {item.id: len(by_item[item.id]) for item in scored}
    known = family != UNKNOWN_FAMILY
    return {
        "available": True,
        **total.to_dict(),
        "final": final,
        "provisional": total.pending > 0 and not final,
        "claims_never_ruled_on" if final else "pending_claims": float(total.pending),
        "in_test_results": {
            "listed_entries": total.listed_in_test_results,
            "entries_found": float(total.in_test_results),
        },
        "implementations": {
            "own_family": own.to_dict() if known else None,
            "other_family": other.to_dict() if known else None,
        },
        "reviews": sum(repeats.values()),
        "reviews_per_item": repeats,
        "uneven_repeats": len(set(repeats.values())) > 1,
        "judging": judge_health(judged),
    }


def _given(review: Review, name: str) -> str | None:
    """The digest the record holds under *name*; None for anything that is no digest."""
    value = review.record.run_metadata["benchmark_input"].get(name)
    return value if isinstance(value, str) and DIGEST.fullmatch(value) else None


def _all_given(reviews: Iterable[Review], name: str) -> list[str]:
    """The different digests the reviews were given. A candidate has one prompt for every
    Review Item: only its own findings path is filled in beside the baseline's cards."""
    return sorted({value for review in reviews if (value := _given(review, name)) is not None})


def _model(review: Review) -> str | None:
    environment = review.record.run_metadata["candidate_definition"]["runtime"].get("environment")
    return environment.get("CONSTRUCT_MODEL") or None if isinstance(environment, dict) else None


def _candidate(review: Review) -> dict:
    model = _model(review)
    return {
        "construct": review.record.run_metadata["candidate_definition"].get("name"),
        "model": model,
        "family": model_family(model),
    }


def _load(layout: Layout) -> tuple[dict[str, ReviewItem], dict[str, DefectList]]:
    """Every Review Item and the Defect Lists present, each about the item it is kept for."""

    def read(reader, path: Path, item_id: str):
        try:
            return reader(path, item_id)
        except KarnError as error:
            raise KarnError(f"{path}: {error}") from None

    items = {i: read(read_placed_item, layout.item(i), i) for i in layout.item_ids()}
    present = [i for i in items if layout.defects(i).exists()]
    return items, {i: read(read_item_defects, layout.defects(i), i) for i in present}


def _refuse_unmatched(prefixes, names: Iterable[str]) -> None:
    names = list(names)
    for prefix in prefixes:
        if not any(name.startswith(prefix) for name in names):
            raise KarnError("review_selection_matched_nothing:" + prefix)


def score_reviews(
    results_repo: Path, tier: str, *, candidates=(), runs=(), each: bool = False
) -> list[dict]:
    """One row per candidate and budget with a recorded review, after its reviews' own rows
    when *each* is set. Runs left out are named in their candidate's row, with the reason."""
    final = lists_locked(tier)
    layout = Layout(results_repo)
    items, lists = _load(layout)
    version = judging_version(read_judges(layout.judges))
    reviews, left_out = scan_reviews(results_repo, runs=runs, candidates=candidates)
    _refuse_unmatched(runs, [row.run_id for row in [*reviews, *left_out]])
    _refuse_unmatched(candidates, [row.candidate_hash for row in [*reviews, *left_out]])

    groups: dict[tuple, list] = defaultdict(list)
    dropped: dict[tuple, dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
    for row in left_out:
        dropped[row.candidate_hash, row.budget_seconds][row.reason].append(row.run_id)
    for review in reviews:
        budget = review.record.manifest["budget_seconds"]
        if review.item not in items:
            gone = dropped[review.candidate_hash, budget]["item_not_in_results_repo"]
            gone.append(review.run_id)
            continue
        defects = lists.get(review.item)
        outcome = defects and resolve(review.findings, defects, review.judgments, version, tier)
        groups[review.candidate_hash, budget].append((review, outcome))

    scored = [item_id for item_id, item in items.items() if item.scored]
    comparable = {
        "defect_lists_digest": digest(
            canonical({i: lists[i].version if i in lists else None for i in scored})
        ),
        "judging_version": version,
        "tier": tier,
    }
    rows = []
    for key in sorted(groups.keys() | dropped.keys()):
        candidate_hash, budget = key
        group = groups.get(key, [])
        about = {"candidate_hash": candidate_hash, "budget_seconds": budget}
        about.update(_candidate(group[0][0]) if group else {})
        if each:
            rows += [_review_row(review, outcome, items, lists, about) for review, outcome in group]
        staged = {i: _all_given((r for r, _ in group if r.item == i), WORKSPACE) for i in scored}
        prompts = _all_given((r for r, _ in group if r.item in scored), PROMPT)
        rows.append(
            {
                "kind": "score",
                **about,
                **review_f1(
                    items, lists, group, about.get("family", UNKNOWN_FAMILY), REVIEW_SET_SIZE, final
                ),
                "comparable": {
                    **comparable,
                    "workspaces_digest": digest(canonical(staged)),
                    "prompt_digest": prompts[0] if len(prompts) == 1 else None,
                },
                "left_out": {reason: sorted(ids) for reason, ids in sorted(dropped[key].items())},
            }
        )
    return rows


def _stuck(review: Review, outcome: Resolution | Incomplete | None) -> str | None:
    """Why judging the review once more would not complete it."""
    if review.problem or not isinstance(outcome, Incomplete) or not outcome.full:
        return review.problem
    return "too many entries for finding " + ", ".join(map(str, outcome.full))


def _review_row(
    review: Review,
    outcome: Resolution | Incomplete | None,
    items: Mapping[str, ReviewItem],
    lists: Mapping[str, DefectList],
    about: dict,
) -> dict:
    row = {
        "kind": "review",
        **about,
        "run_id": review.run_id,
        "item": review.item,
        "role": items[review.item].role,
    }
    if outcome is None:
        return {**row, "available": False, "reason": "item_without_defect_list"}
    if review.problem or isinstance(outcome, Incomplete):
        missing = len(outcome.missing) if isinstance(outcome, Incomplete) else 0
        row.update(available=False, reason="not_fully_judged", missing_answers=missing)
        stuck = _stuck(review, outcome)
        return {**row, "problem": stuck} if stuck else row
    defects = lists[review.item]
    return {
        **row,
        "available": True,
        "defect_list_version": defects.version,
        **review_counts(review.findings, outcome, defects).to_dict(),
    }
