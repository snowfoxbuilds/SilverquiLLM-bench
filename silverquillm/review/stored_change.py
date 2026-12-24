"""Review Items whose implementation no recorded run made: a diff kept beside the item.

The diff grows from the locked Workspace every other item grew from, and is stored and rebuilt
as a Workspace Archive is (ADR-015); the item's own file holds the digests it must match.
"""

from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path

from silverquillm.karn.baseline import stage_baseline
from silverquillm.karn.benchmark import Benchmark
from silverquillm.karn.definition import KarnError
from silverquillm.karn.workspace_archive import (
    locked_directory,
    make_diff,
    rebuild,
    store_baseline,
)

from .items import ReviewItem, StoredChange, read_placed_item, write_item
from .layout import CHANGE, ITEM, Layout


def locked_digest(reviewed: Benchmark) -> str:
    """The digest of the Workspace every reviewed implementation must have started from."""
    with tempfile.TemporaryDirectory(prefix="sq-review-locked-") as scratch:
        return stage_baseline(reviewed, Path(scratch)).digest


def rebuild_stored(
    results_repo: Path, item: ReviewItem, locked: str, destination: Path, baseline: Path
) -> None:
    """Rebuild the item's two trees; refused unless it started from the Workspace *locked*
    names. No record vouches for a stored change, so its own word for that is not enough."""
    source = item.source
    assert isinstance(source, StoredChange)
    if source.baseline_digest != locked:
        raise KarnError("review_item_not_from_the_locked_workspace:" + item.id)
    patch = Layout(results_repo).change(item.id)
    if not patch.is_file():
        raise KarnError("review_item_change_unavailable:" + item.id)
    metadata = {
        "baseline": {"tree": source.baseline_tree},
        "graded": {"tree": source.tree, "content_digest": source.content_digest},
        "patch": {"sha256": source.patch_digest},
    }
    rebuild(results_repo, metadata, patch, destination, baseline=baseline, baseline_digest=locked)


def store_change(
    reviewed: Benchmark,
    results_repo: Path,
    item_id: str,
    implementation: Path,
    python: str,
    family: str | None = None,
) -> ReviewItem:
    """Make *implementation*, a whole Workspace, the new practice item *item_id*.

    The item appears complete or not at all, and never in place of another.
    """
    layout = Layout(results_repo)
    target = layout.item_dir(item_id)
    _refuse_existing(target)
    layout.items.mkdir(parents=True, exist_ok=True)
    # Beside its destination, for the rename. Only its owner can enter it, then and later.
    building = Path(tempfile.mkdtemp(prefix=".item-", dir=layout.items))
    try:
        with tempfile.TemporaryDirectory(prefix="sq-review-store-") as scratch:
            baseline = stage_baseline(reviewed, Path(scratch)).path
            bundle = Path(scratch) / "baseline.bundle"
            made = make_diff(baseline, Path(implementation), building / CHANGE, bundle)
            if made["baseline"]["tree"] == made["graded"]["tree"]:
                raise KarnError("review_item_changes_nothing:" + item_id)
            source = StoredChange(
                made["baseline"]["tree"],
                made["baseline"]["content_digest"],
                made["graded"]["tree"],
                made["graded"]["content_digest"],
                made["patch"]["sha256"],
                python,
            )
            write_item(building / ITEM, ReviewItem(item_id, "practice", source, family))
            item = read_placed_item(building / ITEM, item_id)
            with locked_directory(layout.items, "review_items_locked"):
                _refuse_existing(target)
                store_baseline(results_repo, source.baseline_tree, bundle)
                os.rename(building, target)
    finally:
        if building.exists():
            shutil.rmtree(building)
    return item


def _refuse_existing(target: Path) -> None:
    # A rename would replace an empty directory without a word.
    if os.path.lexists(target):
        raise KarnError("review_item_exists:" + target.name)
