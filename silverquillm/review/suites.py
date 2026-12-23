"""Run tests on a Review Item in the network-less grader: its own suite, which is frozen as
the results every reviewer sees, and reproductions of single claims."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from silverquillm.karn.definition import KarnError
from silverquillm.karn.grader import (
    ContainerGrader,
    GraderError,
    SuiteOutcome,
    grader_for,
    legacy_grader,
)
from silverquillm.karn.records import KarnRunRecord

from .items import PytestResults, write_test_results
from .layout import Layout
from .staging import ReviewBenchmark, rebuilt_change

ORACLE = Path("data/test_oracle_workspace")
#: The trees a reproduction runs on. The baseline tells a defect the change introduced from
#: an inherited one; the oracle tells whether the test asks for the right behaviour.
TREES = ("implementation", "baseline", "oracle")


def item_grader(record: KarnRunRecord, reference: str | None = None) -> ContainerGrader:
    """The grader for the Python the implementation was graded on."""
    python = (record.run_metadata.get("grading_isolation") or {}).get("candidate_python")
    return legacy_grader(reference) if python is None else grader_for(python, reference)


GraderChoice = Callable[[KarnRunRecord], ContainerGrader]


def _run(outcome: SuiteOutcome) -> dict:
    return {
        "summary": outcome.summary,
        "tests": [
            {"test": t.test, "outcome": t.outcome, **({"message": t.message} if t.message else {})}
            for t in outcome.tests
        ],
    }


def freeze_test_results(
    benchmark: ReviewBenchmark,
    results_repo: Path,
    item_id: str,
    grader: GraderChoice = item_grader,
) -> PytestResults:
    """Run the item's own suite before and after its change, and write the results once."""
    path = Layout(results_repo).test_results(item_id)
    if path.exists():
        raise KarnError("review_test_results_exist:" + item_id)
    with rebuilt_change(benchmark, results_repo, item_id) as change:
        runner = grader(change.record)
        before = _run(runner.run_workspace_tests(change.before))
        after = _run(runner.run_workspace_tests(change.after))
    results = PytestResults(runner.image_id, before, after)
    try:
        write_test_results(path, results)
    except FileExistsError:
        # Another freeze finished while this one ran.
        raise KarnError("review_test_results_exist:" + item_id) from None
    return results


@dataclass(frozen=True)
class Reproduction:
    """One test file's outcome on each tree; a tree whose tests did not finish has a reason
    in ``unfinished`` and no outcomes, which settles nothing about the claim."""

    outcomes: dict[str, SuiteOutcome]
    unfinished: dict[str, str]

    def lines(self) -> list[str]:
        """One line per test with its outcome on each tree, then the failures' messages."""
        shown = [
            f"{tree}: did not finish ({reason}); this neither confirms nor refutes the claim"
            for tree, reason in self.unfinished.items()
        ]
        found = {
            tree: {test.test: test for test in outcome.tests}
            for tree, outcome in self.outcomes.items()
        }
        for name in sorted({name for tests in found.values() for name in tests}):
            states, messages = [], []
            for tree in TREES:
                test = found.get(tree, {}).get(name)
                state = "did not finish" if tree in self.unfinished else "not run"
                states.append(f"{tree} {test.outcome if test else state}")
                if test is not None and test.message:
                    messages.append(f"  {tree}: {test.message}")
            shown += [f"{name}: " + ", ".join(states), *messages]
        return shown


def reproduce(
    benchmark: ReviewBenchmark,
    results_repo: Path,
    item_id: str,
    test_file: Path,
    grader: GraderChoice = item_grader,
) -> Reproduction:
    """Run *test_file*, written against the Test Interface, on the implementation under review,
    on the code it started from and on the Test Oracle Workspace. It rules on nothing."""
    outcomes, unfinished = {}, {}
    # Together, since a claim that hangs takes the whole time limit on every tree it hangs on.
    with (
        rebuilt_change(benchmark, results_repo, item_id) as change,
        ThreadPoolExecutor(max_workers=len(TREES)) as pool,
    ):
        runner = grader(change.record)
        trees = (change.after, change.before, benchmark.reviewed.root / ORACLE)
        running = {
            name: pool.submit(runner.run_test_file, benchmark.reviewed, tree, Path(test_file))
            for name, tree in zip(TREES, trees, strict=True)
        }
        for name, future in running.items():
            try:
                outcomes[name] = future.result()
            except GraderError as error:
                if error.reason != "timeout" and not error.reason.startswith("tests_incomplete:"):
                    raise
                unfinished[name] = error.reason.removeprefix("tests_incomplete:")
    return Reproduction(outcomes, unfinished)
