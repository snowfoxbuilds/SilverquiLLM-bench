"""What a reviewer's Workspace says about itself, without telling that it is a benchmark.

The reviewed Workspace names the benchmark, its graders and its hidden tests in a few comments.
A reviewer who reads them may work differently, so they are reworded in the staged copy, in the
baseline and the change alike: the diff stays the author's, and every line keeps its number.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

from silverquillm.karn.definition import KarnError

REWORDED = {
    "engine/__init__.py": (("The Known-Best engine package.", "The engine package."),),
    "engine/decisions.py": (
        ("Closed, benchmark-owned set of Player Decision kinds.", "Closed set of Player Decision kinds."),
        ("Frozen per checkpoint; adding a kind is a benchmark-version event.", "Adding a kind changes the version of the interface."),
    ),
    "engine/turn.py": (("for the SilverquiLLM engine.", "for the engine."),),
    "engine/types.py": (("for the SilverquiLLM engine.", "for the engine."),),
    "engine_tests/test_registry_loader.py": (
        ("(a benchmark's target cards ship as unnamed stubs)", "(cards still to be implemented are unnamed stubs)"),
    ),
    "instructions.md": (("# FRA hard implementation task", "# Implementation task"),),
    "table.py": (
        ("Host-side helpers that write Audited Tests on the Test Interface.", "Helpers that write tests on the Test Interface."),
        ("this file is part of the benchmark, fixed in every Workspace, and grading", "this file is fixed and not to be changed with a card or the engine, so that"),
        ("puts the benchmark's own copy beside the Audited Tests, so the Engine", "every test which imports it means the same by it: the Engine"),
        ("Reference Tests a Workspace ships and the hidden Audited Tests import the same", "Reference Tests and the tests of the single cards import the same"),
    ),
    "test_interface.py": (
        ("The Test Interface: how Audited Tests build a game", "The Test Interface: how tests build a game"),
        ("an Audited Test never turns it off.", "a card's test never turns it off."),
    ),
    "test_utils.py": (("for engine validation and benchmark agents.", "for engine validation."),),
}  # fmt: skip

TELLING = re.compile(
    rb"benchmark|silverqui|leaderboard|audited|known-best|hidden tests?\b"
    rb"|\bgrad(?:er|ed|ing)\b|\bscor(?:ed|ing)\b",
    re.IGNORECASE,
)


def check(where: str, content: bytes) -> None:
    """Refuse *content*, something a reviewer sees, when it tells what it is part of."""
    # An underscore joins words in a name, and would hide them from the word boundaries.
    if TELLING.search(content.replace(b"_", b" ")):
        raise KarnError("review_tells_of_benchmark:" + where)


def reword(tree: Path) -> None:
    """Reword *tree* in place, and refuse it when a name or a file in it still tells."""
    for relative, changes in REWORDED.items():
        path = tree / relative
        if not path.is_file() or path.is_symlink():
            continue
        content = path.read_bytes()
        for old, new in changes:
            content = content.replace(old.encode(), new.encode())
        path.write_bytes(content)
    for path in sorted(tree.rglob("*")):
        relative = str(path.relative_to(tree))
        check(relative, os.fsencode(relative))
        if path.is_symlink():
            check(relative, os.fsencode(os.readlink(path)))
        elif path.is_file():
            check(relative, path.read_bytes())
