"""Recorded reviews for tests that need a Run Record and not the run behind it."""

from __future__ import annotations

import copy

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
