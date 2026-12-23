"""The page a reviewer reads a Review Item's test results on, as CI would show them."""

from __future__ import annotations

from .items import WITH_MESSAGE, PytestResults


def _counts(name: str, run: dict) -> str:
    counts = (str(run["summary"][key]) for key in ("passed", "failed", "errors", "skipped"))
    return "| " + " | ".join((name, *counts)) + " |"


def _section(title: str, note: str, tests: set[str], details: dict[str, dict]) -> list[str]:
    lines = [f"## {title} ({len(tests)})", "", note if tests else "None.", ""]
    for name in sorted(tests):
        test = details.get(name, {})
        lines.append(f"- `{name}`" + (" (error)" if test.get("outcome") == "error" else ""))
        if "message" in test:
            # On one line, so a message cannot be taken for the page's own text.
            lines.append("  - " + " ".join(test["message"].split()))
    return [*lines, ""] if tests else lines


def render_test_results(results: PytestResults) -> str:
    before = {test["test"]: test for test in results.before["tests"]}
    after = {test["test"]: test for test in results.after["tests"]}
    failed, fails = (
        {name for name, test in run.items() if test["outcome"] in WITH_MESSAGE}
        for run in (before, after)
    )
    added, removed = after.keys() - before.keys(), before.keys() - after.keys()
    lines = [
        "# Test results",
        "",
        "The repository's whole suite, `python3 -m pytest`, before and after the change.",
        "",
        "| | Passed | Failed | Errors | Skipped |",
        "| --- | --- | --- | --- | --- |",
        _counts("Before", results.before),
        _counts("After", results.after),
        "",
        f"Tests the change added: {len(added)}.",
        "",
        *_section(
            "Existing tests that newly fail",
            "They did not fail before the change.",
            (fails - failed) - added,
            after,
        ),
        *_section(
            "Added tests that fail",
            "They did not exist before the change.",
            fails & added,
            after,
        ),
        *_section(
            "Tests that fail before and after",
            "The messages are from after the change.",
            failed & fails,
            after,
        ),
        *_section(
            "Tests that no longer fail",
            "They failed before the change.",
            failed - fails - removed,
            {},
        ),
        *_section(
            "Tests that no longer exist",
            "The change removed or renamed them, or their module no longer loads.",
            removed,
            {},
        ),
    ]
    return "\n".join(lines).rstrip() + "\n"
