"""Review Items whose implementation no recorded run made: a diff kept beside the item.

The diff grows from the locked Workspace every other item grew from, and is stored and rebuilt
as a Workspace Archive is (ADR-015); the item's own file holds the digests it must match.
"""

from __future__ import annotations

import tempfile
from pathlib import Path

from silverquillm.karn.baseline import stage_baseline
from silverquillm.karn.benchmark import Benchmark
from silverquillm.karn.definition import KarnError
from silverquillm.karn.workspace_archive import rebuild, store_diff

from .items import ReviewItem, StoredChange, write_item
from .layout import Layout


def rebuild_stored(
    results_repo: Path, item: ReviewItem, destination: Path, baseline: Path | None = None
) -> None:
    source = item.source
    assert isinstance(source, StoredChange)
    patch = Layout(results_repo).change(item.id)
    if not patch.is_file():
        raise KarnError("review_item_change_unavailable:" + item.id)
    metadata = {
        "baseline": {"tree": source.baseline_tree},
        "graded": {"tree": source.tree, "content_digest": source.content_digest},
        "patch": {"sha256": source.patch_digest},
    }
    rebuild(
        results_repo, metadata, patch, destination,
        baseline=baseline, baseline_digest=source.baseline_digest,
    )  # fmt: skip


def store_change(
    reviewed: Benchmark,
    results_repo: Path,
    item_id: str,
    implementation: Path,
    python: str,
    family: str | None = None,
) -> ReviewItem:
    """Make *implementation*, a whole Workspace, the new practice item *item_id*."""
    layout = Layout(results_repo)
    if layout.item_dir(item_id).exists():
        raise KarnError("review_item_exists:" + item_id)
    patch = layout.change(item_id)
    try:
        with tempfile.TemporaryDirectory(prefix="sq-review-store-") as scratch:
            baseline = stage_baseline(reviewed, Path(scratch)).path
            made = store_diff(results_repo, baseline, Path(implementation), patch)
        source = StoredChange(
            made["baseline"]["tree"],
            made["baseline"]["content_digest"],
            made["graded"]["tree"],
            made["graded"]["content_digest"],
            made["patch"]["sha256"],
            python,
        )
        item = ReviewItem(item_id, "practice", source, family)
        write_item(layout.item(item_id), item)
    except BaseException:
        patch.unlink(missing_ok=True)
        raise
    return item
