"""What a login spent in a container that leaves no Run Record, such as a review judge.

A run's readings and spend reach the Estimated Weekly Usage through its record. A judge has
none, so its newest readings are kept beside the stored login instead (``unrecorded-usage.json``),
with its spend only where the native CLI gave no weekly reading to cover it.
"""

from __future__ import annotations

import contextlib
import os
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .cooldowns import is_fable
from .definition import KarnError, canonical, read_regular, strict_json
from .login import write_private
from .pricing import price_requests
from .subscription_usage import MAX_STDOUT_BYTES, json_lines, subscription_usage

if TYPE_CHECKING:
    from silverquillm.monitor.history import UsageReading

USAGE_FILE = "unrecorded-usage.json"
DAMAGED = "unrecorded_usage_unreadable"
FILE_LIMIT = 1024 * 1024
KEPT = timedelta(days=14)
"""A reading speaks for one week past its reset at most, and spend for one week."""
MAX_SPEND = 5000
MAX_USD = 10**6
"""More than any one container can spend; a larger figure is not one."""
WINDOWS = {"weekly": "value", "fable": "fable"}
_UNREADABLE = (
    KarnError,
    OSError,
    KeyError,
    TypeError,
    ValueError,
    OverflowError,
    InvalidOperation,
    RecursionError,
)


@dataclass(frozen=True)
class UnrecordedUsage:
    readings: tuple[UsageReading, ...] = ()
    spend: tuple[tuple[int, Decimal, bool], ...] = ()
    """``(timestamp_ms, usd, for a Fable model)``."""


def _document(directory: Path) -> dict[str, Any]:
    path = Path(directory) / USAGE_FILE
    if not path.exists():
        return {}
    document = strict_json(read_regular(path, limit=FILE_LIMIT))
    return document if isinstance(document, dict) and document.get("format") == 1 else {}


def _reading(kept: object, window: str) -> UsageReading | None:
    from silverquillm.monitor._read import instant
    from silverquillm.monitor.history import usage_reading

    bound = instant(kept.get("bound")) if isinstance(kept, dict) else None
    return usage_reading(kept.get("reading"), bound, window) if bound is not None else None


def _spend(document: dict) -> list[tuple[int, Decimal, bool]]:
    from silverquillm.monitor._read import timestamp_ms

    rows = []
    for stamp, usd, fable in document.get("spend", []):
        amount = Decimal(usd)
        if timestamp_ms(stamp) is not None and amount.is_finite() and 0 <= amount < MAX_USD:
            rows.append((stamp, amount, fable is True))
    return rows


def read_unrecorded(directory: Path) -> UnrecordedUsage:
    """The slot's unrecorded usage; an unreadable file is none."""
    try:
        document = _document(directory)
        readings = (_reading(document.get(window), window) for window in WINDOWS)
        return UnrecordedUsage(tuple(r for r in readings if r is not None), tuple(_spend(document)))
    except _UNREADABLE:
        return UnrecordedUsage()


def is_damaged(directory: Path) -> bool:
    """Whether the slot has unrecorded usage of which some or all cannot be read."""
    if not os.path.lexists(Path(directory) / USAGE_FILE):
        return False
    try:
        document = _document(directory)
        kept = [window for window in WINDOWS if document.get(window) is not None]
        return (
            document.get("format") != 1
            or any(_reading(document[window], window) is None for window in kept)
            or len(_spend(document)) != len(document.get("spend", []))
        )
    except _UNREADABLE:
        return True


def reported_spend(provider: str | None, stdout: Path, model: str | None) -> Decimal:
    """What a container's native CLI output says it cost: Claude Code's own totals, or Codex's
    token counts at the bench's prices. Output that cannot be read or priced adds nothing."""
    try:
        content = read_regular(stdout, limit=MAX_STDOUT_BYTES)
    except KarnError:
        return Decimal(0)
    total = Decimal(0)
    if provider == "claude":
        for row in json_lines(content, b'"total_cost_usd"'):
            cost = row.get("total_cost_usd") if row.get("type") == "result" else None
            if isinstance(cost, int | float) and not isinstance(cost, bool) and 0 <= cost < MAX_USD:
                total += Decimal(str(cost))
    elif provider == "codex":
        turns = [
            {"response_id": str(number), "thread_id": str(number), "model": model, "usage": usage}
            for number, row in enumerate(json_lines(content, b'"turn.completed"'))
            if row.get("type") == "turn.completed" and isinstance(usage := row.get("usage"), dict)
        ]
        total += sum((Decimal(p["usd"]) for p in price_requests(turns) if p["usd"]), Decimal(0))
    return total


def add_unrecorded(
    directory: Path,
    provider: str | None,
    *,
    codex: dict[str, Any] | None,
    stdout: Path,
    model: str | None,
    now: datetime,
) -> None:
    """Keep what one such container reported, while its login is still held."""
    measured = subscription_usage(provider, codex=codex, stdout=stdout)
    try:
        document = _document(directory)
        spend = _spend(document)
    except _UNREADABLE:
        document, spend = {}, []
    kept: dict[str, Any] = {"format": 1}
    for window, key in WINDOWS.items():
        found = {"reading": measured.get(key), "bound": now.astimezone(UTC).isoformat()}
        for candidate in (found, document.get(window)):
            try:
                usable = _reading(candidate, window) is not None
            except _UNREADABLE:
                usable = False
            if usable:
                kept[window] = candidate
                break
    if measured.get("value") is None:
        cost = reported_spend(provider, stdout, model)
        if 0 < cost < MAX_USD:
            spend.append((int(now.timestamp() * 1000), cost, is_fable(model)))
    oldest = int((now - KEPT).timestamp() * 1000)
    kept["spend"] = [
        [stamp, format(usd, "f"), fable] for stamp, usd, fable in spend if stamp > oldest
    ][-MAX_SPEND:]
    write_private(Path(directory) / USAGE_FILE, canonical(kept))


def add_quietly(directory: Path, provider: str | None, **arguments) -> None:
    """``add_unrecorded``, its failure reported and never raised: it must not cost a judge its
    answers."""
    try:
        if is_damaged(directory):  # and replaced below
            _report(f"{Path(directory).parent.name}/{Path(directory).name}: {DAMAGED}")
        add_unrecorded(directory, provider, **arguments)
    except Exception as error:  # noqa: BLE001 -- only the estimate misses this usage.
        reason = str(error) if isinstance(error, KarnError) else type(error).__name__
        _report(f"unrecorded_usage_not_kept: {reason}")


def _report(message: str) -> None:
    with contextlib.suppress(Exception):  # nor may reporting it, on a closed stderr
        print(message, file=sys.stderr)
