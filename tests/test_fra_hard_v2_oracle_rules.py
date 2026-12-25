"""Rules cases beyond the Audited Tests, run in a subprocess rooted at the fra-hard-v2 Test Oracle Workspace, whose own
``engine`` and ``cards`` they import.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
CHECKS = Path(__file__).resolve().parent / "oracle_checks"
WORKSPACE = REPO / "benchmarks/fra-hard-v2/data/test_oracle_workspace"


@pytest.mark.parametrize("checks", ["fra_hard_v2_rules_checks.py", "fra_hard_v2_rules_scenes.py"])
def test_the_oracle_follows_the_rules(checks: str):
    result = subprocess.run(
        [sys.executable, "-m", "pytest", str(CHECKS / checks), "-q", "-p", "no:cacheprovider",
         "-p", "no:xdist", "-c", str(WORKSPACE / "pytest.ini"), "--rootdir", str(WORKSPACE)],
        cwd=WORKSPACE, capture_output=True, text=True, timeout=600, check=False,
        env={**os.environ, "PYTHONPATH": os.pathsep.join(map(str, (WORKSPACE, CHECKS, REPO))), "PYTHONDONTWRITEBYTECODE": "1"},
    )
    assert result.returncode == 0, result.stdout[-6000:] + result.stderr[-2000:]
