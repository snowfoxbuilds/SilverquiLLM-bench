"""Suites the grader runs to be shown or compared, never scored: a Workspace's own tests and
one host-supplied test file (ADR-013)."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from silverquillm import evaluator
from silverquillm.evaluator import FAILURE_MESSAGE_BUDGET, FAILURE_MESSAGE_LIMIT
from silverquillm.karn.grader import (
    ENVIRONMENT,
    MAX_EVALUATION_BYTES,
    GraderError,
    NodeOutcome,
    suite_from_json,
)

from .grader_fixtures import LocalDocker, local_grader
from .test_karn_grader import mounts, valid_evaluation

SUITE = """
import pytest

@pytest.fixture
def broken(): raise RuntimeError("no setup")

@pytest.fixture
def leaky():
    yield
    raise RuntimeError("no teardown")

def test_passes(): print("noise")
def test_fails(): assert 1 == 2, "one is not two"
def test_setup(broken): pass
def test_teardown(leaky): pass
def test_fails_then_teardown(leaky): assert False
@pytest.mark.skip
def test_skipped(): pass
@pytest.mark.xfail
def test_expected_failure(): assert False
"""


def make_workspace(root):
    workspace = root / "workspace"
    (workspace / "engine_tests/zones").mkdir(parents=True)
    (workspace / "pytest.ini").write_text(
        "[pytest]\npython_files = test_*.py tests.py\naddopts = --import-mode=importlib\n"
    )
    (workspace / "engine_tests/test_suite.py").write_text(SUITE)
    (workspace / "engine_tests/zones/test_suite.py").write_text("def test_passes(): pass\n")
    (workspace / "engine_tests/test_unimportable.py").write_text("import absent_module\n")
    (workspace / "engine_tests/test_module_skip.py").write_text(
        "import pytest\npytest.skip('later', allow_module_level=True)\n"
    )
    return workspace


def test_a_workspaces_whole_suite_reports_every_test_by_its_path(tmp_path):
    workspace, docker = make_workspace(tmp_path), LocalDocker()
    result = local_grader(docker=docker).run_workspace_tests(workspace)
    suite = "engine_tests/test_suite.py::"
    assert {test.test: test.outcome for test in result.tests} == {
        suite + "test_passes": "pass",
        suite + "test_fails": "fail",
        suite + "test_setup": "error",
        suite + "test_teardown": "error",
        suite + "test_fails_then_teardown": "fail",
        suite + "test_skipped": "skip",
        suite + "test_expected_failure": "skip",
        "engine_tests/zones/test_suite.py::test_passes": "pass",
        "engine_tests/test_unimportable.py": "error",
        "engine_tests/test_module_skip.py": "skip",
    }
    assert result.summary == {"passed": 2, "failed": 2, "skipped": 3, "errors": 3}
    messages = {test.test: test.message for test in result.tests if test.message}
    assert "one is not two" in messages[suite + "test_fails"]
    assert "no setup" in messages[suite + "test_setup"]
    assert "absent_module" in messages["engine_tests/test_unimportable.py"]
    assert {t.outcome for t in result.tests if t.message} == {"fail", "error"}

    (run,) = docker.runs
    selected = dict(run["options"])
    assert selected["--network"] == "none" and selected["--cap-drop"] == "ALL"
    assert dict(v.split("=", 1) for k, v in run["options"] if k == "--env") == ENVIRONMENT
    assert all(readonly for _, _, readonly in mounts(run))
    assert {target for _, target, _ in mounts(run)} == {
        "/opt/sq/silverquillm",
        "/grade/job.json",
        "/grade/workspace",
    }
    assert not list(workspace.rglob("__pycache__")), "the suite runs on a copy"


@pytest.mark.parametrize(
    ("code", "timeout", "reason"),
    [
        ("import os\ndef test_exits(): os._exit(0)\n", 60, "pytest_exited"),
        ("import pytest\ndef test_exits(): pytest.exit('done', returncode=0)\n", 60, "pytest_exited"),
        ("import time\ndef test_hangs(): time.sleep(60)\n", 2, "timeout"),
    ],
)
def test_a_suite_cut_short_is_an_error_and_never_a_partial_result(tmp_path, code, timeout, reason):
    workspace = make_workspace(tmp_path)
    (workspace / "engine_tests/test_zz_last.py").write_text(code)
    with pytest.raises(GraderError) as refused:
        local_grader().run_workspace_tests(workspace, timeout=timeout)
    assert refused.value.reason == "tests_incomplete:" + reason


THIN = """
def test_1(): pass
def test_2(): assert False
def test_3(): pass
"""


@pytest.mark.parametrize(
    ("addopts", "reason"),
    [
        ("-x", "stopped_early"),
        ("--maxfail=1", "stopped_early"),
        ("-k test_3", "tests_deselected"),
        ("-k no_such_test", "tests_deselected"),
        ("-m slow", "tests_deselected"),
        ("--deselect tests/test_a.py::test_1", "tests_deselected"),
        ("--co", "tests_not_run"),
        ("--fixtures", "tests_not_run"),
        ("--setup-only", "tests_not_run"),
        ("-q", None),
    ],
)
@pytest.mark.parametrize("unimportable", [False, True])
def test_a_workspace_configuration_cannot_thin_its_suite_unseen(
    tmp_path, addopts, reason, unimportable
):
    workspace = tmp_path / "workspace"
    (workspace / "tests").mkdir(parents=True)
    (workspace / "pytest.ini").write_text(f"[pytest]\naddopts = {addopts}\n")
    (workspace / "tests/test_a.py").write_text(THIN)
    if unimportable:
        (workspace / "tests/test_b.py").write_text("import absent_module\n")
    if reason is None:
        result = local_grader().run_workspace_tests(workspace)
        assert result.summary["passed"] == 2 and result.summary["failed"] == 1
        assert result.summary["errors"] == unimportable
        return
    with pytest.raises(GraderError) as refused:
        local_grader().run_workspace_tests(workspace)
    assert refused.value.reason == "tests_incomplete:" + reason


@pytest.mark.parametrize(
    ("configuration", "expected"),
    [
        ("testpaths = tests", {"tests/test_a.py::test_1": "pass"}),
        ("", {"tests/test_a.py::test_1": "pass", "test_outside.py::test_outside": "fail"}),
    ],
)
def test_a_workspaces_configured_test_paths_decide_what_runs(tmp_path, configuration, expected):
    workspace = tmp_path / "workspace"
    (workspace / "tests").mkdir(parents=True)
    (workspace / "pytest.ini").write_text(f"[pytest]\n{configuration}\n")
    (workspace / "tests/test_a.py").write_text("def test_1(): pass\n")
    (workspace / "test_outside.py").write_text("def test_outside(): assert False\n")
    result = local_grader().run_workspace_tests(workspace)
    assert {test.test: test.outcome for test in result.tests} == expected


def test_a_deselection_inside_the_configured_test_paths_is_refused(tmp_path):
    workspace = tmp_path / "workspace"
    (workspace / "tests").mkdir(parents=True)
    (workspace / "pytest.ini").write_text("[pytest]\ntestpaths = tests\naddopts = -k test_3\n")
    (workspace / "tests/test_a.py").write_text(THIN)
    with pytest.raises(GraderError, match="tests_incomplete:tests_deselected"):
        local_grader().run_workspace_tests(workspace)


def test_a_conftest_that_stops_the_session_is_refused(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "pytest.ini").write_text("[pytest]\n")
    (workspace / "test_a.py").write_text(THIN)
    (workspace / "conftest.py").write_text(
        "def pytest_runtest_logfinish(nodeid, location): SESSION.shouldstop = 'enough'\n"
        "def pytest_sessionstart(session):\n    global SESSION\n    SESSION = session\n"
    )
    with pytest.raises(GraderError, match="tests_incomplete:stopped_early"):
        local_grader().run_workspace_tests(workspace)


def test_scored_suites_neither_load_nor_report_the_whole_session_check(tmp_path, monkeypatch):
    written = []
    original = evaluator._generate_report_plugin
    monkeypatch.setattr(
        evaluator, "_generate_report_plugin", lambda *a: written.append(original(*a)) or written[-1]
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "pytest.ini").write_text("[pytest]\naddopts = -x\n")
    (workspace / "test_a.py").write_text(THIN)
    run = evaluator._run_pytest(
        workspace, [], capture_test_nodes=True, isolated_workspace=workspace, suite_dir="."
    )
    assert "_deselected" not in written[0] and run.report.not_whole is None
    assert not run.ended_early
    assert [node["outcome"] for node in run.report.nodes] == ["pass", "fail"]


def test_a_test_file_ignores_configuration_planted_above_it(tmp_path, monkeypatch):
    _, oracle, _, test_file = make_benchmark(tmp_path)
    interface = oracle / "test_interface.py"
    planted = tmp_path / "scratch"
    planted.mkdir()
    (planted / "pytest.ini").write_text("[pytest]\naddopts = --no-such-option\n")
    (planted / "conftest.py").write_text("raise RuntimeError('planted')\n")
    monkeypatch.setattr(evaluator.tempfile, "tempdir", str(planted))
    result = evaluator.run_test_file(test_file, oracle, interface, timeout=60)
    assert result["incomplete"] is None
    assert {outcome for _, outcome in result["tests"]} == {"pass"}


def make_benchmark(root, *, table=True):
    oracle = root / "benchmarks/example/data/test_oracle_workspace"
    for directory, value in ((oracle, "right"), (root / "candidate", "wrong")):
        (directory / "cards/fdn/fdn_1").mkdir(parents=True)
        (directory / "cards/fdn/fdn_1/card_impl.py").write_text(f"VALUE = {value!r}\n")
    (oracle / "test_interface.py").write_text("HOST = True\n")
    if table:
        (oracle / "table.py").write_text("HOST = True\n")
    candidate = root / "candidate"
    for name in ("test_interface.py", "table.py"):
        (candidate / name).write_text("HOST = False\n")
    (candidate / "conftest.py").write_text("raise RuntimeError('the candidate took part')\n")
    (candidate / "pytest.ini").write_text("[pytest]\naddopts = --no-such-option\n")
    test_file = root / "reproduction.py"
    test_file.write_text(
        "import table, test_interface\n"
        "from cards.fdn.fdn_1.card_impl import VALUE\n"
        "def test_support(): assert table.HOST and test_interface.HOST\n"
        "def test_value(): assert VALUE == 'right'\n"
    )
    benchmark = SimpleNamespace(root=root / "benchmarks/example", target_set="fdn")
    return benchmark, oracle, candidate, test_file


def test_a_test_file_runs_on_both_workspaces_with_only_the_hosts_support(tmp_path):
    benchmark, oracle, candidate, test_file = make_benchmark(tmp_path)
    docker = LocalDocker()
    grader = local_grader(docker=docker)
    on_oracle = grader.run_test_file(benchmark, oracle, test_file)
    on_candidate = grader.run_test_file(benchmark, candidate, test_file)
    outcomes = [{t.test: t.outcome for t in r.tests} for r in (on_oracle, on_candidate)]
    assert outcomes == [
        {"tests.py::test_support": "pass", "tests.py::test_value": "pass"},
        {"tests.py::test_support": "pass", "tests.py::test_value": "fail"},
    ]
    support = "/opt/sq/benchmarks/example/data/test_oracle_workspace/"
    for run in docker.runs:
        assert all(readonly for _, _, readonly in mounts(run))
        assert {target for _, target, _ in mounts(run)} == {
            "/opt/sq/silverquillm",
            "/grade/job.json",
            "/grade/workspace",
            "/grade/tests.py",
            support + "test_interface.py",
            support + "table.py",
        }


def test_a_test_file_that_cannot_run_as_asked_is_refused(tmp_path):
    benchmark, oracle, _, test_file = make_benchmark(tmp_path)
    grader = local_grader()
    with pytest.raises(GraderError, match="test_file_unavailable"):
        grader.run_test_file(benchmark, oracle, tmp_path / "absent.py")
    test_file.write_text("VALUE = 1\n")
    with pytest.raises(GraderError, match="no_tests_reported"):
        grader.run_test_file(benchmark, oracle, test_file)
    (oracle / "table.py").unlink()
    with pytest.raises(GraderError, match="test_interface_unavailable"):
        grader.run_test_file(benchmark, oracle, test_file)
    (oracle / "test_interface.py").unlink()
    with pytest.raises(GraderError, match="test_interface_unavailable"):
        grader.run_test_file(benchmark, oracle, test_file)


def valid_suite() -> dict:
    return {
        "incomplete": None,
        "tests": [["a.py::test_a", "pass"], ["a.py::test_b", "fail"], ["b.py", "error"]],
        "messages": {"a.py::test_b": "assert 1 == 2"},
    }


def test_a_valid_suite_round_trips():
    result = suite_from_json(json.dumps(valid_suite()).encode())
    assert result.tests[1] == NodeOutcome("a.py::test_b", "fail", "assert 1 == 2")
    assert result.summary == {"passed": 1, "failed": 1, "skipped": 0, "errors": 1}


@pytest.mark.parametrize(
    "mutate",
    [
        lambda v: v.update(extra=1),
        lambda v: v.pop("incomplete"),
        lambda v: v.update(incomplete="maybe"),
        lambda v: v.update(incomplete=[]),
        lambda v: v.update(incomplete="timeout"),
        lambda v: v.update(tests=[], messages={}),
        lambda v: v.update(tests={"a.py::test_a": "pass"}),
        lambda v: v["tests"].append(["a.py::test_a", "fail"]),
        lambda v: v["tests"].append(["c.py::test_c", "ok"]),
        lambda v: v["tests"].append(["c.py::test_c", ["pass"]]),
        lambda v: v["tests"].append(["c.py::test_c"]),
        lambda v: v["tests"].append([7, "pass"]),
        lambda v: v["tests"].append(["", "pass"]),
        lambda v: v["tests"].append(["c.py::a\nd.py::b", "pass"]),
        lambda v: v["tests"].append(["\ud800", "pass"]),
        lambda v: v["tests"].append(["x" * 1001, "pass"]),
        lambda v: v.update(messages=[]),
        lambda v: v["messages"].update({"a.py::test_a": "a pass has no message"}),
        lambda v: v["messages"].update({"absent": "x"}),
        lambda v: v["messages"].update({"b.py": ""}),
        lambda v: v["messages"].update({"b.py": 1}),
        lambda v: v["messages"].update({"b.py": "two\nlines"}),
        lambda v: v["messages"].update({"b.py": "x" * (FAILURE_MESSAGE_LIMIT + 1)}),
    ],
)
def test_suite_output_of_the_wrong_shape_is_refused(mutate):
    value = valid_suite()
    mutate(value)
    with pytest.raises(GraderError):
        suite_from_json(json.dumps(value).encode())


def test_messages_over_the_budget_are_refused():
    names = [f"a.py::test_{index}" for index in range(FAILURE_MESSAGE_BUDGET // 200)]
    value = {
        "incomplete": None,
        "tests": [[name, "fail"] for name in names],
        "messages": dict.fromkeys(names, "x" * FAILURE_MESSAGE_LIMIT),
    }
    with pytest.raises(GraderError, match="evaluation_invalid_failure_messages"):
        suite_from_json(json.dumps(value).encode())


def test_an_evaluation_is_never_accepted_as_a_suite():
    with pytest.raises(GraderError, match="evaluation_invalid_shape"):
        suite_from_json(json.dumps(valid_evaluation()).encode())


def test_thousands_of_failing_tests_fit_the_evaluation_cap(tmp_path):
    workspace = make_workspace(tmp_path)
    (workspace / "engine_tests/test_many.py").write_text(
        "import pytest\n"
        "@pytest.mark.parametrize('case', range(4000))\n"
        "def test_a_characteristic_defining_ability_applies_in_its_own_layer(case):\n"
        "    assert False, 'x' * 1000\n"
    )
    result = local_grader().run_workspace_tests(workspace)
    assert result.summary["failed"] == 4002
    document = json.dumps([[t.test, t.outcome] for t in result.tests])
    assert len(document) + FAILURE_MESSAGE_BUDGET < MAX_EVALUATION_BYTES
    assert 0 < sum(t.message is not None for t in result.tests) < 4002
