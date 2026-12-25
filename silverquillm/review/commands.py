"""The ``silverquillm review`` commands."""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

import click

from silverquillm.karn.commands import (
    BENCH_ROOT_OPTION,
    RESULTS_DIR_OPTION,
    RESULTS_REPO_OPTION,
    STATE_ROOT_OPTION,
)
from silverquillm.karn.definition import KarnError
from silverquillm.karn.host import DockerHost
from silverquillm.karn.interruption import terminate_as_interrupt

from .items import FAMILIES

BUILD = click.Path(exists=True, file_okay=False, path_type=Path)


@click.group()
def review():
    """The code review benchmark: its Review Items, Defect Lists and judging."""


@review.command("check")
@RESULTS_REPO_OPTION
@BENCH_ROOT_OPTION
def check_command(results_repo, bench_root):
    """Check the code review files in the results repo, alone and against what they name.

    The bench checkout tells which Workspace the reviewed runs must have started from.
    Prints each problem with its file and exits 1 on any. A Review Item still without its
    test results or Defect List is reported and is no problem, and so are confirmed entries
    without `affected_cards`, though no score can be derived until they have them.
    """
    from .check import check_reviews

    try:
        report = check_reviews(results_repo, bench_root)
    except KarnError as error:
        raise click.ClickException(str(error)) from None
    for problem in report.problems:
        click.echo(f"{problem.path}: {problem.message}", err=True)
    for lacking in report.incomplete:
        click.echo(f"incomplete {lacking.path}: {lacking.message}")
    click.echo(
        f"{report.items} review items, {report.judgments} judged reviews, "
        f"{len(report.problems)} problems"
    )
    if report.problems:
        raise click.exceptions.Exit(1)


GRADER_IMAGE_OPTION = click.option(
    "--grader-image",
    default=None,
    envvar="SILVERQUILLM_GRADER_IMAGE",
    help="Local grader image to use instead of the one for the implementation's Python.",
)


@review.command("stage")
@click.argument("item")
@click.argument("destination", type=click.Path(path_type=Path), metavar="DEST")
@click.option(
    "--findings-path",
    default="/output/findings.json",
    show_default=True,
    help="Where the printed prompt sends the Findings; a run takes it from its construct.",
)
@click.option("--prompt", "show_prompt", is_flag=True, help="Print the prompt instead.")
@BENCH_ROOT_OPTION
@RESULTS_REPO_OPTION
def stage_command(item, destination, findings_path, show_prompt, bench_root, results_repo):
    """Stage Review Item ITEM into the new directory DEST, as a reviewer's Workspace.

    Prints the run's benchmark input as JSON; a campaign on the item needs its
    workspace_digest.
    """
    from .staging import load_review_benchmark, stage_review

    try:
        prompt, staged = stage_review(
            load_review_benchmark(bench_root), results_repo, item, destination, findings_path
        )
    except KarnError as error:
        raise click.ClickException(str(error)) from None
    click.echo(prompt if show_prompt else json.dumps(staged, sort_keys=True))


@review.command("store-change")
@click.argument("item")
@click.argument(
    "implementation", type=click.Path(exists=True, file_okay=False, path_type=Path), metavar="DIR"
)
@click.option(
    "--python",
    required=True,
    metavar="X.Y.Z",
    help="The Python to run the implementation's tests on.",
)
@click.option(
    "--family",
    type=click.Choice(FAMILIES),
    default=None,
    help="The model family that wrote it; omitted when it is not known.",
)
@BENCH_ROOT_OPTION
@RESULTS_REPO_OPTION
def store_change_command(item, implementation, python, family, bench_root, results_repo):
    """Make DIR, a finished Workspace no recorded run holds, the new practice Review Item ITEM.

    Writes ITEM's item.json and change.patch, its diff from the reviewed benchmark's Workspace.
    An item made this way is never scored. Its test results and Defect List come next, as for
    any other item.
    """
    from .staging import load_review_benchmark
    from .stored_change import store_change

    try:
        made = store_change(
            load_review_benchmark(bench_root).reviewed,
            results_repo,
            item,
            implementation,
            python,
            family,
        )
    except KarnError as error:
        raise click.ClickException(str(error)) from None
    click.echo(json.dumps(made.to_document(), sort_keys=True))


@review.command("test-results")
@click.argument("item")
@GRADER_IMAGE_OPTION
@BENCH_ROOT_OPTION
@RESULTS_REPO_OPTION
def test_results_command(item, grader_image, bench_root, results_repo):
    """Run ITEM's own test suite before and after its change, and write test-results.json.

    The suite runs in the network-less grader. Every reviewer sees these results, so they are
    written once and an existing file is never replaced.
    """
    from .staging import load_review_benchmark
    from .suites import freeze_test_results, item_grader

    try:
        results = freeze_test_results(
            load_review_benchmark(bench_root),
            results_repo,
            item,
            lambda python: item_grader(python, grader_image),
        )
    except KarnError as error:
        raise click.ClickException(str(error)) from None
    click.echo(
        json.dumps(
            {"before": results.before["summary"], "after": results.after["summary"]},
            sort_keys=True,
        )
    )


@review.command("reproduce")
@click.argument("item")
@click.argument("test_file", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@GRADER_IMAGE_OPTION
@BENCH_ROOT_OPTION
@RESULTS_REPO_OPTION
def reproduce_command(item, test_file, grader_image, bench_root, results_repo):
    """Run TEST_FILE on ITEM's implementation, on its baseline and on the Test Oracle Workspace.

    TEST_FILE is written against the reviewed benchmark's Test Interface, and imports a card
    as cards.<set>.<card>.card_impl. Prints each test's three outcomes, for an entry's
    evidence. A card the change implements is only a stub in the baseline: a failure there does
    not show an inherited defect, and a test can also pass on a stub. For any other card the
    baseline tells an inherited defect from a new one. A tree on which the tests do not finish settles nothing, and no Defect List is
    changed.
    """
    from .staging import load_review_benchmark
    from .suites import item_grader, reproduce

    try:
        reproduction = reproduce(
            load_review_benchmark(bench_root),
            results_repo,
            item,
            test_file,
            lambda python: item_grader(python, grader_image),
        )
    except KarnError as error:
        raise click.ClickException(str(error)) from None
    for line in reproduction.lines():
        click.echo(line)


@review.command("judge")
@click.option(
    "--run", "runs", multiple=True, metavar="RUN_ID", help="Run id or prefix; repeatable."
)
@click.option("--item", "items", multiple=True, metavar="ID", help="Review Item; repeatable.")
@click.option("--first-build", required=True, type=BUILD, help="Build output of the first judge.")
@click.option("--second-build", required=True, type=BUILD, help="Build output of the second judge.")
@click.option("--decider-build", required=True, type=BUILD, help="Build output of the decider.")
@click.option(
    "--budget-seconds",
    type=click.IntRange(min=1),
    default=4 * 60 * 60,
    show_default=True,
    help="Time limit of one judge container; the answers it gave by then are kept.",
)
@BENCH_ROOT_OPTION
@RESULTS_DIR_OPTION
@RESULTS_REPO_OPTION
@STATE_ROOT_OPTION
def judge_command(
    runs, items, first_build, second_build, decider_build, budget_seconds, bench_root,
    results_dir, results_repo, state_root,
):  # fmt: skip
    """Match recorded reviews' Findings with the Defect Lists, asking only what is missing.

    Answers go to judgments/ in the results repo, and a claim no entry covers becomes a
    pending entry, unless the benchmark is Released. Exits 1 while a review still lacks an
    answer; run it again to ask what is left.

    Do not edit a Defect List while this runs: an edit saved as it writes the list is lost.

    Only reviews that count in a score are judged: executed (completed or deadline), not
    excluded, with valid Findings. The others are counted by reason, and naming one with
    --run is refused.
    """
    from .judge_host import JudgeContainers, load_judges
    from .judging import benchmark_tier, judge_reviews
    from .judgments import read_judges
    from .layout import Layout
    from .prompts import MAX_UNCOVERED

    def say(message):
        click.echo(message, err=True)

    builds = {"first": first_build, "second": second_build, "decider": decider_build}
    host = DockerHost(plugin_cache=Path(state_root).resolve() / "plugins")
    try:
        with terminate_as_interrupt():
            tier = benchmark_tier(bench_root)
            in_use = read_judges(Layout(results_repo).judges)
            judging = JudgeContainers(
                load_judges(in_use, builds, host=host),
                state_root=state_root,
                results_dir=results_dir,
                results_repo=results_repo,
                host=host,
                budget_seconds=budget_seconds,
                report=say,
            )
            report = judge_reviews(
                results_repo,
                judging,
                in_use=in_use,
                tier=tier,
                runs=runs,
                items=items,
                report=say,
            )
    except (KarnError, OSError) as error:
        raise click.ClickException(str(error)) from None
    except KeyboardInterrupt:
        click.echo("judging interrupted; the answers given are kept, run it again", err=True)
        raise click.exceptions.Exit(130) from None
    for problem in report.problems:
        say(problem)
    for reason, count in sorted(Counter(row.reason for row in report.left_out).items()):
        click.echo(f"left out {count} reviews: {reason}")
    for item, entries in sorted(report.opened.items()):
        click.echo(f"{item}: opened {', '.join(entries)}")
    for run_id, lacking in sorted(report.incomplete.items()):
        click.echo(
            f"incomplete {run_id}: {len(lacking.missing)} answers missing, "
            f"{len(lacking.unopened)} findings with claims not yet entered"
            + "".join(
                f"; finding {index} would have more than {MAX_UNCOVERED} entries, none was opened"
                for index in lacking.full
            )
        )
    click.echo(
        f"{report.answered} answers, {len(report.complete)} reviews fully judged, "
        f"{len(report.incomplete)} incomplete"
    )
    if report.incomplete:
        raise click.exceptions.Exit(1)


@review.command("score")
@click.option(
    "--candidate",
    "candidates",
    multiple=True,
    metavar="HASH",
    help="Candidate hash or prefix; repeatable.",
)
@click.option(
    "--run", "runs", multiple=True, metavar="RUN_ID", help="Run id or prefix; repeatable."
)
@click.option(
    "--reviews", "each", is_flag=True, help="Also print every review's own Review Counts."
)
@BENCH_ROOT_OPTION
@RESULTS_REPO_OPTION
def score_command(candidates, runs, each, bench_root, results_repo):
    """Print each candidate's Review F1 over the Review Set, one JSON line each.

    One line covers one candidate at one execution budget. The score is derived from the Run
    Records, the judges' answers and the current Defect Lists, never stored; a line without
    one says why. A Review Item or Defect List that cannot be read, or a selected run
    without a readable record, stops the command and is named.

    `review_f1` is the headline, the harmonic mean of `recall` and `precision`; `review_f0_5`
    is the same with more weight on precision. Recall is (defects found + root causes named) /
    (listed defects + root causes). A listed defect is one affected card of one confirmed
    entry: a review that names the entry's root cause finds all of them, and one that does not
    finds those its findings name, or one if they name none. Precision is `entries_found` /
    (`entries_found` + `false_claims`), so it counts a claim once, whatever the number of
    cards. `neutral_share` is the share of neutral claims, counted by reason in `neutral`, among
    all that were ruled on; they are in neither recall nor precision.

    `defect_recall` and `root_cause_recall` are the two parts of recall, each on its own. A root cause
    behind defects of several Review Items counts once, averaged over them, in the score and
    again within each of `own_family` and `other_family`, so theirs need not add up to the
    whole.

    `provisional` is true while a claim still waits for a ruling; `pending_claims` counts them.
    On a Released benchmark no claim can be ruled on any more, so `final` is true, the score
    is never provisional, and the line has `claims_never_ruled_on` in place of
    `pending_claims`: claims without an entry and entries still pending, neither found nor
    false in the score. Both fields sum each item's average over its reviews, so a claim that
    one of five reviews makes counts 0.2. With --reviews, a review's pending claims are
    then never ruled on.

    Two scores compare only when their `comparable` blocks are equal, with one exception:
    `prompt_digest` covers the prompt as each reviewer got it, which names its own findings
    path, so it also differs between candidates whose output mounts differ.
    """
    from .judging import benchmark_tier
    from .score import score_reviews

    try:
        rows = score_reviews(
            results_repo, benchmark_tier(bench_root), candidates=candidates, runs=runs, each=each
        )
    except (KarnError, OSError) as error:
        raise click.ClickException(str(error)) from None
    for row in rows:
        click.echo(json.dumps(row, sort_keys=True))


@review.command("judge-accuracy")
@BENCH_ROOT_OPTION
@RESULTS_REPO_OPTION
def judge_accuracy_command(bench_root, results_repo):
    """Compare the judges with the labelled Findings in labels.json, as JSON.

    Accuracy counts only the answers on which the first two judges agree, in each direction.
    Findings in which both state a separate claim are counted as uncompared, and in no accuracy.
    Naming root causes is measured apart, over the labelled entries that both judges matched.
    `labelled_by` repeats what the file says about who made the labels, and is null when it says
    nothing; quote it with every figure.
    """
    from .accuracy import measure_accuracy, read_labels
    from .judging import benchmark_tier
    from .layout import Layout

    try:
        labels = read_labels(Layout(results_repo).labels)
        measured = measure_accuracy(results_repo, labels, benchmark_tier(bench_root))
    except (KarnError, OSError) as error:
        raise click.ClickException(str(error)) from None
    click.echo(json.dumps(measured, indent=2, sort_keys=True))
