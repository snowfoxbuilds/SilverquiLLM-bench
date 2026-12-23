"""The ``silverquillm review`` commands."""

from __future__ import annotations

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
