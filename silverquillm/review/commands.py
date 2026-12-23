"""The ``silverquillm review`` commands."""

from __future__ import annotations

import json
from pathlib import Path

import click

from silverquillm.karn.commands import BENCH_ROOT_OPTION, RESULTS_REPO_OPTION
from silverquillm.karn.definition import KarnError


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
    test results or Defect List is reported and is no problem.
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
            lambda record: item_grader(record, grader_image),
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
            lambda record: item_grader(record, grader_image),
        )
    except KarnError as error:
        raise click.ClickException(str(error)) from None
    for line in reproduction.lines():
        click.echo(line)
