"""Review Items whose implementation no recorded run made: a diff kept beside the item.

The diff grows from the locked Workspace every other item grew from, and is stored and rebuilt
as a Workspace Archive is (ADR-015); the item's own file holds the digests it must match.
"""

from __future__ import annotations

import os
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

from silverquillm.karn.baseline import stage_baseline
from silverquillm.karn.benchmark import Benchmark
from silverquillm.karn.definition import KarnError
from silverquillm.karn.snapshots import copy_workspace
from silverquillm.karn.workspace_archive import (
    Scratch,
    locked_directory,
    make_diff,
    rebuild,
    store_baseline,
)

from .items import ReviewItem, StoredChange, read_placed_item, write_item
from .layout import CHANGE, ITEM, Layout


@dataclass(frozen=True)
class LockedWorkspace:
    """The Workspace every reviewed implementation must have started from."""

    tree: str
    """Its git tree, which knows an executable file where the digest sees only its bytes."""
    digest: str


def locked_workspace(reviewed: Benchmark) -> LockedWorkspace:
    with tempfile.TemporaryDirectory(prefix="sq-review-locked-") as scratch:
        staged = stage_baseline(reviewed, Path(scratch))
        return LockedWorkspace(Scratch(Path(scratch) / "git").tree(staged.path), staged.digest)


def rebuild_stored(
    results_repo: Path,
    item: ReviewItem,
    locked: LockedWorkspace,
    destination: Path,
    baseline: Path,
) -> None:
    """Rebuild the item's two trees; refused unless it started from the *locked* Workspace.
    No record vouches for a stored change, so its own word for that is not enough."""
    source = item.source
    assert isinstance(source, StoredChange)
    if LockedWorkspace(source.baseline_tree, source.baseline_digest) != locked:
        raise KarnError("review_item_not_from_the_locked_workspace:" + item.id)
    patch = Layout(results_repo).change(item.id)
    if not patch.is_file():
        raise KarnError("review_item_change_unavailable:" + item.id)
    metadata = {
        "baseline": {"tree": source.baseline_tree},
        "graded": {"tree": source.tree, "content_digest": source.content_digest},
        "patch": {"sha256": source.patch_digest},
    }
    rebuild(
        results_repo, metadata, patch, destination, baseline=baseline, baseline_digest=locked.digest
    )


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
    layout.building.mkdir(parents=True, exist_ok=True)
    # Only its owner can enter it, then and after the rename. A store that is killed leaves it.
    building = Path(tempfile.mkdtemp(prefix=".review-item-", dir=layout.building))
    try:
        with tempfile.TemporaryDirectory(prefix="sq-review-store-") as scratch:
            baseline = stage_baseline(reviewed, Path(scratch) / "baseline").path
            final = _whole_copy(implementation, Path(scratch) / "final")
            bundle = Path(scratch) / "baseline.bundle"
            made = make_diff(baseline, final, building / CHANGE, bundle)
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


def _whole_copy(implementation: Path, destination: Path) -> Path:
    """Copy the Workspace, refusing what the diff would leave out without a word."""
    # The copier does not follow a link, not even to the directory it is asked to copy.
    source = Path(implementation).resolve()
    if not (source / "engine").is_dir():
        raise KarnError("review_implementation_is_no_workspace")
    copied = copy_workspace(source, destination)
    for lost in (*copied["errors"], *copied["omissions"]):
        raise KarnError(f"review_implementation_not_storable:{lost['path']}:{lost['reason']}")
    return destination


def _refuse_existing(target: Path) -> None:
    # A rename would replace an empty directory without a word.
    if os.path.lexists(target):
        raise KarnError("review_item_exists:" + target.name)
