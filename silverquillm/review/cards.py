"""Card names in Defect Lists and Findings.

A Defect List spells a card as its ``card_spec.json`` does. A reviewer may name one face of a
card with two, and types the name by hand, so names are compared by their faces, whatever
their case, spacing and apostrophes.
"""

from __future__ import annotations

import json
import tempfile
from collections.abc import Iterable
from pathlib import Path

from silverquillm.karn.baseline import stage_baseline
from silverquillm.karn.benchmark import load_benchmark


def faces(name: str) -> frozenset[str]:
    """The names a card answers to: each of its faces, ready to compare."""
    parts = name.replace("\N{RIGHT SINGLE QUOTATION MARK}", "'").casefold().split("//")
    return frozenset(" ".join(part.split()) for part in parts if part.strip())


def named_among(cards: Iterable[str], names: Iterable[str]) -> frozenset[str]:
    """Those of *cards* that one of *names* means: a name is one face of a card or all of them,
    so a string of several cards' names means none."""
    said = set(map(faces, names))
    return frozenset(
        card
        for card in cards
        if faces(card) in said or any(frozenset([face]) in said for face in faces(card))
    )


def workspace_card_names(bench_root: Path, benchmark_id: str) -> frozenset[str]:
    """The name of every card in the benchmark's Workspace, as its ``card_spec.json`` has it."""
    with tempfile.TemporaryDirectory(prefix="sq-review-cards-") as scratch:
        stage_baseline(load_benchmark(bench_root, benchmark_id), Path(scratch))
        specs = Path(scratch).rglob("card_spec.json")
        return frozenset(json.loads(spec.read_text(encoding="utf-8"))["name"] for spec in specs)
