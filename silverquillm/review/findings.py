"""Findings: a review's output, read from a file the reviewer controlled.

The file is untrusted, so it is opened below a trusted directory without following a link,
read only when regular and small, and checked field by field. A review that found nothing is
an empty list; a missing or malformed file is a failed run.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

from silverquillm.karn.definition import KarnError, canonical, digest, strict_json
from silverquillm.safe_files import TreeLimitExceeded, open_directory, read_regular_at

from .documents import (
    fields,
    integer,
    matching,
    one_of,
    refuse,
    rows,
    sha256,
    text,
)
from .layout import ITEM_ID

FINDINGS_FILE = "findings.json"
MAX_FINDINGS_BYTES = 1024 * 1024
MAX_FINDINGS = 200
MAX_CARDS = 50
TEXT_FIELDS = ("file", "scenario", "expected", "actual", "cause")
STATUSES = ("valid", "missing", "malformed")
# Fixed, so that not even the reason repeats anything of a file that holds a secret.
WITHHELD = "withheld: it may quote a login secret"


def _finding(value: object, where: str) -> dict:
    finding = dict(fields(value, where, {"cards", "line", *TEXT_FIELDS}, {"rule"}))
    rows(finding["cards"], where + ".cards", text, minimum=1, maximum=MAX_CARDS)
    integer(finding["line"], where + ".line", minimum=1)
    for name in TEXT_FIELDS:
        text(finding[name], f"{where}.{name}")
    if "rule" in finding:
        # The citation is optional, and an empty one says as much as none.
        if finding["rule"] is None or finding["rule"] == "":
            del finding["rule"]
        else:
            text(finding["rule"], where + ".rule")
    return finding


def validate_findings(value: object) -> list[dict]:
    """The Findings of a parsed ``findings.json``, or ``ReviewFormatError``."""
    document = fields(value, "", {"findings"})
    return rows(document["findings"], "findings", _finding, maximum=MAX_FINDINGS)


def finding_digest(finding: dict) -> str:
    return digest(canonical(finding))


def findings_digest(findings: list[dict]) -> str:
    return digest(canonical(findings))


@dataclass(frozen=True)
class HarvestedFindings:
    status: str
    problem: str | None = None
    findings: list[dict] | None = None

    @property
    def valid(self) -> bool:
        return self.status == "valid"

    def to_record(self, item_id: str) -> dict:
        """The Run Record's ``review`` block."""
        return {
            "item": item_id,
            "findings_status": self.status,
            "findings_problem": self.problem,
            "findings": self.findings,
            "findings_digest": findings_digest(self.findings) if self.valid else None,
        }


def strings_in(value: object) -> Iterator[bytes]:
    """Every string in parsed JSON, keys included, as the bytes a secret is known by."""
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, str):
            yield item.encode("utf-8", "surrogatepass")
        elif isinstance(item, list):
            pending.extend(item)
        elif isinstance(item, dict):
            pending.extend(item)
            pending.extend(item.values())


def read_findings(
    directory: Path,
    name: str = FINDINGS_FILE,
    *,
    quotes_secret: Callable[[bytes], bool] = lambda data: False,
) -> HarvestedFindings:
    """Read the reviewer's *name* in *directory*, which itself must be trusted; never raises
    for what the reviewer left there.

    Nothing of a file is kept once *quotes_secret* recognizes any of it, whether as written
    or behind JSON's escapes.
    """
    try:
        descriptor = open_directory(Path(directory))
    except FileNotFoundError:
        return HarvestedFindings("missing", "no output directory")
    except OSError:
        return HarvestedFindings("malformed", "unreadable output directory")
    try:
        raw = read_regular_at(descriptor, name, MAX_FINDINGS_BYTES)
    except FileNotFoundError:
        return HarvestedFindings("missing", f"no {name}")
    except TreeLimitExceeded:
        return HarvestedFindings("malformed", f"larger than {MAX_FINDINGS_BYTES} bytes")
    except OSError:
        return HarvestedFindings("malformed", "not a readable regular file")
    finally:
        os.close(descriptor)
    if quotes_secret(raw):
        return HarvestedFindings("malformed", WITHHELD)
    try:
        value = strict_json(raw)
        if any(map(quotes_secret, strings_in(value))):
            return HarvestedFindings("malformed", WITHHELD)
        return HarvestedFindings("valid", None, validate_findings(value))
    except KarnError as error:
        return HarvestedFindings("malformed", str(error))


def validate_review_block(value: object) -> dict:
    """Check a Run Record's ``review`` block."""
    block = fields(
        value,
        "review",
        {"item", "findings_status", "findings_problem", "findings", "findings_digest"},
    )
    matching(block["item"], "review.item", ITEM_ID)
    status = one_of(block["findings_status"], "review.findings_status", STATUSES)
    if status == "valid":
        if block["findings_problem"] is not None:
            refuse("review.findings_problem", "must be null when the findings are valid")
        found = validate_findings({"findings": block["findings"]})
        if found != block["findings"]:
            refuse("review.findings", "are not as a harvest writes them")
        if sha256(block["findings_digest"], "review.findings_digest") != findings_digest(found):
            refuse("review.findings_digest", "does not match the findings")
    else:
        text(block["findings_problem"], "review.findings_problem")
        if block["findings"] is not None or block["findings_digest"] is not None:
            refuse("review.findings", "must be null unless they are valid")
    return block
