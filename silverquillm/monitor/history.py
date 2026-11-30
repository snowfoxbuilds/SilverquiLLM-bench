"""Run Records and Exclusions read straight from the Results Repo clone, cached by file state.

The Results Repo has no index, so each record is parsed once and kept as a small summary
until its files change (RUN-MONITORING.md, What the monitor reads).
"""

from __future__ import annotations

import hashlib
import os
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from silverquillm.karn.benchmark import is_benchmark_id
from silverquillm.karn.exclusions import ExclusionError, load_exclusions
from silverquillm.karn.records import InvalidRunRecordError, KarnRunRecord
from silverquillm.net_card_score import (
    SCORING_FILES,
    ScoringData,
    benchmark_scoring_targets,
    derive,
    load_scoring_data,
    record_grade,
)
from silverquillm.results_repo import suite_keys

from ._read import (
    MAX_USD,
    count,
    file_identity,
    instant,
    mapping,
    number,
    read_json_settled,
    timestamp_ms,
)
from .candidates import CandidateDisplay, candidate_display

GIT_TIMEOUT = 5


@dataclass(frozen=True)
class Score:
    evaluated: bool
    pass_rate: float | None
    passed: int | None
    total: int | None


WEEKLY, FABLE = "weekly", "fable"


@dataclass(frozen=True)
class UsageReading:
    """A provider's report of one of a Login Profile's weekly windows."""

    provider: str
    utilization_percent: float
    window_minutes: int
    resets_at: datetime
    observed_at: datetime | None
    bound: datetime | None = None
    """When the reading's time is unknown, the latest it can have been taken."""
    window: str = WEEKLY
    """``weekly``, or ``fable`` for Claude's Fable limit."""

    @property
    def effective_at(self) -> datetime | None:
        return self.observed_at or self.bound


@dataclass(frozen=True)
class RunSummary:
    run_id: str
    candidate_hash: str
    schema_version: int | None
    benchmark: str | None
    run_date: datetime | None
    status: str | None
    started_at: datetime | None
    stopped_at: datetime | None
    budget_seconds: int | None
    scores: dict[str, Score]
    cost: Decimal | None
    cost_complete: bool
    cost_completeness: str | None
    """The measurement's own completeness: ``complete``, ``partial``, ``missing``, or None."""
    cost_source: str
    """``reported``, the native CLI's own figure, or ``estimated``, the price table's."""
    unpriced_requests: int
    agent_turns: int | None
    total_tokens: int | None
    login_profile: str | None
    host_label: str | None
    candidate: CandidateDisplay
    request_costs: tuple[tuple[int, Decimal], ...]
    """``(timestamp_ms, usd)`` of each request the cost's source gives a figure."""
    usage_reading: UsageReading | None
    path: Path
    workspace_stopped: bool | None = None
    recovery_of: str | None = None
    """The run whose execution this linked recovery reconciles."""
    execution_run_id: str | None = None
    excluded: str | None = None
    """The Exclusion's reason code."""
    net_card: dict | None = None
    """The Net Card Score derived for the record, available or not, for a benchmark with
    scoring data in the bench checkout; None for a benchmark without (SCORING.md)."""
    fable_usage_reading: UsageReading | None = None

    @property
    def execution_id(self) -> str:
        """The execution this record observes: a linked recovery shares its original's."""
        return self.execution_run_id or self.recovery_of or self.run_id

    @property
    def duration_seconds(self) -> float | None:
        if self.started_at is None or self.stopped_at is None:
            return None
        return max(0.0, (self.stopped_at - self.started_at).total_seconds())

    @property
    def target(self) -> Score | None:
        return self.scores.get("target")


def _value(measurement: Any) -> Any:
    return mapping(measurement).get("value")


def _int(value: Any) -> int | None:
    return value if type(value) is int else None


def _decimal(value: Any) -> Decimal | None:
    if not isinstance(value, str | int) or isinstance(value, bool):
        return None
    try:
        number = Decimal(value)
    except InvalidOperation:
        return None
    return number if number.is_finite() and 0 <= number <= MAX_USD else None


def _rows(value: Any) -> list[dict]:
    return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else []


# Reasons that only the price table gives, which a native CLI's figure never shares.
_PRICING_ONLY = {"per_response_usage_unavailable"}
# Observation reasons meaning a pre-ADR-019 coverage total left out some request's figure:
# one was malformed or absent, or a request never reached OTel at all.
_LEGACY_COST_GAPS = {"otel_cost_malformed", "otel_missing_native_request"}


def _legacy_reported_cost(measurements: dict) -> dict:
    """A Reported Cost for a record written before it was a measurement.

    Such a record keeps the native CLI's total in its coverage, and the estimate's reasons
    without the ones its pricing alone added are the reasons the CLI's figure shares.

    That total started at zero whenever any OTel event arrived, so a zero beside a cost gap
    may sum no figure at all; it is treated as unavailable, never as a reported zero. The old
    schema cannot tell that from a partial sum of genuine zero figures, so both fall back to
    the estimate. A zero with no gap (a run with no requests, or genuine zero figures) stays.
    """
    total = mapping(measurements.get("coverage")).get("native_reported_cost_usd")
    value = _decimal(total)
    if value is None:
        return {}
    observed = set()
    for name in ("estimated_cost", "usage"):
        observed.update(_rows_of_text(mapping(measurements.get(name)).get("reasons")))
    if value == 0 and observed & _LEGACY_COST_GAPS:
        return {}
    estimated = mapping(measurements.get("estimated_cost"))
    pricing = set(_PRICING_ONLY)
    for row in _rows(measurements.get("request_prices")):
        pricing.update(_rows_of_text(row.get("reasons")))
    reasons = set(_rows_of_text(estimated.get("reasons"))) - pricing
    return {"value": total, "completeness": "partial" if reasons else "complete"}


def _rows_of_text(value: Any) -> list[str]:
    return [item for item in value if isinstance(item, str)] if isinstance(value, list) else []


def run_cost(measurements: dict) -> tuple[dict, str]:
    """A run's cost measurement and its source (ADR-023).

    A record from the run-cost change on names its Run Cost; an older one gets the same
    rule, its Reported Cost whenever it has one, else its Estimated Cost. Codex reports no
    cost, so a Codex run's cost is the estimate."""
    recorded = mapping(measurements.get("run_cost"))
    if recorded.get("source") in ("reported", "estimated"):
        return {k: v for k, v in recorded.items() if k != "source"}, recorded["source"]
    if "reported_cost" in measurements:
        reported = mapping(measurements.get("reported_cost"))
    else:
        reported = _legacy_reported_cost(measurements)
    if _decimal(reported.get("value")) is not None:
        return reported, "reported"
    return mapping(measurements.get("estimated_cost")), "estimated"


def _request_costs(measurements: dict, source: str) -> tuple[tuple[tuple[int, Decimal], ...], int]:
    """``(timestamp_ms, usd)`` of each request ``source`` gives a figure, and how many requests
    it leaves without one.

    A record written before ADR-019 has no reported per-request figures, so its weekly spend
    still comes from the price table's request prices even when its total is reported."""
    reported = source == "reported" and "request_reported_costs" in measurements
    rows = "request_reported_costs" if reported else "request_prices"
    prices = {
        row["response_id"]: _decimal(row.get("usd"))
        for row in _rows(measurements.get(rows))
        if isinstance(row.get("response_id"), str)
    }
    costs, unpriced = [], 0
    for request in _rows(measurements.get("requests")):
        response_id = request.get("response_id")
        usd = prices.get(response_id) if isinstance(response_id, str) else None
        stamp = timestamp_ms(request.get("timestamp_ms"))
        if usd is not None and stamp:
            costs.append((stamp, usd))
        else:
            unpriced += 1
    return tuple(sorted(costs)), unpriced


def measured_request_costs(measurements: dict) -> tuple[tuple[int, Decimal], ...]:
    """``(timestamp_ms, usd)`` of each priced request of a run's measurements, from the
    source its Run Cost takes, exactly as its record will charge them."""
    measurements = mapping(measurements)
    return _request_costs(measurements, run_cost(measurements)[1])[0]


def _reading(measurements: dict, stopped_at: datetime | None) -> UsageReading | None:
    return usage_reading(_value(measurements.get("subscription_usage")), stopped_at, WEEKLY)


def _fable_reading(measurements: dict, stopped_at: datetime | None) -> UsageReading | None:
    usage = measurements.get("subscription_usage")
    value = usage.get("fable") if isinstance(usage, dict) else None
    reading = usage_reading(value, stopped_at, FABLE)
    return reading if reading is not None and reading.provider == "claude" else None


def usage_reading(value: Any, stopped_at: datetime | None, window: str) -> UsageReading | None:
    if not isinstance(value, dict):
        return None
    percent, resets_at = number(value.get("utilization_percent")), instant(value.get("resets_at"))
    if percent is None or resets_at is None or value.get("provider") not in ("claude", "codex"):
        return None
    return UsageReading(
        value["provider"],
        percent,
        count(value.get("window_minutes")) or 0,
        resets_at,
        instant(value.get("observed_at")),
        stopped_at,
        window,
    )


def _score(value: Any) -> Score:
    value = mapping(value)
    return Score(
        value.get("evaluated") is True,
        number(value.get("pass_rate")),
        count(value.get("tests_passed")),
        count(value.get("tests_total")),
    )


def summarize(manifest: Any, scores: Any, path: Path) -> RunSummary | None:
    if not isinstance(manifest, dict) or not isinstance(manifest.get("run_id"), str):
        return None
    metadata = mapping(manifest.get("run_metadata"))
    execution = mapping(metadata.get("execution"))
    measurements = mapping(metadata.get("measurements"))
    provenance = mapping(metadata.get("provenance"))
    candidate_hash = manifest.get("candidate_hash") or path.parent.name
    stopped_at = instant(execution.get("stopped_at"))
    usage = _value(measurements.get("usage"))
    cost, cost_source = run_cost(measurements)
    login = metadata.get("login_profile")
    host_label = provenance.get("host_label")
    request_costs, unpriced = _request_costs(measurements, cost_source)
    stopped = execution.get("workspace_stopped")
    return RunSummary(
        run_id=manifest["run_id"],
        candidate_hash=str(candidate_hash),
        schema_version=_int(manifest.get("schema_version")),
        benchmark=manifest.get("benchmark") if isinstance(manifest.get("benchmark"), str) else None,
        run_date=instant(metadata.get("run_date") or manifest.get("run_date")),
        status=execution.get("status") if isinstance(execution.get("status"), str) else None,
        started_at=instant(execution.get("started_at")),
        stopped_at=stopped_at,
        budget_seconds=count(manifest.get("budget_seconds")),
        scores={
            suite: _score(mapping(scores).get(key))
            for suite, key in suite_keys(manifest.get("schema_version")).items()
        },
        cost=_decimal(cost.get("value")),
        cost_complete=cost.get("completeness") == "complete",
        cost_completeness=_text(cost.get("completeness")),
        cost_source=cost_source,
        unpriced_requests=unpriced,
        agent_turns=count(_value(mapping(measurements.get("agent_turns")).get("total"))),
        total_tokens=count(mapping(usage).get("total_tokens")),
        login_profile=login if isinstance(login, str) else None,
        host_label=host_label if isinstance(host_label, str) else None,
        candidate=candidate_display(
            metadata.get("candidate_definition"),
            str(candidate_hash),
            provenance.get("recipe_revision"),
        ),
        request_costs=request_costs,
        usage_reading=_reading(measurements, stopped_at),
        fable_usage_reading=_fable_reading(measurements, stopped_at),
        path=path,
        workspace_stopped=stopped if isinstance(stopped, bool) else None,
        recovery_of=_text(metadata.get("recovery_of")),
        execution_run_id=_text(metadata.get("execution_run_id")),
    )


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) else None


# What a record's own validation can raise on a hostile document, beyond its own error type.
RECORD_ERRORS = (
    InvalidRunRecordError,
    ValueError,
    TypeError,
    KeyError,
    AttributeError,
    RecursionError,
    OverflowError,
)


def validated_summary(manifest: Any, scores: Any, path: Path) -> RunSummary | None:
    """A summary of a Karn Run Record that passes the record's own validation, else None.

    Only a validated record may establish that a run is finished (RUN-MONITORING.md, Run
    stages); history itself shows every readable record.
    """
    try:
        KarnRunRecord(manifest, scores).validate()
    except RECORD_ERRORS:
        return None
    return summarize(manifest, scores, path)


def _state(path: Path) -> tuple[int, int] | None:
    try:
        info = os.stat(path, follow_symlinks=False)
    except OSError:
        return None
    return (info.st_mtime_ns, info.st_size)


class HistoryStore:
    """The Results Repo's records, re-read only where a record's files changed."""

    def __init__(
        self,
        results_repo: Path | None,
        bench_root: Path | None = None,
        *,
        on_read: Callable[[Path, tuple, Any, Any, RunSummary], None] | None = None,
    ):
        self.on_read = on_read
        """Called with each record's directory, its files' identities (the cache key, taken
        before reading), its two documents and its summary, whenever this store reads them."""
        self.results_repo = Path(results_repo) if results_repo is not None else None
        self.bench_root = Path(bench_root) if bench_root is not None else None
        self._cache: dict[Path, tuple[tuple, tuple | None, RunSummary | None]] = {}
        self._scoring: dict[str, tuple[tuple, ScoringData | None]] = {}
        self._scoring_checked: set[str] = set()
        """Benchmarks whose scoring files were already checked in this pass."""
        self._scoring_failed: dict[str, tuple] = {}
        """Benchmarks whose scoring data failed to load in this pass, with their files'
        state; retried the next pass."""
        self._volatile: set[Path] = set()
        """Records summarised while their benchmark's scoring data failed to load: kept for
        this process, never for the Monitor Cache, so another process derives them again."""
        self._exclusions: dict[str, str] = {}
        self._exclusions_key: tuple | None = None
        self.exclusion_error: str | None = None
        self.changed = False
        """A summary was added, replaced or dropped since the Monitor Cache last saved them."""

    def export(self) -> dict:
        """The summaries with their keys, for the Monitor Cache."""
        return {path: entry for path, entry in self._cache.items() if path not in self._volatile}

    def adopt(self, exported: object) -> None:
        """Take summaries a Monitor Cache kept; an entry of the wrong shape is left out."""
        exported = exported if isinstance(exported, dict) else {}
        self._cache = {
            path: entry
            for path, entry in exported.items()
            if isinstance(path, Path)
            and isinstance(entry, tuple)
            and len(entry) == 3
            and isinstance(entry[0], tuple)
            and (entry[1] is None or isinstance(entry[1], tuple))
            and (entry[2] is None or isinstance(entry[2], RunSummary))
        }
        self._volatile = set()
        self.changed = False

    def _record_dirs(self) -> list[Path]:
        results = self.results_repo / "results"
        found = []
        try:
            candidates = [
                entry for entry in os.scandir(results) if entry.is_dir(follow_symlinks=False)
            ]
        except OSError:
            return found
        for candidate in candidates:
            try:
                runs = list(os.scandir(candidate.path))
            except OSError:
                continue
            found.extend(
                Path(run.path)
                for run in runs
                if run.name != "candidate" and run.is_dir(follow_symlinks=False)
            )
        return found

    def _refresh_exclusions(self) -> None:
        root = self.results_repo / "exclusions"
        try:
            key = tuple(sorted((str(path), _state(path)) for path in root.glob("*/*.json")))
        except OSError:
            key = ()
        if key == self._exclusions_key:
            return
        self._exclusions_key = key
        try:
            loaded = load_exclusions(self.results_repo)
        except ExclusionError as error:
            self.exclusion_error = str(error)
            return
        self.exclusion_error = None
        self._exclusions = {run_id: exclusion.reason for run_id, exclusion in loaded.items()}

    def _scoring_for(self, summary: RunSummary | None) -> tuple[tuple | None, ScoringData | None]:
        """The current scoring data of a record's benchmark, re-read only when its files
        change, keyed by their file states."""
        benchmark = summary.benchmark if summary is not None else None
        if self.bench_root is None or not _benchmark_id(benchmark):
            # An id that is no single directory name never builds a path: no score.
            return None, None
        cached = self._scoring.get(benchmark)
        if cached is not None and benchmark in self._scoring_checked:
            return cached
        if benchmark in self._scoring_failed:
            return self._scoring_failed[benchmark], None
        self._scoring_checked.add(benchmark)
        # A score also depends on what no stat'ed file shows: the target ids the audited
        # tests' directories give, and whether the benchmark loads at all (its workspace
        # there). Both go into the state, so a summary outlives neither.
        # The targets are resolved once, and that one resolution both keys the state and
        # loads the data, so no score is kept under targets other than the ones it used. The
        # files are stat'ed under the root the loader resolved, the one it reads.
        resolved = None
        try:
            # The configured checkout must be reachable as given: the loader resolves the path
            # itself and could otherwise read a directory the configured one cannot reach.
            os.stat(self.bench_root / "benchmarks" / benchmark)
            resolved = benchmark_scoring_targets(self.bench_root, benchmark)
            inputs: tuple = ("targets", *resolved[1])
            root = Path(resolved[0])
        except Exception as error:  # noqa: BLE001 -- a broken checkout only hides the score.
            inputs = ("unavailable", type(error).__name__)
            root = self.bench_root / "benchmarks" / benchmark
        files = tuple(file_identity(root / name) for name in (*SCORING_FILES, "config.json"))
        state = (*files, _digest(inputs))
        if cached is None or cached[0] != state:
            try:
                if resolved is None:
                    raise LookupError("the benchmark's scoring targets did not resolve")
                data = load_scoring_data(*resolved)
            except Exception:  # noqa: BLE001 -- a broken checkout only hides the score.
                # Not kept: the next pass tries again, and nothing derived meanwhile is saved.
                self._scoring.pop(benchmark, None)
                self._scoring_failed[benchmark] = state
                return state, None
            cached = (state, data)
            self._scoring[benchmark] = cached
        return cached

    def _scoring_failed_for(self, summary: RunSummary | None) -> bool:
        return summary is not None and summary.benchmark in self._scoring_failed

    def _summary(self, key: tuple, manifest: Path, scores: Path, run_dir: Path) -> tuple:
        """The record's entry, whether its reads were settled, and whether its benchmark's
        scoring data failed to load."""
        manifest_document, manifest_settled = read_json_settled(manifest)
        scores_document, scores_settled = read_json_settled(scores)
        settled = manifest_settled and scores_settled
        summary = summarize(manifest_document, scores_document, run_dir)
        if self.on_read is not None and summary is not None and settled:
            self.on_read(run_dir, key, manifest_document, scores_document, summary)
        state, data = self._scoring_for(summary)
        failed = summary is not None and summary.benchmark in self._scoring_failed
        if summary is not None and data is not None:
            try:
                net_card = derive(record_grade(manifest_document, scores_document), data)
            except RECORD_ERRORS:
                net_card = {"available": False, "reason": "unreadable_grade"}
            summary = replace(summary, net_card=net_card)
        return (key, state, summary), settled, failed

    def runs(self) -> list[RunSummary]:
        """Every readable record, newest first, with its Exclusion's reason when excluded."""
        if self.results_repo is None:
            return []
        self._refresh_exclusions()
        self._scoring_checked.clear()
        self._scoring_failed.clear()
        seen, summaries = set(), []
        for run_dir in self._record_dirs():
            manifest, scores = run_dir / "manifest.json", run_dir / "scores.json"
            key = (file_identity(manifest), file_identity(scores))
            seen.add(run_dir)
            cached = self._cache.get(run_dir)
            stale = cached is None or cached[0] != key
            if not stale:
                state, data = self._scoring_for(cached[2])
                # A summary derived while its scoring data failed to load is derived again
                # once the data loads.
                stale = cached[1] != state or (run_dir in self._volatile and data is not None)
                if not stale and data is None and self._scoring_failed_for(cached[2]):
                    # Its scoring data failed to load this pass, with every file unchanged:
                    # show no score, as a store reading it now would, keep that for this
                    # process only, and derive the score again once the data loads.
                    if cached[2].net_card is not None:
                        cached = (cached[0], cached[1], replace(cached[2], net_card=None))
                        self._cache[run_dir] = cached
                        self.changed = True
                    self._volatile.add(run_dir)
            if stale:
                cached, settled, failed = self._summary(key, manifest, scores, run_dir)
                if not settled:
                    # A read that failed for a moment judges nothing: the next pass reads again.
                    self._cache.pop(run_dir, None)
                    self._volatile.discard(run_dir)
                else:
                    self._cache[run_dir] = cached
                    if failed:
                        self._volatile.add(run_dir)
                    else:
                        self._volatile.discard(run_dir)
                    self.changed = True
            if cached[2] is not None:
                summaries.append(cached[2])
        for gone in set(self._cache) - seen:
            del self._cache[gone]
            self._volatile.discard(gone)
            self.changed = True
        result = [
            _with_exclusion(summary, self._exclusions.get(summary.run_id)) for summary in summaries
        ]
        return sorted(
            result,
            key=lambda run: (
                run.run_date.timestamp() if run.run_date else float("-inf"),
                run.run_id,
            ),
            reverse=True,
        )


def _benchmark_id(value: Any) -> bool:
    """A record's benchmark as the benchmark loader accepts it: one directory name."""
    return is_benchmark_id(value)


def _digest(value: tuple) -> int:
    """A short integer for a tuple of strings, so it can sit in a file-state key."""
    text = "\0".join(str(item) for item in value)
    return int.from_bytes(hashlib.sha256(text.encode()).digest()[:7], "big")


def _with_exclusion(summary: RunSummary, reason: str | None) -> RunSummary:
    return summary if summary.excluded == reason else replace(summary, excluded=reason)


@dataclass(frozen=True)
class RepoFreshness:
    last_fetch: datetime | None
    behind: int | None
    """Commits on the remote-tracking branch not in HEAD, by local refs only."""


def _git(repo: Path, *arguments: str) -> str | None:
    # Local refs only: never take optional locks, prompt, or lazily fetch missing objects.
    environment = {
        **os.environ,
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_NO_LAZY_FETCH": "1",
    }
    try:
        result = subprocess.run(
            ["git", "-C", str(repo), *arguments],
            capture_output=True,
            timeout=GIT_TIMEOUT,
            check=False,
            env=environment,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout.decode(errors="replace").strip() if result.returncode == 0 else None


def repo_freshness(results_repo: Path | None) -> RepoFreshness:
    """When the clone last fetched and how far it trails; never contacts the remote."""
    if results_repo is None:
        return RepoFreshness(None, None)
    fetch_head = _git(
        results_repo, "rev-parse", "--path-format=absolute", "--git-path", "FETCH_HEAD"
    )
    last_fetch = None
    if fetch_head:
        try:
            last_fetch = datetime.fromtimestamp(os.stat(fetch_head).st_mtime).astimezone()
        except OSError:
            last_fetch = None
    behind = _git(results_repo, "rev-list", "--count", "HEAD..@{upstream}")
    return RepoFreshness(last_fetch, int(behind) if behind and behind.isdigit() else None)
