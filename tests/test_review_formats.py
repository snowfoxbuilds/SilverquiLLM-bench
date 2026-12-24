"""The code review benchmark's files: strict formats, and the check over all of them.

Every implementation, finding and defect here is invented (ADR-027).
"""

from __future__ import annotations

import copy
import json
import os
import shutil
from dataclasses import replace
from pathlib import Path

import pytest
from click.testing import CliRunner

from silverquillm.cli import main
from silverquillm.karn.benchmark import load_benchmark
from silverquillm.karn.records import write_record
from silverquillm.karn.workspace_archive import archive_dir, archive_run, content_digest
from silverquillm.review import documents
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
    RunSource,
    StoredChange,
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
from silverquillm.review.stored_change import store_change

from .review_fixtures import add_card, as_review, invented_bench
from .test_monitor import CANDIDATE_HASH as SOURCE
from .test_monitor import IDENTITY, OTHER_HASH, OTHER_IDENTITY, valid_record

SHA = "sha256:" + "a" * 64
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
    "merged": {"into": ["d01"], "names_root_cause": True},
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
        **({"root_cause": "c" + entry_id[1:]} if status == "confirmed" else {}),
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
        "lists": {SHA: {}} if answers else {},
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

STORED = StoredChange("1" * 40, SHA, "2" * 40, SHA, SHA, "3.14.4")


def test_items_and_test_results_round_trip(tmp_path):
    item = ReviewItem(
        "p01", "practice", RunSource(SOURCE, "run-1"), "gpt", ("notes/plan.md", "progress.md")
    )
    write_item(tmp_path / "item.json", item)
    assert read_item(tmp_path / "item.json") == item and not item.scored
    results = PytestResults(SHA, suite("pass", "fail"), suite("pass", "pass", "error", "skip"))
    write_test_results(tmp_path / "results.json", results)
    assert read_test_results(tmp_path / "results.json") == results


@pytest.mark.parametrize("family", [None, "claude"])
def test_a_stored_change_round_trips(tmp_path, family):
    item = ReviewItem("p01", "practice", STORED, family)
    write_item(tmp_path / "item.json", item)
    assert read_item(tmp_path / "item.json") == item


def test_a_private_file_is_readable_by_its_owner_alone(tmp_path):
    path = tmp_path / "defects.json"
    write_defects(path, defect_list())
    assert path.stat().st_mode & 0o777 == 0o600
    path.chmod(0o644)
    write_defects(path, defect_list(entry("d01")))
    assert path.stat().st_mode & 0o777 == 0o600


def test_nothing_is_written_that_could_not_be_read_back(tmp_path, monkeypatch):
    path = tmp_path / "defects.json"
    longer = entry("d01")
    longer["claim"]["cause"] = "é" * 100
    write_defects(path, defect_list(longer))
    size = path.stat().st_size
    monkeypatch.setattr(documents, "MAX_FILE_BYTES", size)
    write_defects(path, defect_list(longer))
    assert read_defects(path).version == defect_list(longer).version
    kept = path.read_bytes()
    longer["claim"]["cause"] = "é" * 100 + "x"
    with pytest.raises(ReviewFormatError, match="larger than"):
        write_defects(path, defect_list(longer))
    assert path.read_bytes() == kept and [p.name for p in tmp_path.iterdir()] == [path.name]


@pytest.mark.parametrize(("item_id", "role"), [("p01", "scored"), ("r05", "practice")])
def test_an_item_keeps_its_id_when_it_changes_role(tmp_path, item_id, role):
    item = ReviewItem(item_id, role, RunSource(SOURCE, "run-1"), "gpt")
    write_item(tmp_path / "item.json", item)
    assert read_item(tmp_path / "item.json") == item and item.scored == (role == "scored")


@pytest.mark.parametrize(
    "changes",
    [
        {"role": "reserve"},
        {"id": "item-1"},
        {"implementer_family": "llama"},
        {"omitted_paths": ("b", "a")},
        {"omitted_paths": ("../secret",)},
        {"omitted_paths": ("/etc/passwd",)},
        {"source": RunSource("../x", "run-1")},
        {"implementer_family": None},
        {"source": STORED, "role": "scored"},
        {"source": STORED, "implementer_family": "llama"},
        {"source": replace(STORED, python="3.14")},
        {"source": replace(STORED, tree="../x")},
    ],
)
def test_an_invalid_item_is_never_written(tmp_path, changes):
    fields = {
        "id": "p01",
        "role": "practice",
        "source": RunSource(SOURCE, "run-1"),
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


def test_a_root_cause_changes_the_list_version_and_nothing_a_judge_was_asked():
    before, after = (defect_list(entry("d01", root_cause=cause)) for cause in ("c01", "c002"))
    assert after.entry("d01")["root_cause"] == "c002"
    assert before.listed["d01"].digest == after.listed["d01"].digest
    assert before.version != after.version


def test_every_entry_with_a_wrong_root_cause_is_named_at_once():
    missing = entry("d01")
    del missing["root_cause"]
    with pytest.raises(ReviewFormatError) as refused:
        defect_list(
            missing,
            entry("d02", root_cause="c1"),
            entry("d03", root_cause=None),
            entry("d04", root_cause="c07"),
            entry("d05", root_cause="c07"),
            entry("d06"),
            entry("d07", "pending", root_cause="c06"),
            entry("d08", "neutral", root_cause=None),
        )
    assert str(refused.value) == (
        "entries: d01 is missing root_cause; d02 has the invalid root_cause 'c1'; "
        "d03 has the invalid root_cause None; d07 is pending and must have no root_cause; "
        "d08 is neutral and must have no root_cause; d04, d05 share root_cause c07"
    )


def test_affected_cards_change_the_list_version_and_nothing_a_judge_was_asked():
    before = defect_list(entry("d01"), entry("d02", "false"))
    after = defect_list(entry("d01", affected_cards=["Ink Moth", "Paper Golem"]), before.entries[1])
    assert before.listed["d01"].digest == after.listed["d01"].digest
    assert before.version != after.version
    assert (before.without_affected_cards(), after.without_affected_cards()) == (["d01"], [])


@pytest.mark.parametrize(
    "cards",
    [
        None,
        [],
        [""],
        [7],
        "Paper Golem",
        ["Paper Golem", "Ink Moth"],
        ["Ink Moth", "Ink Moth"],
        ["Folded Sage // Crease", "folded  sage // crease"],
        ["Crease", "Folded Sage // Crease"],
    ],
)
def test_affected_cards_are_names_in_order_each_card_once(cards):
    with pytest.raises(ReviewFormatError, match=r"entries\[0\]\.affected_cards"):
        defect_list(entry("d01", affected_cards=cards))


@pytest.mark.parametrize("status", [status for status in OWN if status != "confirmed"])
def test_only_a_confirmed_entry_affects_cards(status):
    with pytest.raises(ReviewFormatError, match="unknown key 'affected_cards'"):
        defect_list(entry("d01"), entry("d02", status, affected_cards=["Paper Golem"]))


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
        [entry("d01"), entry("d02", "merged", names_root_cause="yes")],
        [entry("d01"), {k: v for k, v in entry("d02", "merged").items() if k[:5] != "names"}],
        [entry("d01"), entry("d02"), entry("d03", "split", names_root_cause=True)],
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
        *([entry("d01"), entry("d02", s, root_cause="c02")] for s in OWN if s != "confirmed"),
        [entry("d01", origin={"kind": "finding", "run_id": "review-1", "finding": 0})],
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
        answer("finding", 10, {"entries": ["d01"], "causes": [], "uncovered": []}),
        answer(
            "finding",
            2,
            {"entries": ["d01"], "causes": ["d01"], "uncovered": [{"claim": "x", "entry": "d02"}]},
        ),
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
        answer("finding", "d01", {"entries": ["d01"], "causes": [], "uncovered": []}),
        answer("finding", 1, {"entries": [], "causes": [], "uncovered": []}),
        answer("finding", 1, {"entries": ["d01"], "uncovered": []}),
        answer("finding", 1, {"entries": ["d01"], "causes": ["d02"], "uncovered": []}),
        answer(
            "finding", 1, {"entries": ["d01", "d02"], "causes": ["d02", "d01"], "uncovered": []}
        ),
        answer("finding", 1, {"reported": False, "findings": []}),
        answer("finding", 1, {"entries": ["d01"], "causes": [], "uncovered": []}, "third"),
    ],
)
def test_an_inconsistent_answer_is_refused(bad):
    with pytest.raises(ReviewFormatError):
        judgments_from_document(judgment_document(bad))


@pytest.mark.parametrize(
    "second",
    [
        Judge("judge-a", "1" * 64, "model-a", "claude"),
        Judge("judge-d", "4" * 64, "model-d", "claude"),
        Judge("judge-a", "1" * 64, "model-a", "gpt"),
        Judge("judge-e", "5" * 64, "model-e", "llama"),
    ],
)
def test_the_two_judges_are_independent(tmp_path, second):
    path = tmp_path / "judges.json"
    write_judges(path, JUDGES)
    assert read_judges(path) == JUDGES
    dependent = Judges(JUDGES.first, second, JUDGES.decider)
    with pytest.raises(ReviewFormatError):
        write_judges(path, dependent)
    assert read_judges(path) == JUDGES
    path.write_text(json.dumps(dependent.to_document()))
    with pytest.raises(ReviewFormatError):
        read_judges(path)


def test_a_judge_answers_a_question_once():
    once = answer("defect", "d01", {"reported": False, "findings": []})
    with pytest.raises(ReviewFormatError, match="twice"):
        judgments_from_document(judgment_document(once, once))


# --- The check ------------------------------------------------------------------------------


def archived_source(repo: Path, run_id: str, *, base="base", status="completed", **manifest):
    """A recorded run whose Workspace is archived as a run archives one."""
    run_dir = repo.parent / "runs" / run_id
    for name, text in (("snapshots/00000", base), ("workspace_final", base + " and more")):
        (run_dir / name / "engine").mkdir(parents=True)
        (run_dir / name / "engine" / "core.py").write_text(text)
    baseline, final = (run_dir / name for name in ("snapshots/00000", "workspace_final"))
    record = valid_record(run_id)
    record.manifest.update(manifest)
    metadata = record.run_metadata
    metadata["benchmark_input"] = {"workspace_digest": content_digest(baseline)}
    metadata["execution"]["status"] = status
    metadata["grading_source"] = {
        "selected": "workspace_final",
        "final": {"path": "workspace_final", "digest": content_digest(final)},
        "snapshots": [
            {"path": "snapshots/00000", "kind": "baseline", "retained": True, "errors": []}
        ],
    }
    write_record(repo, record)
    archive_run(repo, record, run_dir)


def recorded_review(repo: Path, run_id="review-1", *, item="r01", identity=IDENTITY) -> None:
    write_record(repo, as_review(valid_record(run_id, identity=identity), item, [FINDING]))


JUDGES = Judges(
    Judge("judge-a", "1" * 64, "model-a", "claude"),
    Judge("judge-b", "2" * 64, "model-b", "gpt"),
    Judge("judge-c", "3" * 64, "model-c", "claude"),
)


@pytest.fixture(scope="module")
def results_repo_template(tmp_path_factory) -> Path:
    """A Results Repo with one complete Review Item and one judged review of it, beside a
    bench checkout whose locked Workspace is the one the item's source started from."""
    repo = tmp_path_factory.mktemp("review") / "repo"
    repo.mkdir()
    archived_source(repo, "run-1", benchmark="fra-hard-v2")
    recorded_review(repo)
    invented_bench(repo.parent / "bench")
    layout = Layout(repo)
    write_item(
        layout.item("r01"), ReviewItem("r01", "scored", RunSource(SOURCE, "run-1"), "claude")
    )
    write_test_results(layout.test_results("r01"), PytestResults(SHA, suite("pass"), suite("fail")))
    found = {"kind": "finding", "candidate_hash": SOURCE, "run_id": "review-1", "finding": 0}
    write_defects(
        layout.defects("r01"), defect_list(entry("d01"), entry("d02", "pending", origin=found))
    )
    write_judges(layout.judges, JUDGES)
    write_judgments(
        layout.judgment(SOURCE, "review-1"),
        judgments_from_document(
            judgment_document(
                answer("defect", "d01", {"reported": True, "findings": [0]}),
                findings_digest=findings_digest([FINDING]),
            )
        ),
    )
    return repo


@pytest.fixture
def results_repo(results_repo_template, tmp_path) -> Path:
    shutil.copytree(results_repo_template.parent / "bench", tmp_path / "bench")
    return shutil.copytree(results_repo_template, tmp_path / "repo")


def check(repo: Path):
    locations = ["--results-repo", str(repo), "--bench-root", str(repo.parent / "bench")]
    return CliRunner().invoke(main, ["review", "check", *locations])


def problems_in(repo: Path) -> list:
    return check_reviews(repo, repo.parent / "bench").problems


def edit(path: Path, change) -> None:
    document = json.loads(path.read_text())
    change(document)
    path.write_text(json.dumps(document))


def test_a_consistent_repository_passes(results_repo):
    assert read_judges(Layout(results_repo).judges).decider.model == "model-c"
    result = check(results_repo)
    assert result.exit_code == 0, result.output
    assert "1 review items, 1 judged reviews, 0 problems" in result.output


def test_an_item_still_being_prepared_is_reported_and_no_problem(results_repo):
    Layout(results_repo).test_results("r01").unlink()
    result = check(results_repo)
    assert result.exit_code == 0
    assert "incomplete reviews/fra-review/items/r01/test-results.json" in result.output


def test_confirmed_entries_without_affected_cards_are_named_and_no_problem(results_repo):
    entries = [entry("d01"), entry("d02", "pending"), entry("d03")]
    write_defects(Layout(results_repo).defects("r01"), defect_list(*entries))
    result = check(results_repo)
    assert result.exit_code == 0, result.output
    assert (
        "incomplete reviews/fra-review/items/r01/defects.json: "
        "confirmed entries without affected_cards: d01, d03\n"
    ) in result.output


def test_an_affected_card_is_spelled_as_the_workspace_spells_it(results_repo):
    for number, name in ((1, "Folded Sage // Crease"), (2, "Paper Golem")):
        add_card(results_repo.parent / "bench", number, name)
    listed = [["Folded Sage // Crease", "Paper Golem"], ["Crease", "paper golem"], ["Paper Golem"]]
    entries = [entry(f"d0{n}", affected_cards=cards) for n, cards in enumerate(listed, 1)]
    path = Layout(results_repo).defects("r01")
    write_defects(path, defect_list(*entries))
    assert [p.message for p in problems_in(results_repo) if p.path.endswith(path.name)] == [
        "d02 affects no card of the Workspace: Crease; paper golem"
    ]


def test_a_repository_without_the_benchmark_is_refused(tmp_path):
    result = check(tmp_path)
    assert result.exit_code == 1 and "no reviews/fra-review" in result.output


def test_an_absent_directory_is_no_problem(results_repo):
    shutil.rmtree(Layout(results_repo).items)
    shutil.rmtree(Layout(results_repo).judgments)
    assert check(results_repo).exit_code == 0


def test_a_finding_is_looked_up_in_the_record_its_origin_names(results_repo):
    recorded_review(results_repo, item="r09", identity=OTHER_IDENTITY)
    assert problems_in(results_repo) == []
    shutil.rmtree(results_repo / "results" / SOURCE / "review-1")
    problems = problems_in(results_repo)
    assert any("d02 comes from review-1, which is no recorded" in p.message for p in problems)


def test_every_item_is_rebuilt_from_its_own_archive(results_repo):
    _another_item(results_repo)
    assert problems_in(results_repo) == []
    (_archive(results_repo, "run-2") / "workspace.patch").unlink()
    assert [p.path for p in problems_in(results_repo)] == ["reviews/fra-review/items/r02/item.json"]


def test_sources_sharing_a_wrong_baseline_are_both_refused(results_repo):
    shutil.rmtree(Layout(results_repo).item_dir("r01"))
    shutil.rmtree(Layout(results_repo).judgments)
    _another_item(results_repo, 2, base="other")
    _another_item(results_repo, 3, base="other")
    found = {(p.path[-len("r02/item.json") :], p.message) for p in problems_in(results_repo)}
    assert found == {
        (f"{item}/item.json", message)
        for item in ("r02", "r03")
        for message in (
            "the source did not start from the locked Workspace",
            "the source's archive has a baseline other than the locked Workspace",
        )
    }


def test_the_host_configuration_names_both_checkouts(results_repo, tmp_path, monkeypatch):
    bench = (tmp_path / "bench").rename(tmp_path / "elsewhere")
    config = tmp_path / "config" / "silverquillm" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text(f'results_repo = "{results_repo}"\nbench_root = "{bench}"\n')
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.delenv("SILVERQUILLM_RESULTS_REPO", raising=False)
    result = CliRunner().invoke(main, ["review", "check"])
    assert result.exit_code == 0, result.output


def test_items_are_never_passed_without_the_locked_workspace(results_repo, tmp_path):
    shutil.rmtree(tmp_path / "bench" / "benchmarks")
    result = check(results_repo)
    assert result.exit_code == 1
    assert "no usable fra-hard-v2 Workspace in the bench checkout" in result.output
    shutil.rmtree(Layout(results_repo).items)
    shutil.rmtree(Layout(results_repo).judgments)
    assert check(results_repo).exit_code == 0


def _archive(repo: Path, run_id: str = "run-1") -> Path:
    return archive_dir(repo, SOURCE, run_id)


def _another_item(repo: Path, number: int = 2, **source) -> None:
    item, run_id = f"r0{number}", f"run-{number}"
    archived_source(repo, run_id, **{"benchmark": "fra-hard-v2", **source})
    write_item(
        Layout(repo).item(item), ReviewItem(item, "scored", RunSource(SOURCE, run_id), "gpt")
    )


def _stored_item(repo: Path, number: int = 1, text: str = "changed") -> Path:
    """A practice item kept as a stored change; its patch."""
    reviewed = load_benchmark(repo.parent / "bench", "fra-hard-v2")
    final = repo.parent / f"final-{number}"
    shutil.copytree(reviewed.root / "workspace", final)
    (final / "engine" / "core.py").write_text(text)
    item = f"p0{number}"
    store_change(reviewed, repo, item, final, "3.14.4")
    return Layout(repo).change(item)


def test_an_item_kept_as_a_stored_change_passes(results_repo):
    _stored_item(results_repo)
    result = check(results_repo)
    assert result.exit_code == 0, result.output
    assert "2 review items, 1 judged reviews, 0 problems" in result.output


def _other_baseline(repo: Path) -> None:
    _stored_item(repo)
    edit(
        Layout(repo).item("p01"),
        lambda d: d["source"]["baseline"].update(content_digest=SHA),
    )


def _locked_file(repo: Path) -> Path:
    locked = load_benchmark(repo.parent / "bench", "fra-hard-v2").root / "workspace"
    return next(path for path in sorted(locked.rglob("*")) if path.is_file())


def _executable_in_its_baseline(repo: Path) -> None:
    """An item from a Workspace that differs from the locked one in one executable bit."""
    _locked_file(repo).chmod(0o755)
    _stored_item(repo)
    _locked_file(repo).chmod(0o644)


def _replaced_by_a_file(directory: Path) -> None:
    shutil.rmtree(directory)
    directory.write_text("")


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
            lambda r: (_archive(r) / "workspace.json").unlink(),
            "items/r01/item.json",
            "no readable Workspace Archive",
        ),
        (
            lambda r: shutil.rmtree(r / "results" / SOURCE / "run-1"),
            "items/r01/item.json",
            "no readable Run Record",
        ),
        (
            lambda r: (_archive(r) / "workspace.patch").unlink(),
            "items/r01/item.json",
            "cannot be rebuilt",
        ),
        (
            lambda r: (_archive(r) / "workspace.patch").write_bytes(b"damaged"),
            "items/r01/item.json",
            "cannot be rebuilt: workspace_patch_digest_mismatch",
        ),
        (
            lambda r: next((r / "baselines").iterdir()).write_bytes(b"bundle"),
            "items/r01/item.json",
            "cannot be rebuilt",
        ),
        (
            lambda r: edit(
                _archive(r) / "workspace.json", lambda d: d["baseline"].update(content_digest=SHA)
            ),
            "items/r01/item.json",
            "a baseline other than the locked Workspace",
        ),
        (
            lambda r: _another_item(r, benchmark="hob-medium"),
            "items/r02/item.json",
            "not a fra-hard-v2 run",
        ),
        (
            lambda r: _another_item(r, status="deadline"),
            "items/r02/item.json",
            "did not complete",
        ),
        (
            lambda r: _another_item(r, base="other"),
            "items/r02/item.json",
            "did not start from the locked Workspace",
        ),
        (
            lambda r: edit(
                r / "results" / SOURCE / "run-1" / "manifest.json",
                lambda d: d["run_metadata"].update(benchmark_input=["staged"]),
            ),
            "items/r01/item.json",
            "no readable benchmark_input",
        ),
        (
            lambda r: _replaced_by_a_file(Layout(r).items),
            "fra-review/items",
            "must be a directory",
        ),
        (
            lambda r: _replaced_by_a_file(Layout(r).judgments),
            "fra-review/judgments",
            "must be a directory",
        ),
        (
            lambda r: write_item(
                Layout(r).item("r02"),
                ReviewItem("r02", "scored", RunSource(SOURCE, "run-1"), "claude"),
            ),
            "items/r02/item.json",
            "same run as r01",
        ),
        (
            lambda r: _stored_item(r).write_bytes(b"damaged"),
            "items/p01/item.json",
            "cannot be rebuilt: workspace_patch_digest_mismatch",
        ),
        (
            lambda r: _stored_item(r).unlink(),
            "items/p01/item.json",
            "cannot be rebuilt: review_item_change_unavailable",
        ),
        (
            lambda r: _locked_file(r).chmod(0o755),
            "items/r01/item.json",
            "a baseline other than the locked Workspace",
        ),
        (
            _executable_in_its_baseline,
            "items/p01/item.json",
            "review_item_not_from_the_locked_workspace",
        ),
        (
            _other_baseline,
            "items/p01/item.json",
            "review_item_not_from_the_locked_workspace",
        ),
        (
            lambda r: (_stored_item(r), _stored_item(r, 2)),
            "items/p02/item.json",
            "same change as p01",
        ),
        (
            lambda r: Layout(r).change("r01").write_text("x"),
            "items/r01/change.patch",
            "unexpected file",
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
                Layout(r).defects("r01"),
                lambda d: d["entries"][1]["origin"].update(candidate_hash=OTHER_HASH),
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
    problems = problems_in(results_repo)
    assert any(p.path.endswith(file) and message in p.message for p in problems), problems
    assert check(results_repo).exit_code == 1
