"""Review Counts and Review F1, on invented reviews."""

from __future__ import annotations

import copy
import json

import pytest
from click.testing import CliRunner

from silverquillm.cli import main
from silverquillm.karn.definition import KarnError, canonical, digest
from silverquillm.karn.exclusions import exclude
from silverquillm.karn.records import KarnIdentity, write_record
from silverquillm.review import score as score_module
from silverquillm.review.defects import DefectList
from silverquillm.review.items import ReviewItem, RunSource, write_item
from silverquillm.review.judging import Review, select_reviews
from silverquillm.review.resolution import Incomplete, Question, Resolution
from silverquillm.review.score import (
    judge_health,
    model_family,
    review_counts,
    review_f1,
    score_reviews,
)

from .review_fixtures import as_review
from .test_monitor import DEFINITION, IDENTITY, valid_record
from .test_review_judging import Repo, TokenJudges, entry, finding, merge, saying


def sha(text: str) -> str:
    return digest(text.encode())


class Record:
    def __init__(self, workspace, prompt):
        given = {"workspace_digest": sha(workspace), "prompt_digest": sha(prompt)}
        self.run_metadata = {"benchmark_input": given}


def item(item_id: str, family: str = "claude") -> ReviewItem:
    role = "scored" if item_id[0] == "r" else "practice"
    return ReviewItem(item_id, role, RunSource("c" * 64, "source-" + item_id), family)


def reported(
    item_id: str, *entries: str, run="run", workspace="w", prompt="p", unlisted=(), roots=(),
    cards=("Paper Golem",), **more
):  # fmt: skip
    """A review of *entries*, in one Finding about *cards*, that names the root cause of those
    in *roots*."""
    findings = [{**finding("a"), "cards": list(cards)}]
    review = Review(run, "h", item_id, findings, record=Record(workspace, prompt))
    names = {entry_id: (0,) for entry_id in entries}
    named = {entry_id: (0,) for entry_id in roots}
    return review, Resolution(names, named, unlisted=tuple(unlisted), **more)


def example():
    """Two defective items and a clean one: three listed defects, of the root causes c01, in
    both items, and c02."""
    items = {i.id: i for i in (item("r01"), item("r02", "gpt"), item("r03", "gpt"), item("p01"))}
    lists = {
        "r01": DefectList("r01", [
            entry("d01", "a"),
            entry("d02", "b", in_test_results=True),
            entry("d03", "c", "false"),
        ]),
        "r02": DefectList("r02", [entry("d01", "a"), entry("d02", "b", "neutral")]),
        "r03": DefectList("r03", [entry("d01", "a", "false")]),
        "p01": DefectList("p01", [entry("d01", "a", "false")]),
    }  # fmt: skip
    return items, lists


def test_a_hand_worked_score():
    items, lists = example()
    reviews = [
        # r01, two reviews: 2 found, 0 false; then 1 found, 1 false. Means 1.5 and 0.5.
        # Both name c01 and one names c02: shares 1 and 1/2.
        reported("r01", "d01", "d02", roots=("d01", "d02")),
        reported("r01", "d01", "d03", roots=("d01",)),
        # r02, two reviews: 1 found; then none, with a neutral report. Mean 0.5, c01 unnamed.
        reported("r02", "d01"),
        reported("r02", "d02"),
        # r03 is clean: one false claim, then silence. Mean 0.5 false.
        reported("r03", "d01"),
        reported("r03"),
        # Practice: never counted.
        reported("p01", "d01"),
    ]
    row = review_f1(items, lists, reviews, "claude")
    assert row["available"] is True
    assert (row["defects_found"], row["false_claims"], row["listed_defects"]) == (2.0, 1.0, 3)
    # c01 is (1 + 0) / 2 and c02 is 1/2.
    assert (row["root_causes_named"], row["listed_root_causes"]) == (1.0, 2)
    assert row["recall"] == pytest.approx((2 + 1) / (3 + 2))
    assert row["precision"] == pytest.approx(2 / (2 + 1))
    assert row["review_f1"] == pytest.approx(2 / (5 / 3 + 3 / 2))
    assert row["review_f0_5"] == pytest.approx(5 / (5 / 3 + 4 * 3 / 2))
    assert row["neutral_share"] == pytest.approx(0.5 / (2 + 1 + 0.5))
    assert row["defect_recall"] == pytest.approx(2 / 3)
    assert row["root_cause_recall"] == 0.5
    assert row["neutral"] == {"inherited": 0.5, "out_of_scope": 0.0}
    assert row["in_test_results"] == {"listed_entries": 1, "entries_found": 0.5}
    assert (row["items"], row["reviews"], row["uneven_repeats"]) == (3, 6, False)
    assert (row["pending_claims"], row["provisional"]) == (0.0, False)
    # Own family: r01, recall (1.5 + 1.5) / (2 + 2) and precision 1.5 / 2. The other: r02 and
    # r03, recall 0.5 / 2 and precision 0.5 / 1.
    own, other = (row["implementations"][name] for name in ("own_family", "other_family"))
    assert (own["review_f1"], own["listed_defects"], own["listed_root_causes"]) == (0.75, 2, 2)
    assert (other["recall"], other["precision"]) == (0.25, 0.5)
    assert (other["items"], other["listed_root_causes"]) == (2, 1)
    assert other["review_f1"] == pytest.approx(1 / 3)
    # The neutral report was on r02, and each share comes with the counts behind it.
    assert (own["neutral"], own["neutral_share"]) == ({"inherited": 0.0, "out_of_scope": 0.0}, 0.0)
    assert (other["neutral"], other["neutral_share"]) == (row["neutral"], 1 / 3)


@pytest.mark.parametrize(
    ("each", "roots", "score", "precision"),
    [
        ({"r01": (), "r02": (), "r03": ()}, (), 0.0, None),
        ({"r01": ("d01", "d02"), "r02": ("d01",), "r03": ()}, ("d01", "d02"), 1.0, 1.0),
        # Every misbehaviour and no root cause.
        ({"r01": ("d01", "d02"), "r02": ("d01",), "r03": ()}, (), 3 / 4, 1.0),
        # Nothing found, and every known false claim made: no worse than silence.
        ({"r01": ("d03",), "r02": (), "r03": ("d01",)}, (), 0.0, 0.0),
    ],
    ids=["silent", "perfect", "symptoms-only", "only-false"],
)
def test_the_scale_has_0_without_a_right_claim_and_perfection_at_1(each, roots, score, precision):
    items, lists = example()
    reviews = [
        reported(item_id, *entries, roots=[e for e in entries if e in roots])
        for item_id, entries in each.items()
    ]
    row = review_f1(items, lists, reviews, "gpt")
    assert row["review_f1"] == pytest.approx(score)
    assert row["precision"] == precision


# Root causes


def sharing(*item_ids: str):
    """Items of alternating families that each list one defect, all of one root cause."""
    items = {i: item(i, ("claude", "gpt")[n % 2]) for n, i in enumerate(item_ids)}
    return items, {i: DefectList(i, [entry("d01", "a", root_cause="c07")]) for i in item_ids}


@pytest.mark.parametrize("repeats", [(1, 1), (5, 5), (4, 1), (1, 3)])
@pytest.mark.parametrize(("naming", "recall"), [(("r01", "r02"), 1.0), (("r01",), 5 / 6)])
def test_the_specs_two_worked_results(naming, recall, repeats):
    items, lists = sharing("r01", "r02")
    reviews = [
        reported(item_id, "d01", roots=("d01",) if item_id in naming else ())
        for item_id, count in zip(("r01", "r02"), repeats, strict=True)
        for _ in range(count)
    ]
    row = review_f1(items, lists, reviews, "claude")
    assert (row["listed_defects"], row["listed_root_causes"]) == (2, 1)
    assert row["recall"] == pytest.approx(recall)


def test_a_root_cause_is_averaged_over_items_whatever_their_repeats():
    items, lists = sharing("r01", "r02", "r03")
    named, unnamed = {"roots": ("d01",)}, {}
    ways = {"r01": [named, unnamed, unnamed], "r02": [named], "r03": [named, unnamed]}
    reviews = [reported(i, "d01", **way) for i, each in ways.items() for way in each]
    row = review_f1(items, lists, reviews, "claude")
    # Shares 1/3, 1 and 1/2, so 11/18; pooled over the six reviews it would be 1/2.
    assert row["root_causes_named"] == pytest.approx(11 / 18)
    assert row["root_cause_recall"] == pytest.approx(11 / 18)
    assert row["recall"] == pytest.approx((3 + 11 / 18) / 4)
    # Within each family the cause is averaged over that family's items alone.
    own, other = (row["implementations"][name] for name in ("own_family", "other_family"))
    assert own["root_causes_named"] == pytest.approx((1 / 3 + 1 / 2) / 2)
    assert own["recall"] == pytest.approx((2 + 5 / 12) / 3)
    assert (other["root_causes_named"], other["listed_root_causes"], other["recall"]) == (
        1.0,
        1,
        1.0,
    )


# Affected cards

GOLEM, MOTH, SAGE = "Paper Golem", "Ink Moth", "Folded Sage // Crease"


def affecting(*cards: str, **more) -> DefectList:
    return DefectList("r01", [entry("d01", "a", affected_cards=sorted(cards), **more)])


def saying_cards(*each) -> list[dict]:
    return [{**finding("a"), "cards": list(cards)} for cards in each]


@pytest.mark.parametrize(
    ("cards", "roots", "found", "recall", "score"),
    [
        ((MOTH,), ("d01",), 3, 1.0, 1.0),
        ((GOLEM, MOTH, SAGE), (), 3, 3 / 4, 6 / 7),
        ((GOLEM, MOTH, "Quill"), (), 2, 2 / 4, 2 / 3),
        ((GOLEM,), (), 1, 1 / 4, 2 / 5),
        (("Quill",), (), 1, 1 / 4, 2 / 5),
    ],
    ids=["names-the-cause", "names-every-card", "names-two", "names-one", "names-another-card"],
)
def test_the_specs_example_of_one_cause_affecting_three_cards(cards, roots, found, recall, score):
    items, lists = {"r01": item("r01")}, {"r01": affecting(GOLEM, MOTH, SAGE)}
    review = reported("r01", "d01", cards=cards, roots=roots)
    row = review_f1(items, lists, [review], "claude")
    assert (row["listed_defects"], row["defects_found"]) == (3, found)
    assert (row["listed_entries"], row["entries_found"], row["listed_root_causes"]) == (1, 1.0, 1)
    assert row["defect_recall"] == pytest.approx(found / 3)
    assert (row["recall"], row["precision"]) == (pytest.approx(recall), 1.0)
    assert row["review_f1"] == pytest.approx(score)


def test_a_false_claim_weighs_as_much_as_a_right_one_about_many_cards():
    entries = [*affecting(GOLEM, MOTH, SAGE).entries, entry("d02", "b", "false")]
    items, lists = {"r01": item("r01")}, {"r01": DefectList("r01", entries)}
    row = review_f1(items, lists, [reported("r01", "d01", "d02", roots=("d01",))], "claude")
    assert (row["recall"], row["precision"]) == (1.0, 0.5)
    assert row["review_f1"] == pytest.approx(2 / 3)
    assert row["review_f0_5"] == pytest.approx(5 / 9)


@pytest.mark.parametrize(
    "name",
    [SAGE, "Folded Sage", "Crease", "folded sage//crease", " CREASE  // Folded  Sage "],
)
def test_a_card_is_found_under_any_of_its_faces(name):
    defects = affecting(GOLEM, SAGE)
    counts = review_counts(saying_cards([name]), Resolution({"d01": (0,)}), defects)
    assert counts.found[0].cards == (SAGE,)


def test_an_apostrophe_may_be_typed_either_way():
    defects = affecting(GOLEM, "Scribe's Folly")
    said = saying_cards(["Scribe\N{RIGHT SINGLE QUOTATION MARK}s Folly"])
    assert review_counts(said, Resolution({"d01": (0,)}), defects).found[0].cards == (
        "Scribe's Folly",
    )


@pytest.mark.parametrize(
    ("names", "found"),
    [
        ([f"{MOTH} // {GOLEM} // Quill"], ()),
        ([f"{MOTH} // {GOLEM}"], ()),
        (["Crease // Quill"], ()),
        ([f"{SAGE} // Quill"], ()),
        ([MOTH, GOLEM, "Quill"], (MOTH, GOLEM, "Quill")),
        ([SAGE], (SAGE,)),
        ([SAGE, "Crease"], (SAGE,)),
    ],
)
def test_one_name_never_means_several_cards(names, found):
    defects = affecting(GOLEM, MOTH, SAGE, "Quill")
    counts = review_counts(saying_cards(names), Resolution({"d01": (0,)}), defects)
    assert (counts.found[0].cards, counts.defects_found) == (found, len(found) or 1)


def apart_from_neutral(row: dict) -> dict:
    return {
        name: apart_from_neutral(value) if isinstance(value, dict) else value
        for name, value in row.items()
        if name not in ("neutral", "neutral_share")
    }


def test_a_regression_that_affects_no_card_neither_earns_nor_costs():
    regression = entry("d02", "b", "neutral", neutral_reason="out_of_scope")
    items = {"r01": item("r01")}
    lists = {"r01": DefectList("r01", [entry("d01", "a"), regression])}
    silent, reporting = (
        review_f1(items, lists, [reported("r01", *found, roots=found)], "claude")
        for found in (("d01",), ("d01", "d02"))
    )
    assert reporting["neutral"]["out_of_scope"] == 1.0
    assert (silent["neutral_share"], reporting["neutral_share"]) == (0.0, 0.5)
    assert apart_from_neutral(reporting) == apart_from_neutral(silent)
    assert (silent["review_f1"], silent["precision"], silent["listed_defects"]) == (1.0, 1.0, 1)


def test_findings_of_one_entry_add_their_cards_and_never_count_one_twice():
    defects = affecting(GOLEM, MOTH, SAGE)
    findings = saying_cards([GOLEM], ["Quill"], [GOLEM, MOTH], [SAGE])
    # The last Finding reports something else, so the card it names is not found by it.
    counts = review_counts(findings, Resolution({"d01": (0, 1, 2)}), defects)
    assert (counts.found[0].cards, counts.defects_found) == ((MOTH, GOLEM), 2)


def test_only_affected_cards_of_confirmed_entries_count():
    defects = DefectList("r01", [
        entry("d01", "a", affected_cards=[MOTH, GOLEM]),
        entry("d02", "b", affected_cards=[SAGE]),
        entry("d03", "c", "neutral"),
        entry("d04", "d", "false"),
        entry("d05", "a", "merged", into=["d01"], names_root_cause=False),
    ])  # fmt: skip
    resolution = Resolution({e: (0,) for e in ("d01", "d03", "d04")})
    counts = review_counts(saying_cards([GOLEM, SAGE]), resolution, defects)
    assert (counts.defects_found, counts.listed_defects) == (1, 3)
    assert (counts.missed, counts.false) == (("d02",), ("d04",))


def test_defects_found_are_averaged_over_reviews_and_not_pooled():
    items, lists = {"r01": item("r01")}, {"r01": affecting(GOLEM, MOTH, SAGE)}
    reviews = [reported("r01", "d01", cards=(card,)) for card in (GOLEM, MOTH)]
    assert review_f1(items, lists, reviews, "claude")["defects_found"] == 1.0


def test_no_score_is_derived_while_an_entry_does_not_say_which_cards_it_affects():
    items, lists = example()
    lists["p01"] = DefectList("p01", [entry("d01", "a")])
    for item_id in ("r01", "p01"):
        del lists[item_id].entries[0]["affected_cards"]
    reviews = [reported("r01", "d01"), reported("r02"), reported("r03")]
    reason = "entries_without_affected_cards"
    row = review_f1(items, lists, reviews, "claude")
    assert row == {"available": False, "reason": reason, "problems": {reason: ["r01: d01"]}}


def test_counts_of_a_review_say_nothing_of_defects_while_an_entry_lacks_its_cards():
    defects = affecting(GOLEM)
    defects = DefectList("r01", [*defects.entries, entry("d02", "b")])
    del defects.entries[1]["affected_cards"]
    for reports in (("d01",), ("d01", "d02")):
        row = review_counts(
            saying_cards([GOLEM]), Resolution({e: (0,) for e in reports}), defects
        ).to_dict()
        assert (row["defects_found"], row["listed_defects"]) == (None, None)
        assert list(row["entries_found"]) == list(reports)
    assert row["entries_found"]["d02"] == {"defects": None, "of": None, "cards": []}


def test_only_the_cause_of_a_confirmed_defect_earns_anything():
    items, lists = example()
    lists["r02"] = DefectList("r02", [*lists["r02"].entries, entry("d03", "c", "pending")])
    unearned = [
        reported("r01", "d03", roots=("d03",)),
        reported("r02", "d02", "d03", roots=("d02", "d03")),
        reported("r03", "d01", roots=("d01",)),
    ]
    row = review_f1(items, lists, unearned, "claude")
    assert (row["root_causes_named"], row["listed_root_causes"]) == (0.0, 2)
    assert (row["review_f1"], row["recall"], row["precision"]) == (0.0, 0.0, 0.0)


def test_practice_items_leave_their_root_causes_out():
    items, lists = example()
    lists["p01"] = DefectList("p01", [entry("d01", "a"), entry("d02", "b", root_cause="c09")])
    scored = [reported("r01", "d01"), reported("r02"), reported("r03")]
    practice = reported("p01", "d01", "d02", roots=("d01", "d02"))
    row = review_f1(items, lists, [*scored, practice], "claude")
    assert (row["root_causes_named"], row["listed_root_causes"]) == (0.0, 2)
    assert row["recall"] == pytest.approx(1 / 5)


def test_uneven_repeats_are_averaged_per_item_and_flagged():
    items, lists = example()
    reviews = [reported("r01", "d01")] * 4 + [reported("r02", "d01"), reported("r03")]
    row = review_f1(items, lists, reviews, "claude")
    assert row["defects_found"] == 2.0
    assert row["uneven_repeats"] is True
    assert row["reviews_per_item"] == {"r01": 4, "r02": 1, "r03": 1}


def test_an_unknown_family_is_said_and_never_guessed():
    items, lists = example()
    reviews = [reported(item_id) for item_id in ("r01", "r02", "r03")]
    row = review_f1(items, lists, reviews, "unknown")
    assert row["implementations"] == {"own_family": None, "other_family": None}
    assert [model_family(m) for m in ("claude-x-1", "gpt-9-y", "openai/gpt-9", "llama-3", None)] == [
        "claude", "gpt", "gpt", "unknown", "unknown",
    ]  # fmt: skip


def test_a_pending_or_unlisted_claim_makes_the_score_provisional():
    items, lists = example()
    lists["r02"] = DefectList("r02", [entry("d01", "a"), entry("d02", "b", "pending")])
    reviews = [
        reported("r01", unlisted=[(0, "one"), (0, "two")]),
        reported("r02", "d01", "d02"),
        reported("r03"),
    ]
    row = review_f1(items, lists, reviews, "claude")
    assert (row["pending_claims"], row["provisional"], row["final"]) == (3.0, True, False)
    assert row["recall"] == pytest.approx(1 / 5)
    # The same reviews once the lists are locked: the score stands, and says what it leaves out.
    final = review_f1(items, lists, reviews, "claude", final=True)
    changed = {"final": True, "provisional": False, "claims_never_ruled_on": 3.0}
    assert final == {**{k: v for k, v in row.items() if k != "pending_claims"}, **changed}


# A score over part of the Review Set is refused


def refusals():
    question = Question("defect", "d01", "first")
    whole = {i: reported(i, run="run-" + i) for i in ("r01", "r02", "r03")}
    unjudged = {**whole, "r02": (whole["r02"][0], Incomplete((question,)))}
    full = {**whole, "r02": (whole["r02"][0], Incomplete((), full=(0, 3)))}
    return [
        ("items_without_review", {"r01": whole["r01"], "r03": whole["r03"]}, None, ["r02"]),
        ("reviews_not_fully_judged", unjudged, None, ["run-r02"]),
        ("reviews_not_fully_judged", full, None, ["run-r02: too many entries for finding 0, 3"]),
        ("items_without_defect_list", whole, lambda lists: lists.pop("r03"), ["r03"]),
        (
            "no_listed_defects",
            whole,
            lambda lists: lists.update({i: DefectList(i, []) for i in lists}),
            ["r01", "r02", "r03"],
        ),
    ]


@pytest.mark.parametrize(("reason", "reviews", "change", "names"), refusals(), ids=lambda v: v if isinstance(v, str) else "")  # fmt: skip
def test_a_score_that_would_be_partial_is_unavailable(reason, reviews, change, names):
    items, lists = example()
    if change:
        change(lists)
    row = review_f1(items, lists, list(reviews.values()), "claude")
    assert row == {"available": False, "reason": reason, "problems": {reason: names}}


def test_reviews_of_an_item_staged_differently_are_never_combined():
    items, lists = example()
    reviews = [
        reported("r01", workspace="old"),
        reported("r01", workspace="new"),
        reported("r02"),
        reported("r03"),
    ]
    row = review_f1(items, lists, reviews, "claude")
    reason = "items_with_several_workspaces"
    assert (row["reason"], row["problems"]) == (reason, {reason: ["r01"]})


def test_a_prompt_changed_between_two_items_leaves_no_score():
    items, lists = example()
    reviews = [reported("r01"), reported("r02", prompt="q"), reported("r03")]
    row = review_f1(items, lists, reviews, "claude")
    assert (row["reason"], row["problems"]) == (
        "several_prompts",
        {"several_prompts": sorted([sha("p"), sha("q")])},
    )
    # A practice review made while the prompt was still being tuned does not count.
    reviews = [reported(i) for i in ("r01", "r02", "r03")] + [reported("p01", prompt="q")]
    assert review_f1(items, lists, reviews, "claude")["available"] is True


def test_nothing_to_score_is_unavailable():
    assert review_f1({"p01": item("p01")}, {}, [], "gpt")["reason"] == "no_scored_items"


# Review Counts


def test_counts_follow_the_current_ruling_and_skip_tombstones():
    defects = DefectList("r01", [
        entry("d01", "a", root_cause="c07"),
        entry("d02", "b", "merged", into=["d01"], names_root_cause=True),
        entry("d03", "c", "neutral", neutral_reason="out_of_scope"),
        entry("d04", "e", "false"),
        entry("d05", "f", "pending"),
        entry("d06", "g"),
    ])  # fmt: skip
    resolution = Resolution(
        reported={e: (0,) for e in ("d01", "d03", "d04", "d05")},
        causes_named={e: (0,) for e in ("d01", "d03", "d04", "d05")},
        unlisted=((0, "new"),),
    )
    assert review_counts([finding("a")], resolution, defects).to_dict() == {
        "defects_found": 1,
        "listed_defects": 2,
        "entries_found": {"d01": {"defects": 1, "of": 1, "cards": ["Paper Golem"]}},
        "entries_missed": ["d06"],
        "root_causes_named": ["c07"],
        "false_claims": ["d04"],
        "pending_claims": ["d05"],
        "pending_claims_unlisted": 1,
        "neutral": {"inherited": [], "out_of_scope": ["d03"]},
        "found_in_test_results": [],
    }


@pytest.mark.parametrize("other", [[], ["d01"]], ids=["same causes", "other causes"])
def test_judge_health_leaves_out_root_causes_of_findings_both_judges_claim_apart(tmp_path, other):
    repo = Repo(tmp_path)

    def health(run_id, first, second):
        repo.review(run_id, finding("a", "b"))
        repo.judge(TokenJudges(first_finding=first, second_finding=second))
        (review,) = [r for r in select_reviews(repo.root) if r.run_id == run_id]
        return review, repo.outcome(run_id), repo.list()

    apart = health("one", saying(["d01"], "fault-c"), saying(["d01"], "fault-x", causes=other))
    nothing = {"disputed": 0, "compared": 0, "rate": None}
    assert judge_health([apart])["root_causes_named"] == nothing
    differ = health("two", saying(["d01"]), saying(["d01"], causes=["d01"]))
    both = judge_health([apart, differ])["root_causes_named"]
    assert both == {"disputed": 1, "compared": 1, "rate": 1.0}


def test_judge_health_is_over_what_could_have_gone_wrong():
    review = Review("run", "h", "r01", [finding("a"), finding("b"), finding("c")])
    # Five entries, one of them the review's own claim. Of the other four the judges differed
    # on one, and one of the three they agreed on is contradicted by the other direction. One
    # Finding is disputed, one cannot be compared. The judges matched two Findings alike, and
    # named different root causes in one of those.
    defects = DefectList("r01", [entry(f"d0{n}", "abcde"[n - 1]) for n in range(1, 6)])
    resolution = Resolution(
        reported={"d01": (0,), "d05": (1,)},
        opened={1: ("d05",)},
        disputed_defects=("d01",),
        conflicts=("d02",),
        compared=3,
        disputed_findings=(0,),
        uncompared_findings=(1,),
        disputed_causes=(2,),
        compared_causes=2,
    )
    silent = Review("run", "h", "r01", []), Resolution(reported={}), defects
    assert judge_health([(review, resolution, defects), silent]) == {
        "defect_to_findings": {"disputed": 1, "compared": 4, "rate": 0.25},
        "finding_to_list": {"disputed": 1, "compared": 2, "rate": 0.5, "uncompared": 1},
        "root_causes_named": {"disputed": 1, "compared": 2, "rate": 0.5},
        "direction_conflicts": {"conflicts": 1, "compared": 3, "rate": 1 / 3},
    }
    assert judge_health([silent])["direction_conflicts"]["rate"] is None


# From the Results Repo's files


def rooted(fault: str) -> dict:
    """A Finding that names the root cause of what it reports."""
    return finding(fault, roots=(fault,))


class ScoredRepo(Repo):
    def __init__(self, root):
        super().__init__(root)
        for item_id, family in (("r01", "claude"), ("r02", "gpt"), ("p01", "gpt")):
            write_item(self.layout.item(item_id), item(item_id, family))
        self.write(entry("d01", "b", "false"), item="r02")
        self.write(entry("d01", "a"), item="p01")
        self.config = root / "bench/benchmarks/fra-review/config.json"
        self.config.parent.mkdir(parents=True)
        self.tier("Beta")

    def tier(self, tier):
        self.config.write_text(json.dumps({"tier": tier}))

    def record(self, run_id, item_id, *findings, model="claude-tester-1", budget=600, workspace="w", prompt="p",
               status="completed"):  # fmt: skip
        definition = copy.deepcopy(DEFINITION)
        definition["runtime"]["environment"]["CONSTRUCT_MODEL"] = model
        identity = {**IDENTITY, "definition_digest": digest(canonical(definition))}
        record = as_review(valid_record(run_id), item_id, list(findings))
        record.manifest.update(
            candidate=identity,
            candidate_hash=KarnIdentity.from_dict(identity).hash,
            budget_seconds=budget,
        )
        record.run_metadata["candidate_definition"] = definition
        record.run_metadata["execution"]["status"] = status
        record.run_metadata["benchmark_input"].update(
            workspace_digest=sha(workspace + item_id), prompt_digest=sha(prompt)
        )
        write_record(self.root, record)
        return record.candidate.hash

    def score(self, *arguments):
        done = CliRunner().invoke(main, [
            "review", "score", "--results-repo", str(self.root),
            "--bench-root", str(self.root / "bench"), *arguments,
        ])  # fmt: skip
        assert done.exit_code == 0, done.output
        return [json.loads(line) for line in done.output.splitlines()]


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """Two scored items, so that each case stays small enough to check by eye."""
    monkeypatch.setattr(score_module, "REVIEW_SET_SIZE", 2)
    return ScoredRepo(tmp_path)


@pytest.fixture
def whole(tmp_path):
    """The full Review Set: r01 lists one defect, r02 a false claim, the others nothing."""
    made = ScoredRepo(tmp_path)
    for number in range(3, 11):
        write_item(made.layout.item(f"r{number:02d}"), item(f"r{number:02d}"))
        made.write(item=f"r{number:02d}")
    for number in range(1, 11):
        found = [rooted("a")] if number == 1 else []
        made.record(f"one-r{number:02d}", f"r{number:02d}", *found)
    made.judge()
    return made


def test_the_command_scores_each_candidate_at_each_budget_apart(repo):
    first = repo.record("one-r01", "r01", rooted("a"))
    repo.record("one-r02", "r02", finding("b"))
    repo.record("one-p01", "p01", finding("a"))
    second = repo.record("two-r01", "r01", model="gpt-tester-2")
    repo.record("two-r02", "r02", model="gpt-tester-2")
    repo.record("slow-r01", "r01", finding("a"), budget=1200)
    before = repo.score("--candidate", first[:12])[0]
    assert before["reason"] == "reviews_not_fully_judged"
    repo.judge()

    rows = {(row["candidate_hash"], row["budget_seconds"]): row for row in repo.score()}
    assert set(rows) == {(first, 600), (second, 600), (first, 1200)}
    one, two = rows[first, 600], rows[second, 600]
    # One listed defect, found with its root cause, and one false claim on the clean item.
    assert (one["recall"], one["precision"], one["reviews"]) == (1.0, 0.5, 2)
    assert one["review_f1"] == pytest.approx(2 / 3)
    assert (one["root_causes_named"], one["listed_root_causes"]) == (1.0, 1)
    assert (one["family"], one["model"]) == ("claude", "claude-tester-1")
    assert one["implementations"]["own_family"]["review_f1"] == 1.0
    # The other family's item lists no defect, so it has counts and no score of its own.
    assert one["implementations"]["other_family"]["review_f1"] is None
    assert one["implementations"]["other_family"]["false_claims"] == 1.0
    assert (two["review_f1"], two["precision"], two["family"]) == (0.0, None, "gpt")
    assert one["comparable"] == two["comparable"]
    assert rows[first, 1200]["problems"] == {"items_without_review": ["r02"]}

    each = [row for row in repo.score("--reviews", "--run", "one-") if row["kind"] == "review"]
    counts = [(list(row["entries_found"]), row["root_causes_named"]) for row in each]
    assert {(row["item"], row["role"]): count for row, count in zip(each, counts, strict=True)} == {
        ("r01", "scored"): (["d01"], ["c01"]),
        ("r02", "scored"): ([], []),
        ("p01", "practice"): (["d01"], []),
    }


def test_candidates_given_different_prompts_do_not_compare(repo):
    for run, model, prompt in (("one", "claude-tester-1", "p"), ("two", "gpt-tester-2", "q")):
        for item_id in ("r01", "r02"):
            repo.record(f"{run}-{item_id}", item_id, model=model, prompt=prompt)
    one, two = (row["comparable"] for row in repo.score())
    assert {name for name in one if one[name] != two[name]} == {"prompt_digest"}
    assert (one["prompt_digest"], two["prompt_digest"]) == (sha("p"), sha("q"))


def test_a_ruling_changes_the_score_and_what_it_compares_with_but_needs_no_judging(repo):
    repo.record("one-r01", "r01", rooted("a"), finding("new"))
    repo.record("one-r02", "r02")
    repo.judge()
    pending = repo.score()[0]
    assert (pending["review_f1"], pending["pending_claims"], pending["provisional"]) == (
        1.0,
        1.0,
        True,
    )

    def confirm(entries):
        entries["d02"] = entry("d02", "x", in_test_results=False) | {
            "claim": entries["d02"]["claim"], "origin": entries["d02"]["origin"],
        }  # fmt: skip

    repo.edit(confirm)
    ruled = repo.score()[0]
    assert (ruled["review_f1"], ruled["listed_defects"], ruled["provisional"]) == (1.0, 2, False)
    assert ruled["comparable"] != pending["comparable"]


def standing(row):
    names = ("final", "provisional", "pending_claims", "claims_never_ruled_on")
    return {name: row[name] for name in names if name in row}


def test_a_released_claim_without_an_entry_leaves_a_final_score_that_counts_it(repo):
    repo.record("one-r01", "r01", rooted("a"), finding("new"))
    repo.record("one-r02", "r02")
    repo.tier("Released")
    repo.judge(tier="Released")
    assert len(repo.list().entries) == 1
    for _ in range(2):
        row = repo.score()[0]
        assert (row["review_f1"], row["listed_defects"]) == (1.0, 1)
        assert standing(row) == {"final": True, "provisional": False, "claims_never_ruled_on": 1.0}
    # Reopened, the claim can have its entry and be ruled on.
    repo.tier("Benchmarking")
    repo.judge(tier="Benchmarking")
    assert standing(repo.score()[0]) == {"final": False, "provisional": True, "pending_claims": 1.0}


@pytest.mark.parametrize("claims", [("new",), ()], ids=["a pending entry", "no unruled claim"])
def test_release_ends_a_provisional_score_and_changes_no_other_figure(repo, claims):
    repo.record("one-r01", "r01", finding("a"), *map(finding, claims))
    repo.record("one-r02", "r02")
    repo.judge()
    unruled = float(len(claims))
    rows = {}
    for tier in ("Beta", "Benchmarking", "Released"):
        repo.tier(tier)
        rows[tier] = repo.score()[0]
    for tier in ("Beta", "Benchmarking"):
        assert standing(rows[tier]) == {
            "final": False, "provisional": bool(claims), "pending_claims": unruled,
        }  # fmt: skip
    assert standing(rows["Released"]) == {
        "final": True, "provisional": False, "claims_never_ruled_on": unruled,
    }  # fmt: skip
    assert len({(row["review_f1"], row["listed_defects"], row["false_claims"]) for row in rows.values()}) == 1  # fmt: skip


def test_an_unknown_tier_is_refused_even_with_nothing_to_score(repo):
    with pytest.raises(KarnError, match="review_tier_unknown"):
        score_reviews(repo.root, "released")


def test_affected_cards_change_the_score_and_need_no_judging(repo):
    repo.record("one-r01", "r01", finding("a"))
    repo.record("one-r02", "r02")
    repo.judge()
    before = repo.score()[0]
    repo.edit(lambda e: e["d01"].pop("affected_cards"))
    assert repo.score()[0]["reason"] == "entries_without_affected_cards"
    repo.edit(lambda e: e["d01"].update(affected_cards=["Ink Moth", "Paper Golem"]))
    after = repo.score()[0]
    assert (before["recall"], after["recall"]) == (1 / 2, pytest.approx(1 / 3))
    assert before["comparable"] != after["comparable"]


def test_merging_two_entries_counts_their_defect_once(repo):
    repo.write(entry("d01", "a"), entry("d02", "b"))
    repo.record("one-r01", "r01", rooted("a"), finding("b"))
    repo.record("one-r02", "r02")
    repo.judge()
    assert repo.score()[0]["listed_defects"] == 2
    repo.edit(lambda e: merge(e, "d02", "d01"))
    assert repo.score()[0]["reason"] == "reviews_not_fully_judged"
    repo.judge()
    row = repo.score()[0]
    assert (row["listed_defects"], row["defects_found"], row["review_f1"]) == (1, 1.0, 1.0)


def test_a_claim_merged_into_a_confirmed_defect_is_found_once(repo):
    # The judges take the second Finding for a separate claim, and the operator then rules
    # that it is the same defect.
    repo.record("one-r01", "r01", finding("a"), finding("new"))
    repo.record("one-r02", "r02")
    repo.judge()
    assert (repo.score()[0]["defects_found"], repo.score()[0]["pending_claims"]) == (1.0, 1.0)

    repo.edit(lambda e: merge(e, "d02", "d01"))
    repo.judge()
    row = repo.score()[0]
    assert (row["listed_defects"], row["defects_found"], row["review_f1"]) == (1, 1.0, 1.0)
    assert (row["pending_claims"], row["provisional"]) == (0.0, False)
    # The entry stands for the review's own claim, so no judge could differ on it.
    assert row["judging"]["defect_to_findings"]["compared"] == 0


@pytest.mark.parametrize(("names", "recall"), [(True, 1.0), (False, 0.5)])
def test_a_merged_claim_earns_the_root_cause_only_when_the_merge_says_so(repo, names, recall):
    repo.record("one-r01", "r01", finding("new"))
    repo.record("one-r02", "r02")
    repo.judge()
    assert repo.score()[0]["review_f1"] == 0.0
    repo.edit(lambda e: merge(e, "d02", "d01", names_root_cause=names))
    repo.judge()
    row = repo.score()[0]
    assert (row["defects_found"], row["root_causes_named"]) == (1.0, float(names))
    assert (row["listed_defects"], row["listed_root_causes"], row["recall"]) == (1, 1, recall)


def test_runs_left_out_are_named_with_the_reason(repo):
    repo.record("one-r01", "r01", rooted("a"))
    repo.record("one-r02", "r02")
    repo.record("pilot", "r02", finding("b"))
    repo.record("cut", "r02", finding("b"), status="interrupted")
    repo.record("gone", "r09", finding("b"))
    exclude(repo.root, "pilot", reason="pilot", note="A trial.", excluded_by="operator")
    repo.write(entry("d01", "a"), item="r09")
    repo.judge()
    repo.layout.defects("r09").unlink()
    repo.layout.item_dir("r09").rmdir()
    row = repo.score()[0]
    assert row["review_f1"] == 1.0
    assert row["left_out"] == {
        "excluded:pilot": ["pilot"],
        "execution_interrupted": ["cut"],
        "item_not_in_results_repo": ["gone"],
    }


def test_a_candidate_with_nothing_but_runs_left_out_still_has_a_row(repo):
    repo.record("pilot", "r01")
    exclude(repo.root, "pilot", reason="pilot", note="A trial.", excluded_by="operator")
    row = repo.score()[0]
    assert (row["reason"], row["left_out"]) == (
        "items_without_review",
        {"excluded:pilot": ["pilot"]},
    )


def test_a_selection_that_matches_nothing_is_refused(repo):
    repo.record("one-r01", "r01")
    for arguments in ({"runs": ["zzz"]}, {"candidates": ["zzz"]}):
        with pytest.raises(KarnError, match="review_selection_matched_nothing:zzz"):
            score_reviews(repo.root, "Beta", **arguments)


# What must be whole and in its place before anything is scored


def test_a_score_needs_exactly_the_ten_scored_items(whole):
    assert (whole.score()[0]["review_f1"], whole.score()[0]["items"]) == (1.0, 10)
    write_item(whole.layout.item("p02"), item("p02"))
    assert whole.score()[0]["available"] is True

    kept = whole.layout.item_dir("r10").rename(whole.root / "aside")
    row = whole.score()[0]
    assert (row["reason"], row["problems"]["wrong_review_set_size"]) == (
        "wrong_review_set_size", ["9 instead of 10"],
    )  # fmt: skip
    kept.rename(whole.layout.item_dir("r10"))
    write_item(whole.layout.item("r11"), item("r11"))
    row = whole.score()[0]
    assert row["problems"]["wrong_review_set_size"] == ["11 instead of 10"]


@pytest.mark.parametrize("name", ["item.json", "defects.json"])
@pytest.mark.parametrize("damage", ["misplaced", "damaged"])
def test_a_misplaced_or_damaged_item_file_stops_with_its_path(whole, name, damage):
    path = whole.layout.item_dir("r10") / name
    source = whole.layout.item_dir("r01") / name
    path.write_text("{" if damage == "damaged" else source.read_text())
    with pytest.raises(KarnError, match=rf"items/r10/{name}: "):
        score_reviews(whole.root, "Beta")


def spoil(path, damage):
    """Lose or damage a manifest in one way, and return how to put it back."""
    content = path.read_text()
    path.unlink()
    if damage == "directory":
        path.mkdir()
    elif damage == "link":
        path.with_name("elsewhere.json").write_text(content)
        path.symlink_to("elsewhere.json")
    elif damage != "missing":
        path.write_text(content[:40] if damage == "cut" else damage)

    def restore():
        path.rmdir() if damage == "directory" else path.unlink(missing_ok=True)
        path.write_text(content)

    return restore


@pytest.mark.parametrize(
    "damage",
    ["missing", "directory", "link", "cut", "[]", "{}", '{"benchmark": null}', '{"benchmark": ""}'],
)
def test_a_lost_manifest_stops_a_selection_that_includes_it(whole, damage):
    repeat = whole.record("again-r01", "r01")
    whole.judge()
    before = whole.score()
    assert before[0]["recall"] == 0.5
    restore = spoil(whole.root / "results" / repeat / "again-r01" / "manifest.json", damage)
    with pytest.raises(KarnError, match="manifest_unreadable:.*again-r01/manifest.json"):
        score_reviews(whole.root, "Beta")
    with pytest.raises(KarnError, match="manifest_unreadable"):
        whole.judge()
    assert score_reviews(whole.root, "Beta", runs=["one-"])[0]["review_f1"] == 1.0
    restore()
    assert whole.score() == before


def test_what_is_no_run_or_no_review_is_passed_over(whole):
    before = whole.score()
    write_record(whole.root, valid_record("elsewhere"))
    candidate = whole.root / "results" / before[0]["candidate_hash"]
    for name in ("candidate", ".record-in-flight"):
        (candidate / name).mkdir()
    (whole.root / "results" / ".staging" / "run").mkdir(parents=True)
    (candidate / "note.txt").write_text("not a run")
    assert whole.score() == before


@pytest.mark.parametrize("budget", [[], None, 0, True, "600"])
def test_a_review_left_out_still_needs_a_budget_to_be_listed_under(repo, budget):
    candidate = repo.record("pilot", "r01")
    exclude(repo.root, "pilot", reason="pilot", note="A trial.", excluded_by="operator")
    path = repo.root / "results" / candidate / "pilot" / "manifest.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), "budget_seconds": budget}))
    with pytest.raises(
        KarnError, match="manifest_unreadable:.*pilot/manifest.json: budget_seconds"
    ):
        score_reviews(repo.root, "Beta")


@pytest.mark.parametrize("question", ["defect", "finding"])
def test_judgments_naming_a_finding_the_review_lacks_cost_only_that_candidate(repo, question):
    candidate = repo.record("one-r01", "r01", rooted("a"))
    repo.record("one-r02", "r02")
    other = repo.record("two-r01", "r01", rooted("a"), model="gpt-tester-2")
    repo.record("two-r02", "r02", model="gpt-tester-2")
    repo.judge()
    before = repo.score()
    path = repo.layout.judgment(candidate, "one-r01")
    content = path.read_text()
    document = json.loads(content)
    answer = next(a for a in document["answers"] if a["question"] == question)
    if question == "finding":
        answer["subject"] = 1
    else:
        answer["value"]["findings"] = [1]
    path.write_text(json.dumps(document))
    rows = {row["candidate_hash"]: row for row in repo.score()}
    assert rows[candidate]["problems"] == {
        "reviews_not_fully_judged": [
            "one-r01: unusable judgments: names a finding the review does not have"
        ]
    }
    assert rows[other]["review_f1"] == 1.0
    path.write_text(content)
    assert repo.score() == before


@pytest.mark.parametrize("name", ["workspace_digest", "prompt_digest"])
@pytest.mark.parametrize("value", ["absent", None, "None", "sha256:short"])
def test_a_counted_review_must_name_what_it_was_given(whole, name, value):
    def drop(run_id):
        (path,) = (whole.root / "results").glob(f"*/{run_id}/manifest.json")
        manifest = json.loads(path.read_text())
        given = manifest["run_metadata"]["benchmark_input"]
        given.pop(name) if value == "absent" else given.update({name: value})
        path.write_text(json.dumps(manifest))

    whole.record("one-p01", "p01")
    drop("one-p01")
    assert whole.score()[0]["available"] is True
    # A silent review, which needs no judging, must name them too.
    drop("one-r07")
    row = whole.score()[0]
    assert row["problems"] == {"reviews_without_digest": [f"one-r07: {name}"]}
    assert "None" not in json.dumps(row["comparable"])


def test_a_review_with_unusable_judgments_has_no_counts_even_without_findings(repo):
    candidate = repo.record("one-r01", "r01", finding("a"))
    repo.record("one-r02", "r02")
    other = repo.record("two-r01", "r01", model="gpt-tester-2")
    repo.record("two-r02", "r02", model="gpt-tester-2")
    repo.judge()
    # The review that found nothing needs no answer, so nothing else would show the damage.
    path = repo.layout.judgment(candidate, "one-r02")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{")
    rows = {row["candidate_hash"]: row for row in repo.score()}
    (named,) = rows[candidate]["problems"]["reviews_not_fully_judged"]
    assert named.startswith("one-r02: unusable judgments: ")
    assert rows[other]["available"] is True
    row = next(r for r in repo.score("--reviews") if r.get("run_id") == "one-r02")
    assert (row["available"], row["reason"], row["missing_answers"]) == (
        False, "not_fully_judged", 0,
    )  # fmt: skip
    assert row["problem"].startswith("unusable judgments: ")


def test_a_damaged_record_stops_only_a_selection_that_includes_it(repo):
    first = repo.record("one-r01", "r01")
    repo.record("one-r02", "r02")
    broken = repo.record("two-r01", "r01", model="gpt-tester-2")
    (repo.root / "results" / broken / "two-r01" / "scores.json").write_text("{")
    with pytest.raises(KarnError, match="review_unreadable:two-r01"):
        score_reviews(repo.root, "Beta")
    assert score_reviews(repo.root, "Beta", candidates=[first])[0]["available"] is True
