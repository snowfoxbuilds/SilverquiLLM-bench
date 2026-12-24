"""Recorded reviews for tests that need a Run Record and not the run behind it."""

from __future__ import annotations

import copy
import json
from pathlib import Path

from silverquillm.karn.records import KarnRunRecord, missing_scores
from silverquillm.review.findings import findings_digest


def as_review(record: KarnRunRecord, item: str, findings: list[dict]) -> KarnRunRecord:
    """*record* as a completed review of *item* that reported *findings*."""
    manifest = copy.deepcopy({**record.manifest, "benchmark": "fra-review"})
    metadata = manifest["run_metadata"]
    metadata["grading_source"] = None
    metadata["benchmark_input"]["review_item"] = item
    metadata["review"] = {
        "item": item,
        "findings_status": "valid",
        "findings_problem": None,
        "findings": findings,
        "findings_digest": findings_digest(findings),
    }
    return KarnRunRecord(manifest, missing_scores("review_run"))


def invented_bench(root: Path) -> Path:
    """A bench checkout with a small fra-hard-v2, whose Workspace stands for the locked one."""
    workspace = root / "benchmarks" / "fra-hard-v2" / "workspace"
    (workspace / "engine").mkdir(parents=True)
    (workspace / "engine" / "core.py").write_text("base")
    (workspace.parent / "config.json").write_text(
        json.dumps({"draft_set": {"primary_set_code": "XYZ"}, "cards": ["1"]})
    )
    return root


def add_card(bench: Path, number: int, name: str) -> None:
    """Give the Workspace of an :func:`invented_bench` a card."""
    cards = bench / "benchmarks" / "fra-hard-v2" / "workspace" / "cards"
    spec = cards / "xyz" / f"xyz_{number}" / "card_spec.json"
    spec.parent.mkdir(parents=True)
    spec.write_text(json.dumps({"name": name}))
