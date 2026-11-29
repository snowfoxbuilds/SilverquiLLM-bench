"""Benchmark runner package.

Set-agnostic runner code for SilverquiLLM benchmark suites.
Individual benchmark sets live under ``benchmarks/{set_code}/``.
"""

from __future__ import annotations

# First, before any other module of the package runs: see _code_version.
from silverquillm import _code_version  # noqa: F401

__all__: list[str] = []
