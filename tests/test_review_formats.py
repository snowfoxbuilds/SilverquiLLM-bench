"""The code review benchmark's files: strict formats, and the check over all of them.

Every implementation, finding and defect here is invented (ADR-027).
"""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path

import pytest
from click.testing import CliRunner

from silverquillm.cli import main
from silverquillm.karn.definition import canonical
from silverquillm.karn.records import KarnRunRecord, write_record
from silverquillm.review.check import check_reviews
from silverquillm.review.defects import (
    defects_from_document,
    entry_digest,
    read_defects,
    write_defects,
)
from silverquillm.review.documents import ReviewFormatError
from silverquillm.review.findings import (
    MAX_FINDINGS,
    MAX_FINDINGS_BYTES,
    finding_digest,
    findings_digest,
    read_findings,
    validate_review_block,
)
from silverquillm.review.items import (
    PytestResults,
    ReviewItem,
    read_item,
    read_test_results,
    write_item,
    write_test_results,
)
from silverquillm.review.judgments import (
    Judge,
    Judges,
    judgments_from_document,
    read_judges,
    read_judgments,
    write_judges,
    write_judgments,
)
from silverquillm.review.layout import Layout

from .test_monitor import valid_record

SHA = "sha256:" + "a" * 64
SOURCE = "b" * 64
TREE = "c" * 40
FINDING = {
    "cards": ["Paper Golem"],
    "file": "cards/xyz/xyz_1/card_impl.py",
    "line": 12,
    "scenario": "Paper Golem attacks alone.",
    "expected": "It gets +1/+1.",
    "actual": "It gets nothing.",
    "cause": "The bonus is applied to a copy.",
}
CLAIM = {
    "cards": ["Paper Golem"],
    "locations": [{"path": "cards/xyz/xyz_1/card_impl.py", "line": None}],
    "scenario": "Paper Golem attacks alone.",
    "expected": "It gets +1/+1.",
    "actual": "It gets nothing.",
    "cause": "The bonus is applied to a copy.",
}
RULING = {"by": "operator", "date": "2026-12-22", "note": "Reproduced."}
OWN = {
    "confirmed": {"in_test_results": False},
    "neutral": {"neutral_reason": "inherited"},
    "false": {},
    "pending": {},
    "merged": {"into": ["d01"]},
    "split": {"into": ["d01", "d02"]},
}


def entry(entry_id: str, status: str = "confirmed", **changes) -> dict:
    return {
        "id": entry_id,
        "status": status,
        "claim": copy.deepcopy(CLAIM),
        "evidence": [{"kind": "reproduction", "value": "attacks alone, stays 1/1"}],
        "origin": {"kind": "audited_tests"},
        "ruling": None if status == "pending" else dict(RULING),
        **copy.deepcopy(OWN[status]),
        **changes,
    }


def defect_list(*entries: dict, item: str = "r01"):
    return defects_from_document({"format_version": 1, "item": item, "entries": list(entries)})


def suite(*outcomes: str) -> dict:
    names = {"pass": "passed", "fail": "failed", "skip": "skipped", "error": "errors"}
    tests = [{"test": f"tests.py::test_{i}", "outcome": o} for i, o in enumerate(outcomes)]
    return {
        "summary": {name: outcomes.count(outcome) for outcome, name in names.items()},
        "tests": tests,
    }


def answer(question: str, subject, value: dict, judge: str = "first") -> dict:
    return {
        "question": question,
        "subject": subject,
        "subject_digest": SHA,
        "judge": judge,
        "list_version": SHA,
        "value": value,
    }


def judgment_document(*answers: dict, **changes) -> dict:
    return {
        "format_version": 1,
        "run_id": "review-1",
        "candidate_hash": SOURCE,
        "item": "r01",
        "findings_digest": SHA,
        "judging_version": SHA,
        "answers": list(answers),
        **changes,
    }


def harvested(tmp_path: Path, content: object):
    raw = content if isinstance(content, bytes) else json.dumps(content).encode()
    (tmp_path / "findings.json").write_bytes(raw)
    return read_findings(tmp_path)


# --- Findings -------------------------------------------------------------------------------


def test_a_review_that_found_nothing_is_valid(tmp_path):
    result = harvested(tmp_path, {"findings": []})
    assert result.valid and result.findings == []
    assert validate_review_block(result.to_record("r01"))["findings"] == []


def test_an_optional_rule_may_be_left_empty(tmp_path):
    rows = [{**FINDING, "rule": rule} for rule in ("CR 508.1", None, "")]
    result = harvested(tmp_path, {"findings": rows})
    assert [row.get("rule") for row in result.findings] == ["CR 508.1", None, None]
    assert finding_digest(result.findings[1]) == finding_digest(FINDING)
    validate_review_block(result.to_record("r01"))


@pytest.mark.parametrize(
    ("content", "problem"),
    [
        (b"not json", "invalid_json"),
        (b'{"findings": [], "findings": []}', "duplicate_json_key"),
        ([], "must be an object"),
        ({"findings": None}, "findings: must be a list"),
        ({"findings": [], "notes": "x"}, "unknown key 'notes'"),
        ({"findings": [{**FINDING, "severity": "high"}]}, "unknown key 'severity'"),
        ({"findings": [{k: v for k, v in FINDING.items() if k != "cause"}]}, "missing cause"),
        ({"findings": [{**FINDING, "cards": []}]}, "cards: needs at least 1"),
        ({"findings": [{**FINDING, "line": 0}]}, "line: must be an integer"),
        ({"findings": [{**FINDING, "line": True}]}, "line: must be an integer"),
        ({"findings": [{**FINDING, "cause": " "}]}, "cause: must be non-empty text"),
        ({"findings": [{**FINDING, "cause": "x" * 8001}]}, "longer than 8000"),
        ({"findings": [{**FINDING, "cause": "\ud800"}]}, "not encodable"),
        ({"findings": [FINDING] * (MAX_FINDINGS + 1)}, "more than 200"),
        (b" " * (MAX_FINDINGS_BYTES + 1), "larger than"),
        (b"[" * 100_000, "invalid_json"),
    ],
)
def test_a_malformed_findings_file_says_what_is_wrong(tmp_path, content, problem):
    result = harvested(tmp_path, content)
    assert result.status == "malformed" and result.findings is None
    assert problem in result.problem
    validate_review_block(result.to_record("r01"))


def test_missing_and_planted_findings_files_are_never_followed(tmp_path):
    assert read_findings(tmp_path / "absent").status == "missing"
    assert read_findings(tmp_path).status == "missing"
    path, secret = tmp_path / "findings.json", tmp_path / "secret"
    secret.write_text('{"findings": []}')
    for plant in (path.symlink_to, path.hardlink_to):
        plant(secret)
        assert read_findings(tmp_path).status == "malformed"
        path.unlink()
    os.mkfifo(path)
    assert read_findings(tmp_path).status == "malformed"
    path.unlink()
    path.mkdir()
    assert read_findings(tmp_path).status == "malformed"


def test_a_recorded_review_must_match_its_digest(tmp_path):
    block = harvested(tmp_path, {"findings": [FINDING]}).to_record("r01")
    assert block["findings_digest"] == findings_digest([FINDING])
    for change in (
        {"findings_digest": SHA},
        {"findings_problem": "but valid"},
        {"findings_status": "missing"},
        {"item": "x1"},
        {"findings": None},
    ):
        with pytest.raises(ReviewFormatError):
            validate_review_block({**block, **change})


# --- Review Items and test results ----------------------------------------------------------


def test_items_and_test_results_round_trip(tmp_path):
    item = ReviewItem("p01", "practice", SOURCE, "run-1", "gpt", ("notes/plan.md", "progress.md"))
    write_item(tmp_path / "item.json", item)
    assert read_item(tmp_path / "item.json") == item and not item.scored
    results = PytestResults(SHA, suite("pass", "fail"), suite("pass", "pass", "error", "skip"))
    write_test_results(tmp_path / "results.json", results)
    assert read_test_results(tmp_path / "results.json") == results
    assert (tmp_path / "item.json").stat().st_mode & 0o777 == 0o644


@pytest.mark.parametrize(
    "changes",
    [
        {"role": "scored"},
        {"id": "item-1"},
        {"implementer_family": "llama"},
        {"omitted_paths": ("b", "a")},
        {"omitted_paths": ("../secret",)},
        {"omitted_paths": ("/etc/passwd",)},
        {"candidate_hash": "../x"},
    ],
)
def test_an_invalid_item_is_never_written(tmp_path, changes):
    fields = {
        "id": "p01",
        "role": "practice",
        "candidate_hash": SOURCE,
        "run_id": "run-1",
        "implementer_family": "gpt",
        "omitted_paths": (),
    }
    with pytest.raises(ReviewFormatError):
        write_item(tmp_path / "item.json", ReviewItem(**{**fields, **changes}))
    assert not (tmp_path / "item.json").exists()


def test_test_results_agree_with_their_summary(tmp_path):
    good = suite("pass", "fail")
    wrong_total = {**good, "summary": {**good["summary"], "passed": 2}}
    repeated = {**suite("pass", "pass"), "tests": [good["tests"][0]] * 2}
    message_on_a_pass = suite("pass")
    message_on_a_pass["tests"][0]["message"] = "fine"
    for bad in (wrong_total, repeated, message_on_a_pass, suite()):
        with pytest.raises(ReviewFormatError):
            write_test_results(tmp_path / "results.json", PytestResults(SHA, good, bad))


# --- Defect Lists ---------------------------------------------------------------------------


def test_a_ruling_changes_the_list_version_and_never_the_entry_digest():
    before, after = defect_list(entry("d01", "pending")), defect_list(entry("d01", "confirmed"))
    assert entry_digest(before.entry("d01")) == entry_digest(after.entry("d01"))
    assert before.version != after.version
    reworded = entry("d01")
    reworded["claim"]["cause"] = "Something else."
    assert entry_digest(reworded) != entry_digest(after.entry("d01"))


def test_replaced_entries_stay_and_lead_to_the_active_ones(tmp_path):
    defects = defect_list(
        entry("d01"),
        entry("d02", "false"),
        entry("d03", "split", into=["d01", "d04"]),
        entry("d04", "merged", into=["d05"]),
        entry("d05", "pending"),
    )
    assert defects.replacements("d03") == ["d01", "d05"]
    assert [e["id"] for e in defects.active()] == ["d01", "d02", "d05"]
    assert [e["id"] for e in defects.active("confirmed")] == ["d01"]
    assert defects.next_id() == "d06" and defect_list().next_id() == "d01"
    write_defects(tmp_path / "defects.json", defects)
    assert read_defects(tmp_path / "defects.json").version == defects.version


@pytest.mark.parametrize(
    "bad",
    [
        [entry("d01"), entry("d01")],
        [entry("d01"), entry("d001")],
        [entry("d01", "merged", into=["d09"])],
        [entry("d01", "merged", into=["d01"])],
        [entry("d01", "merged", into=["d02"]), entry("d02", "merged", into=["d01"])],
        [entry("d01"), entry("d02"), entry("d03", "merged", into=["d01", "d02"])],
        [entry("d01"), entry("d03", "split", into=["d01"])],
        [entry("d01", "pending", ruling=RULING)],
        [entry("d01", ruling=None)],
        [entry("d01", evidence=[])],
        [entry("d01", "false", evidence=[{"kind": "audit", "value": "looks fine"}])],
        [entry("d01", "false", in_test_results=False)],
        [entry("d01", "neutral", neutral_reason="style")],
        [entry("d01", origin={"kind": "finding", "run_id": "review-1"})],
        [entry("d01", ruling={**RULING, "date": "22 December"})],
        [{**entry("d01"), "status": "open"}],
        ["d01"],
    ],
)
def test_an_inconsistent_defect_list_is_refused(bad):
    with pytest.raises(ReviewFormatError):
        defect_list(*bad)


# --- Judgments and judges -------------------------------------------------------------------


def test_judgments_round_trip_in_a_fixed_order(tmp_path):
    answers = [
        answer("finding", 10, {"entries": [], "uncovered": []}),
        answer("finding", 2, {"entries": ["d01"], "uncovered": [{"claim": "x", "entry": "d02"}]}),
        answer("defect", "d01", {"reported": False, "findings": []}, "second"),
        answer("defect", "d01", {"reported": True, "findings": [0, 2]}),
    ]
    judged = judgments_from_document(judgment_document(*answers))
    assert judged.named_entries() == {"d01", "d02"} and judged.named_findings() == {0, 2, 10}
    write_judgments(tmp_path / "j.json", judged)
    stored = read_judgments(tmp_path / "j.json").answers
    assert [(a["subject"], a["judge"]) for a in stored] == [
        ("d01", "first"),
        ("d01", "second"),
        (2, "first"),
        (10, "first"),
    ]


@pytest.mark.parametrize(
    "bad",
    [
        answer("defect", "d01", {"reported": True, "findings": []}),
        answer("defect", "d01", {"reported": False, "findings": [1]}),
        answer("defect", "d01", {"reported": True, "findings": [2, 1]}),
        answer("defect", 1, {"reported": False, "findings": []}),
        answer("finding", "d01", {"entries": [], "uncovered": []}),
        answer("finding", 1, {"reported": False, "findings": []}),
        answer("finding", 1, {"entries": [], "uncovered": []}, "third"),
    ],
)
def test_an_inconsistent_answer_is_refused(bad):
    with pytest.raises(ReviewFormatError):
        judgments_from_document(judgment_document(bad))


def test_a_judge_answers_a_question_once():
    once = answer("defect", "d01", {"reported": False, "findings": []})
    with pytest.raises(ReviewFormatError, match="twice"):
        judgments_from_document(judgment_document(once, once))


# --- The check ------------------------------------------------------------------------------


@pytest.fixture
def results_repo(tmp_path) -> Path:
    """A Results Repo with one complete Review Item and one judged review of it."""
    archive = tmp_path / "workspaces" / SOURCE / "run-1"
    archive.mkdir(parents=True)
    (archive / "workspace.json").write_bytes(
        canonical(
            {
                "format_version": 1,
                "run_id": "run-1",
                "candidate_hash": SOURCE,
                "baseline": {"tree": TREE},
                "graded": {"tree": TREE, "content_digest": SHA},
                "patch": {"sha256": SHA},
            }
        )
    )
    (tmp_path / "baselines").mkdir()
    (tmp_path / "baselines" / f"{TREE}.bundle").write_bytes(b"bundle")
    review = valid_record("review-1")
    manifest = {**review.manifest, "benchmark": "fra-review"}
    manifest["run_metadata"]["review"] = {
        "item": "r01",
        "findings_status": "valid",
        "findings_problem": None,
        "findings": [FINDING],
        "findings_digest": findings_digest([FINDING]),
    }
    record = KarnRunRecord(manifest, review.scores)
    write_record(tmp_path, record)

    layout = Layout(tmp_path)
    write_item(layout.item("r01"), ReviewItem("r01", "scored", SOURCE, "run-1", "claude"))
    write_test_results(layout.test_results("r01"), PytestResults(SHA, suite("pass"), suite("fail")))
    found = {"kind": "finding", "run_id": "review-1", "finding": 0}
    write_defects(
        layout.defects("r01"), defect_list(entry("d01"), entry("d02", "pending", origin=found))
    )
    judge = Judge("judge-a", SOURCE, "model-a")
    write_judges(layout.judges, Judges(judge, judge, judge))
    write_judgments(
        layout.judgment(record.candidate.hash, "review-1"),
        judgments_from_document(
            judgment_document(
                answer("defect", "d01", {"reported": True, "findings": [0]}),
                candidate_hash=record.candidate.hash,
                findings_digest=findings_digest([FINDING]),
            )
        ),
    )
    return tmp_path


def check(repo: Path):
    return CliRunner().invoke(main, ["review", "check", "--results-repo", str(repo)])


def edit(path: Path, change) -> None:
    document = json.loads(path.read_text())
    change(document)
    path.write_text(json.dumps(document))


def test_a_consistent_repository_passes(results_repo):
    assert read_judges(Layout(results_repo).judges).decider.model == "model-a"
    result = check(results_repo)
    assert result.exit_code == 0, result.output
    assert "1 review items, 1 judged reviews, 0 problems" in result.output


def test_an_item_still_being_prepared_is_reported_and_no_problem(results_repo):
    Layout(results_repo).test_results("r01").unlink()
    result = check(results_repo)
    assert result.exit_code == 0
    assert "incomplete reviews/fra-review/items/r01/test-results.json" in result.output


def test_a_repository_without_the_benchmark_is_refused(tmp_path):
    result = check(tmp_path)
    assert result.exit_code == 1 and "no reviews/fra-review" in result.output


def _judgment(repo: Path) -> Path:
    return next(Layout(repo).judgments.glob("*/*.json"))


@pytest.mark.parametrize(
    ("breakage", "file", "message"),
    [
        (
            lambda r: edit(Layout(r).item("r01"), lambda d: d.update(id="r02")),
            "items/r01/item.json",
            "names r02",
        ),
        (
            lambda r: (r / "workspaces" / SOURCE / "run-1" / "workspace.json").unlink(),
            "items/r01/item.json",
            "no readable Workspace Archive",
        ),
        (
            lambda r: (r / "baselines" / f"{TREE}.bundle").unlink(),
            "items/r01/item.json",
            "baseline",
        ),
        (
            lambda r: write_item(
                Layout(r).item("r02"), ReviewItem("r02", "scored", SOURCE, "run-1", "claude")
            ),
            "items/r02/item.json",
            "same run as r01",
        ),
        (
            lambda r: Layout(r).item_dir("r01").joinpath("answers.md").write_text("x"),
            "items/r01/answers.md",
            "unexpected file",
        ),
        (
            lambda r: write_defects(Layout(r).defects("r01"), defect_list(item="r02")),
            "items/r01/defects.json",
            "names r02",
        ),
        (
            lambda r: write_defects(Layout(r).defects("r01"), defect_list(entry("d02"))),
            "review-1.json",
            "lacks: d01",
        ),
        (
            lambda r: edit(
                Layout(r).defects("r01"), lambda d: d["entries"][1]["origin"].update(finding=7)
            ),
            "items/r01/defects.json",
            "a finding review-1 does not have",
        ),
        (
            lambda r: edit(
                Layout(r).defects("r01"), lambda d: d["entries"][1]["origin"].update(run_id="gone")
            ),
            "items/r01/defects.json",
            "no recorded review",
        ),
        (
            lambda r: edit(_judgment(r), lambda d: d.update(findings_digest=SHA)),
            "review-1.json",
            "other findings",
        ),
        (
            lambda r: edit(
                _judgment(r), lambda d: d["answers"][0]["value"].update(findings=[0, 3])
            ),
            "review-1.json",
            "a finding the review does not have",
        ),
        (
            lambda r: _judgment(r).rename(_judgment(r).with_name("other.json")),
            "other.json",
            "than its location",
        ),
        (
            lambda r: edit(Layout(r).judges, lambda d: d["judges"].pop("decider")),
            "judges.json",
            "missing decider",
        ),
        (
            lambda r: edit(Layout(r).judges, lambda d: d.update(format_version=2)),
            "judges.json",
            "format_version",
        ),
    ],
)
def test_the_check_names_each_problem_and_its_file(results_repo, breakage, file, message):
    breakage(results_repo)
    problems = check_reviews(results_repo).problems
    assert any(p.path.endswith(file) and message in p.message for p in problems), problems
    assert check(results_repo).exit_code == 1
