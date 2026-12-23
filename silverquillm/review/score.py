"""Review Counts and the Net Review Score, derived when read and never stored.

    Net Review Score = (Defects Found - False Claims) / listed defects

One review has counts only. The score is a candidate's over the whole Review Set: each scored
Review Item's counts are averaged over the candidate's reviews of it, then summed. Whatever
keeps an item from being counted makes the score unavailable, with the reason: a number over
part of the Review Set would read like one over all of it.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path

from silverquillm.karn.definition import KarnError, canonical, digest

from .defects import NEUTRAL_REASONS, DefectList, read_defects
from .items import ReviewItem, read_item
from .judging import Review, scan_reviews
from .judgments import read_judges
from .layout import Layout
from .prompts import judging_version
from .resolution import Incomplete, Resolution, resolve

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
class ReviewCounts:
    """What one review came to. Every id is a distinct Defect List entry."""

    found: tuple[str, ...]
    missed: tuple[str, ...]
    false: tuple[str, ...]
    pending: tuple[str, ...]
    unlisted: int
    """Pending claims no entry can be opened for, because release locked the list."""
    neutral: Mapping[str, tuple[str, ...]]
    in_test_results: tuple[str, ...]
    """The found defects that the test results shown to the reviewer already expose."""

    def to_dict(self) -> dict:
        return {
            "defects_found": list(self.found),
            "defects_missed": list(self.missed),
            "false_claims": list(self.false),
            "pending_claims": list(self.pending),
            "pending_claims_unlisted": self.unlisted,
            "neutral": {reason: list(entries) for reason, entries in self.neutral.items()},
            "found_in_test_results": list(self.in_test_results),
        }


def review_counts(resolution: Resolution, defects: DefectList) -> ReviewCounts:
    def reported(status: str) -> list[dict]:
        return [entry for entry in defects.active(status) if entry["id"] in resolution.reported]

    def ids(entries: Iterable[dict]) -> tuple[str, ...]:
        return tuple(entry["id"] for entry in entries)

    found, neutral = reported("confirmed"), reported("neutral")
    return ReviewCounts(
        found=ids(found),
        missed=ids(e for e in defects.active("confirmed") if e["id"] not in resolution.reported),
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
    listed_in_test_results: int = 0
    found: Fraction = Fraction(0)
    false: Fraction = Fraction(0)
    pending: Fraction = Fraction(0)
    in_test_results: Fraction = Fraction(0)
    neutral: Counter = field(default_factory=Counter)

    def add(self, defects: DefectList, reviews: Sequence[ReviewCounts]) -> None:
        def mean(count) -> Fraction:
            return Fraction(sum(count(review) for review in reviews), len(reviews))

        confirmed = defects.active("confirmed")
        self.items += 1
        self.listed += len(confirmed)
        self.listed_in_test_results += sum(entry["in_test_results"] for entry in confirmed)
        self.found += mean(lambda r: len(r.found))
        self.false += mean(lambda r: len(r.false))
        self.pending += mean(lambda r: len(r.pending) + r.unlisted)
        self.in_test_results += mean(lambda r: len(r.in_test_results))
        for reason in NEUTRAL_REASONS:
            self.neutral[reason] += mean(lambda r, reason=reason: len(r.neutral[reason]))

    @property
    def score(self) -> float | None:
        return float((self.found - self.false) / self.listed) if self.listed else None

    def to_dict(self) -> dict:
        claimed = self.found + self.false
        return {
            "score": self.score,
            "items": self.items,
            "listed_defects": self.listed,
            "defects_found": float(self.found),
            "false_claims": float(self.false),
            "recall": float(self.found / self.listed) if self.listed else None,
            "precision": float(self.found / claimed) if claimed else None,
        }


def _rate(part: int, whole: int) -> float | None:
    return part / whole if whole else None


def judge_health(judged: Iterable[tuple[Review, Resolution, DefectList]]) -> dict:
    """How often the two judges differed, and how often the two directions contradict."""
    totals: Counter = Counter()
    for review, resolution, defects in judged:
        totals["defects"] += len(defects.active()) if review.findings else 0
        totals["disputed_defects"] += len(resolution.disputed_defects)
        totals["findings"] += len(review.findings)
        totals["disputed_findings"] += len(resolution.disputed_findings)
        totals["conflicts"] += len(resolution.conflicts)
        totals["compared"] += resolution.compared
    return {
        kind: {name: totals[part], of: totals[whole], "rate": _rate(totals[part], totals[whole])}
        for kind, name, part, of, whole in (
            ("defect_to_findings", "disputed", "disputed_defects", "asked", "defects"),
            ("finding_to_list", "disputed", "disputed_findings", "asked", "findings"),
            ("direction_conflicts", "conflicts", "conflicts", "compared", "compared"),
        )
    }


def net_review_score(
    items: Mapping[str, ReviewItem],
    lists: Mapping[str, DefectList],
    reviews: Sequence[tuple[Review, Resolution | Incomplete | None]],
    family: str,
) -> dict:
    """One candidate's score over the scored *items*, or why there is none.

    *reviews* are of one candidate at one budget. An outcome is None when the review's item
    has no Defect List. Practice items and their reviews are left out.
    """
    scored = [item for item in items.values() if item.scored]
    by_item: dict[str, list] = defaultdict(list)
    for review, outcome in reviews:
        by_item[review.item].append((review, outcome))

    prompts = _prompts(review for item in scored for review, _ in by_item[item.id])
    problems = {
        "no_scored_items": [] if scored else ["none"],
        "items_without_defect_list": [item.id for item in scored if item.id not in lists],
        "items_without_review": [item.id for item in scored if not by_item[item.id]],
        "items_with_several_workspaces": [
            item.id for item in scored if len({_workspace(r) for r, _ in by_item[item.id]}) > 1
        ],
        "several_prompts": prompts if len(prompts) > 1 else [],
        "reviews_not_fully_judged": [
            review.run_id
            for item in scored
            for review, outcome in by_item[item.id]
            if isinstance(outcome, Incomplete)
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
        counts = [review_counts(outcome, defects) for _, outcome in by_item[item.id]]
        total.add(defects, counts)
        (own if item.implementer_family == family else other).add(defects, counts)
        judged += [(review, outcome, defects) for review, outcome in by_item[item.id]]
    repeats = {item.id: len(by_item[item.id]) for item in scored}
    known = family != UNKNOWN_FAMILY
    return {
        "available": True,
        **total.to_dict(),
        "pending_claims": float(total.pending),
        "provisional": total.pending > 0,
        "neutral": {reason: float(count) for reason, count in total.neutral.items()},
        "in_test_results": {
            "listed_defects": total.listed_in_test_results,
            "defects_found": float(total.in_test_results),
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


def _workspace(review: Review) -> str:
    return str(review.record.run_metadata["benchmark_input"].get("workspace_digest"))


def _prompts(reviews: Iterable[Review]) -> list[str]:
    """The digests of the prompts the reviews were given. One candidate has one prompt for
    every Review Item: only its own findings path is filled in beside the baseline's cards."""
    given = (review.record.run_metadata["benchmark_input"] for review in reviews)
    return sorted({str(each.get("prompt_digest")) for each in given})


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
    items = {item_id: read_item(layout.item(item_id)) for item_id in layout.item_ids()}
    present = [item_id for item_id in items if layout.defects(item_id).exists()]
    return items, {item_id: read_defects(layout.defects(item_id)) for item_id in present}


def _in_order(key: tuple[str, object]) -> tuple:
    # The manifest of a run left out was not validated, so its budget may be anything.
    candidate_hash, budget = key
    return candidate_hash, budget if type(budget) is int else -1, str(budget)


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
    for key in sorted(groups.keys() | dropped.keys(), key=_in_order):
        candidate_hash, budget = key
        group = groups.get(key, [])
        about = {"candidate_hash": candidate_hash, "budget_seconds": budget}
        about.update(_candidate(group[0][0]) if group else {})
        if each:
            rows += [_review_row(review, outcome, items, lists, about) for review, outcome in group]
        staged = {i: sorted({_workspace(r) for r, _ in group if r.item == i}) for i in scored}
        prompts = _prompts(review for review, _ in group if review.item in scored)
        rows.append(
            {
                "kind": "score",
                **about,
                **net_review_score(items, lists, group, about.get("family", UNKNOWN_FAMILY)),
                "comparable": {
                    **comparable,
                    "workspaces_digest": digest(canonical(staged)),
                    "prompt_digest": prompts[0] if len(prompts) == 1 else None,
                },
                "left_out": {reason: sorted(ids) for reason, ids in sorted(dropped[key].items())},
            }
        )
    return rows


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
    if isinstance(outcome, Incomplete):
        missing = len(outcome.missing)
        return {**row, "available": False, "reason": "not_fully_judged", "missing_answers": missing}
    defects = lists[review.item]
    return {
        **row,
        "available": True,
        "defect_list_version": defects.version,
        **review_counts(outcome, defects).to_dict(),
    }
