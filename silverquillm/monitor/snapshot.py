"""One poll of everything the dashboard shows, and the follows a run details view needs.

``Monitor.snapshot()`` is called on each refresh (two seconds by default); it re-reads only
what changed. Live output is followed in the background per running run, so a view polls
``Monitor.output`` for lines newer than the last sequence number it showed.
"""

from __future__ import annotations

import os
import subprocess
import time
from collections import defaultdict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from silverquillm.host_config import (
    LOCATIONS,
    HostConfig,
    HostConfigError,
    ResolvedLocation,
    config_path,
    load_host_config,
    resolve_location,
    resolve_locations,
)
from silverquillm.karn.cooldowns import is_fable
from silverquillm.karn.definition import KarnError
from silverquillm.karn.model_server import GpuReading, read_gpus
from silverquillm.karn.provenance import host_label as resolve_host_label

from .containers import RUN_CONTAINER_PREFIX, RunContainer, run_containers
from .costs import ProvisionalCost
from .details import RecordDetail, WorkspaceView, record_detail, workspace_view
from .disk_cache import CORRUPT, MonitorCache, new_generation
from .estimates import WEEK, WeeklyUsage, estimated_percent
from .gpus import GpuSlotStatus, OrphanedSchedule, gpu_slot_statuses, orphaned_gpu_schedules
from .history import (
    HistoryStore,
    RepoFreshness,
    RunSummary,
    UsageReading,
    repo_freshness,
)
from .live import LiveRun, RecordCache, Stage, live_runs, run_candidate_hash
from .locks import PROC_LOCKS, held_locks
from .output import (
    LogFollower,
    LogLine,
    live_codex_reading,
    profile_redactions,
    retained_lines,
    sampled_claude_readings,
)
from .pools import ProfileStatus, account_slots, login_profiles
from .queue import QueuedBatch, batch_runs, dispatch_mode, ledger_status, queued_batches
from .usage import UsageInputs, accountable, canonical_login, profile_usage

CODEX_READING_SECONDS = 30.0
OUTPUT_WITHHELD = (
    "live output withheld: this run's Login Profile cannot be read to redact it; retrying"
)
HISTORY_SECONDS = 10.0
OBSERVED_PROFILES = 64
"""At most this many Login Profile windows keep a live-observed reading after their run ends."""
HOLDING_STAGES = frozenset({Stage.STARTING, Stage.RUNNING})
FINISHED_WINDOW = timedelta(days=7)
# A deeply nested file recurses; an unknown ``~user`` path fails to expand.
CONFIG_ERRORS = (HostConfigError, RecursionError, RuntimeError, ValueError, OSError)


def _config_message(error: Exception) -> str:
    if isinstance(error, HostConfigError):
        return str(error)
    return f"host configuration unreadable: {type(error).__name__}"


@dataclass(frozen=True)
class RunView:
    run: LiveRun
    estimated_percent: float | None
    """None without comparable history (RUN-MONITORING.md, Dashboard)."""
    cost: Decimal | None
    """The record's Run Cost once the run has one (``cost_recorded``), else the provisional
    one shown with ``~``; None when neither is known."""
    unpriced_requests: int
    request_costs: tuple[tuple[int, Decimal], ...]
    """``(timestamp_ms, usd)`` per priced request, oldest first, for a sparkline."""
    cost_recorded: bool = False
    cost_completeness: str | None = None
    """The recorded measurement's completeness; None while the cost is provisional."""
    cost_source: str | None = None
    """``reported`` (the native CLI's figure) or ``estimated`` (the price table), recorded or
    provisional alike (ADR-023); None when no cost is known."""
    conflicting_requests: int = 0
    """Live observations of one request that disagree, each charged once."""

    def budget_fraction(self, now: datetime) -> float | None:
        elapsed = self.run.elapsed_seconds(now)
        if elapsed is None or not self.run.budget_seconds:
            return None
        return min(1.0, elapsed / self.run.budget_seconds)


@dataclass(frozen=True)
class ProfileView:
    status: ProfileStatus
    weekly: WeeklyUsage | None
    run_id: str | None
    """The live run holding this Login Profile, when one does and it can be told
    (``Monitor._holders``)."""
    fable: WeeklyUsage | None = None
    """Claude's Fable limit, once a reading of it has been seen for this profile."""
    fable_run: bool = False
    """The run holding this profile (``run_id``) is a Fable model's."""
    observed: tuple[UsageReading, ...] = ()
    """The readings seen live for this profile's account that ``weekly`` and ``fable`` were
    estimated from (``Monitor._observe``), which its records may not hold yet: a Usage Limit
    set from the monitor is checked with them."""
    account_slots: tuple[str, ...] = ()
    """The other slots signed in to the same subscription account."""

    @property
    def shown(self) -> WeeklyUsage | None:
        """The one figure the dashboard shows: the Fable limit while a Fable run holds the
        profile and a reading of it exists, else the weekly window."""
        return self.fable if self.fable_run and self.fable is not None else self.weekly

    @property
    def shows_fable(self) -> bool:
        return self.fable_run and self.fable is not None


@dataclass(frozen=True)
class Counts:
    queued: int
    live: int
    finished_recent: int
    finished_total: int


@dataclass(frozen=True)
class MonitorSnapshot:
    taken_at: datetime
    locations: Mapping[str, ResolvedLocation]
    config_file: Path
    config_error: str | None
    docker_error: str | None
    running: list[RunView]
    queued: list[QueuedBatch]
    profiles: list[ProfileView]
    counts: Counts
    repo: RepoFreshness
    exclusion_error: str | None
    host_label: str | None = None
    """This host's label; only records naming it count toward its Login Profiles."""
    records: Mapping[str, RunSummary] = field(default_factory=dict)
    """The validated record that applies to each local execution this pass, Finished or not,
    keyed by the execution's run id: the record a run details view takes its facts from."""
    dispatch: str = "running"
    """The queue's dispatch mode: ``running``, ``paused`` or ``draining``."""
    ledger: str = "none"
    """The queue ledger: ``none`` (not yet written), ``ok``, or ``damaged``."""
    ledger_error: str | None = None
    """Why a damaged ledger stops every dispatch."""
    batch_runs: Mapping[str, tuple[str, int] | None] = field(default_factory=dict)
    """Each started run's batch and entry from the retained state files, independent of the
    Batch TOMLs; ``None`` when two entries claim the run."""
    gpu_slots: list[GpuSlotStatus] = field(default_factory=list)
    """This host's GPU Slots, empty on a host with no local model server."""
    orphaned_gpu_schedules: list[OrphanedSchedule] = field(default_factory=list)
    """Cooldown Schedules of GPU Slot values ``gpu_slots`` no longer lists."""
    max_live_runs: int | None = None
    """The host configuration's cap on live scheduler runs, as read for this snapshot; None
    for no cap, and also when the file cannot be read (``config_error`` then says so)."""


@dataclass
class _Live:
    run: LiveRun
    cost: ProvisionalCost
    follower: LogFollower | None = None
    withheld: str | None = None
    """Why the run's live output is not shown; the follower starts once it can redact."""


def _filesystem_path(path: Path) -> Path:
    """``path`` anchored to the working directory and otherwise used as given: never
    normalised or canonicalised, so the kernel resolves every ``..`` and link on each open,
    as it does for every other command. A component the configured path cannot reach (missing,
    or without search permission) makes every open through it fail, rather than naming a
    sibling the configured path does not reach."""
    return Path(os.path.join(os.getcwd(), path))


def _anchored(location: ResolvedLocation) -> ResolvedLocation:
    """A location whose path is the one the monitor polls, caches under and acts on."""
    if location.path is None:
        return location
    return replace(location, path=_filesystem_path(Path(location.path)))


def _local_host_label(environ, hostname, config) -> str | None:
    """This host's label as run provenance records it; None when it is invalid."""
    try:
        return resolve_host_label(environ, hostname, config)[0]
    except KarnError:
        return None


def _newer(reading: UsageReading, than: UsageReading | None) -> bool:
    if than is None:
        return True
    return (reading.effective_at, reading.observed_at is not None) > (
        than.effective_at,
        than.observed_at is not None,
    )


@dataclass
class Monitor:
    given: Mapping[str, Path | str | None] = field(default_factory=dict)
    environ: Mapping[str, str] | None = None
    docker: Callable[[], tuple[list[RunContainer], str | None]] = run_containers
    proc_locks: Path = PROC_LOCKS
    popen: Callable[..., subprocess.Popen] = subprocess.Popen
    clock: Callable[[], datetime] = lambda: datetime.now(UTC)
    follow_output: bool = True
    # One-shot use (``top --json``) follows no log: it samples each running Claude
    # container's recent log once per snapshot for a live usage reading instead.
    sample_usage: bool = False
    hostname: Callable[[], str] | None = None
    gpu_reader: Callable[[], GpuReading] | None = None
    """Reads ``nvidia-smi``; by default as one of the host's probes, honouring an in-flight one
    without recording its own, since the monitor writes nothing."""
    persist_cache: bool = False
    """Keep what the poll derives from files in the Monitor Cache under the state root."""
    rebuild_cache: bool = False
    """Start from an empty cache and replace the Monitor Cache's generation with this one."""
    cache_dir: Path | None = None
    """Where the Monitor Cache lives instead of ``<state_root>/cache/monitor``."""
    cache_wait: float = 0.0
    """How long a rebuild waits for another writer's lock before trying again on a later
    poll; a one-shot ``top --json`` waits, the dashboard never blocks its poll."""

    def __post_init__(self):
        self._config_error: str | None = None
        try:
            self.config: HostConfig = load_host_config(environ=self.environ)
        except CONFIG_ERRORS as error:
            # A broken file is reported in every snapshot, never fatal to the monitor.
            self._config_error = _config_message(error)
            self.config = HostConfig(path=config_path(self.environ), loaded=False)
        self.locations = {key: _anchored(location) for key, location in self._resolve().items()}
        self.host_label = _local_host_label(self.environ, self.hostname, self.config)
        self._records = RecordCache()
        self.history_store = HistoryStore(
            self.path("results_repo"),
            self.path("bench_root"),
            on_read=self._prime_record,
        )
        self._history: list[RunSummary] = []
        self._history_at = float("-inf")
        self._live: dict[str, _Live] = {}
        self._codex_readings: dict[str, tuple[float, UsageReading | None]] = {}
        self._observed: dict[tuple[str, str], UsageReading] = {}
        self._repo = RepoFreshness(None, None)
        self._stopping = False
        self._disk: MonitorCache | None = None
        self._generation: str | None = None
        self._force_save = False
        self._header_error: str | None = None
        self._repair = False  # an unusable cache file seen on a poll waits to be replaced
        if self.persist_cache:
            self._open_cache()

    def _open_cache(self) -> None:
        state_root = self.path("state_root")
        if self.cache_dir is not None:
            self._disk = MonitorCache(_filesystem_path(Path(self.cache_dir)))
        elif state_root is not None:
            self._disk = MonitorCache(state_root / "cache" / "monitor", root=state_root)
        else:
            return
        if self.rebuild_cache:
            self._generation, self._force_save = new_generation(), True
            return
        self._adopt(self._disk.load())

    def _adopt(self, loaded) -> None:
        if loaded is None:
            return
        self._generation = loaded.generation
        self._records.adopt(loaded.payload.get("records"))
        self.history_store.adopt(loaded.payload.get("history"))
        self._history_at = float("-inf")  # serve history through the adopted entries now
        # The adopted generation discharges what this monitor had waiting to write, and with
        # it the error that kept it waiting; a load error was already cleared by the load.
        self._repair = False
        if self._disk is not None:
            self._disk.write_error = None

    def _save_cache(self) -> None:
        """Keep what this poll derived, once something changed; a rebuild always writes."""
        disk = self._disk
        if disk is None:
            return
        if not (
            self._force_save or self._repair or self._records.changed or self.history_store.changed
        ):
            return
        payload = {"records": self._records.export(), "history": self.history_store.export()}
        generation = self._generation or new_generation()
        force = self._force_save
        try:
            outcome = disk.save(
                payload,
                generation,
                expected=self._generation,
                force=force,
                wait=self.cache_wait if force else 0.0,
            )
            if outcome == "adopt":
                # A rebuild elsewhere replaced the generation: it wins over what this one
                # kept. Only a file that is itself corrupt is replaced; one that failed to
                # read for a moment stays, and this poll's work waits for a later save.
                loaded = disk.load()
                if loaded is not None:
                    self._adopt(loaded)
                    return
                if disk.load_failure != CORRUPT:
                    disk.write_error = (
                        "monitor cache not written: a newer generation could not be read; "
                        "trying again"
                    )
                    return
                # Replace the unusable file only while it is still the very file this writer
                # found unusable: a repair or rebuild another writer swapped in meanwhile wins.
                outcome = disk.save(
                    payload,
                    generation,
                    expected=self._generation,
                    force=False,
                    replace=disk.diagnosed,
                )
                if outcome == "adopt":
                    loaded = disk.load()
                    if loaded is not None:
                        self._adopt(loaded)
                    return
        except Exception as error:  # noqa: BLE001 -- the cache never fails a poll
            disk.write_error = f"monitor cache not written: {error}"
            return
        if outcome == "written":
            self._generation, self._force_save, self._repair = generation, False, False
            self._records.changed = self.history_store.changed = False

    @property
    def cache_rebuild_pending(self) -> bool:
        """A rebuild this monitor was asked for is not yet on disk."""
        return self._disk is not None and self.rebuild_cache and self._force_save

    @property
    def cache_error(self) -> str | None:
        """Why the Monitor Cache could not be written, while it cannot; None otherwise."""
        disk = self._disk
        if disk is None:
            return None
        error = disk.write_error or self._header_error or disk.load_error
        if self.cache_rebuild_pending and error is None:
            return f"monitor cache rebuild not written yet: {disk.lock_path}"
        return error

    def _resolve(self) -> dict[str, ResolvedLocation]:
        try:
            return resolve_locations(self.given, environ=self.environ, config=self.config)
        except CONFIG_ERRORS as error:
            self._config_error = self._config_error or _config_message(error)
        locations = {}
        for key in LOCATIONS:
            try:
                locations[key] = resolve_location(
                    key, self.given.get(key), environ=self.environ, config=self.config
                )
            except CONFIG_ERRORS:
                locations[key] = ResolvedLocation(key, None, "unset")
        return locations

    def path(self, key: str) -> Path | None:
        """A location anchored to the working directory and used as given (``_anchored``).
        Every path the monitor polls, keys records by, keeps in the Monitor Cache or acts on
        is this one, and the snapshot reports it, so a relative flag or environment variable
        reuses the same cache as long as the working directory is the same."""
        return self.locations[key].path

    def _follow_rebuild(self) -> None:
        """Adopt a generation another caller wrote since this monitor last read or wrote
        the cache, so an operator's ``--rebuild-cache`` reaches an open dashboard even while
        it has nothing of its own to save. Costs one header read per poll."""
        disk = self._disk
        if disk is None or self._force_save:
            return
        kind, _, current = disk.probe()
        if kind == "unreadable":
            self._header_error = "monitor cache unreadable for a moment; trying again"
            return
        self._header_error = None  # the header read; a pending write's error stays its own
        if kind == "unusable":
            # Corrupt, linked, oversized or foreign: the load diagnoses this very file, its
            # error shows, and the next save replaces it only while it is still that file.
            disk.load()
            self._repair = True
            return
        if kind == "absent" or current == self._generation:
            return
        loaded = disk.load()
        if loaded is not None:
            self._adopt(loaded)

    def _prime_record(self, directory, identity, manifest, scores, summary: RunSummary) -> None:
        # This host's records are judged for spend (``accountable``) and for its run
        # directories' finality, so judge them from the documents history already read.
        if self.host_label is not None and summary.host_label == self.host_label:
            self._records.prime_published(directory, identity, manifest, scores)

    def history(self, *, refresh: bool = False) -> list[RunSummary]:
        """Every record in the Results Repo clone, newest first; re-read at most every 10 s."""
        if refresh or time.monotonic() - self._history_at >= HISTORY_SECONDS:
            self._history = self.history_store.runs()
            self._repo = repo_freshness(self.path("results_repo"))
            self._history_at = time.monotonic()
        return self._history

    def _track(self, runs: list[LiveRun]) -> None:
        current = {run.run_id: run for run in runs}
        for run_id in set(self._live) - set(current):
            entry = self._live.pop(run_id)
            if entry.follower is not None:
                # The run's record may keep only an untimed copy of what was seen live.
                for reading in entry.follower.readings:
                    self._observe(entry.run.login_profile, reading)
                entry.follower.stop()
        for run_id, run in current.items():
            entry = self._live.get(run_id)
            if entry is None:
                entry = self._live[run_id] = _Live(
                    run, ProvisionalCost(run.run_dir, run.telemetry_adapter)
                )
            entry.run = run
            if run.native_telemetry:
                entry.cost.update()
            if (
                self.follow_output
                and not self._stopping
                and entry.follower is None
                and run.container is not None
                and run.stage is Stage.RUNNING
            ):
                redactions = profile_redactions(self.path("state_root"), run.login_profile)
                if redactions is None:
                    # Unredacted docker logs never reach a view: wait for the stored login.
                    entry.withheld = OUTPUT_WITHHELD
                    continue
                entry.withheld = None
                entry.follower = LogFollower(
                    RUN_CONTAINER_PREFIX + run_id, redactions, popen=self.popen
                )
                entry.follower.start()
                if self._stopping:  # shutdown began while it was starting
                    entry.follower.signal_stop()

    def _codex_reading(self, login: str) -> UsageReading | None:
        checked = self._codex_readings.get(login)
        if checked is None or time.monotonic() - checked[0] >= CODEX_READING_SECONDS:
            checked = (time.monotonic(), live_codex_reading(self.path("state_root"), login))
            self._codex_readings[login] = checked
        return checked[1]

    def _observe(self, login: str | None, reading: UsageReading | None) -> None:
        """Keep the newest reading of each window seen live for ``login`` beyond the follower
        that saw it."""
        if login is None or reading is None or reading.effective_at is None:
            return
        key = (login, reading.window)
        if _newer(reading, self._observed.get(key)):
            self._observed[key] = reading

    def _observed_readings(self, now: datetime) -> dict[tuple[str, str], UsageReading]:
        # A reading speaks for one window past its reset at most (estimates.weekly_usage).
        self._observed = {
            key: reading
            for key, reading in self._observed.items()
            if now < reading.resets_at + WEEK
        }
        if len(self._observed) > OBSERVED_PROFILES:
            newest = sorted(self._observed.items(), key=lambda item: item[1].effective_at)
            self._observed = dict(newest[-OBSERVED_PROFILES:])
        return self._observed

    def _profiles(
        self,
        profiles: list[ProfileStatus],
        history: list[RunSummary],
        local: list[RunSummary],
        now: datetime,
    ) -> list[ProfileView]:
        inputs = UsageInputs.from_records(
            profiles, accountable(history, self.host_label, self._records), local
        )
        for run_id, entry in self._live.items():
            login = entry.run.login_profile
            if login is None:
                continue
            if run_id not in inputs.executions:
                inputs.add_costs(
                    login,
                    (
                        (row.timestamp_ms, row.usd)
                        for row in entry.cost.requests
                        if row.usd is not None
                    ),
                    entry.run.candidate.model,
                )
            if entry.follower is not None:
                for reading in entry.follower.readings:
                    self._observe(login, reading)
            elif (
                self.sample_usage
                and entry.run.provider == "claude"
                and entry.run.stage is Stage.RUNNING
                and entry.run.container is not None
            ):
                for reading in sampled_claude_readings(
                    RUN_CONTAINER_PREFIX + run_id, popen=self.popen
                ):
                    self._observe(login, reading)
            if entry.run.provider == "codex" and entry.run.stage is Stage.RUNNING:
                self._observe(login, self._codex_reading(login))
        observed: defaultdict[str, list[UsageReading]] = defaultdict(list)
        for (login, _), reading in self._observed_readings(now).items():
            login = canonical_login(login, profiles)
            inputs.add_reading(login, reading)
            observed[login].append(reading)
        holders = self._holders(profiles)
        views = []
        for profile in profiles:
            usage = profile_usage(
                profile.ref, profile.provider, inputs, self.config.usage_rates, now
            )
            holder = holders.get(profile.ref)
            views.append(
                ProfileView(
                    profile,
                    usage.weekly,
                    holder,
                    usage.fable,
                    holder is not None and is_fable(self._live[holder].run.candidate.model),
                    tuple(inputs.shared(observed, profile.ref)),
                    tuple(p.slot for p in account_slots(profile, profiles)),
                )
            )
        return views

    def _holders(self, profiles: list[ProfileStatus]) -> dict[str, str]:
        """The one live run holding each Login Profile, where it can be told.

        A profile is held only while its login lock is held, and only by a Starting or Running
        run: the runner releases the login before grading, so a run still Grading, Recording or
        awaiting recovery holds nothing even though its run input names the profile. When the
        profile's login journal names a run, that run is the holder; with no journal, the one
        such run naming the profile is. Anything else (a free profile, a journal naming another
        or no run, two candidates) has no holder (RUN-MONITORING.md, The Fable limit).
        """
        candidates: dict[str, list[str]] = defaultdict(list)
        for run_id, entry in self._live.items():
            login = canonical_login(entry.run.login_profile, profiles)
            if login is not None and entry.run.stage in HOLDING_STAGES:
                candidates[login].append(run_id)
        holders = {}
        for profile in profiles:
            if profile.busy is not True:
                continue
            found = candidates.get(profile.ref, [])
            if profile.pending:
                if profile.pending_run in found:
                    holders[profile.ref] = profile.pending_run
            elif len(found) == 1:
                holders[profile.ref] = found[0]
        return holders

    def _view(self, run: LiveRun, history: list[RunSummary], now: datetime) -> RunView:
        percent = (
            estimated_percent(run, history, now)
            if run.stage not in (Stage.NEEDS_RECOVER, Stage.UNKNOWN)
            else None
        )
        cost = self._live[run.run_id].cost
        record = run.record
        if record is not None:
            return RunView(
                run,
                percent,
                record.cost,
                record.unpriced_requests,
                record.request_costs,
                cost_recorded=True,
                cost_completeness=record.cost_completeness or "missing",
                cost_source=record.cost_source if record.cost is not None else None,
            )
        total = cost.total if run.native_telemetry else None
        return RunView(
            run,
            percent,
            total,
            cost.unpriced,
            tuple((row.timestamp_ms, row.usd) for row in cost.requests if row.usd is not None),
            conflicting_requests=cost.conflicts,
            cost_source=None if total is None else cost.source,
        )

    def snapshot(self) -> MonitorSnapshot:
        # First, and before any sample of the host: a cold scan takes long, and a run launched
        # during it must be sampled with its container and lock, not found on disk without them.
        # Its reads also judge this host's published records.
        self._follow_rebuild()
        history = self.history()
        now = self.clock()
        containers, docker_error = self.docker()
        held = held_locks(self.proc_locks)
        profiles = login_profiles(self.path("state_root"), held, now=now)
        runs = live_runs(
            self.path("runs_dir"),
            containers,
            held,
            results_repo=self.path("results_repo"),
            pending_logins={profile.pending_run for profile in profiles if profile.pending_run},
            cache=self._records,
        )
        self._track(runs)
        views = [self._view(run, history, now) for run in runs]
        queued = queued_batches(self.path("batches_dir"))
        dispatch = dispatch_mode(self.path("batches_dir"))
        ledger, ledger_error = ledger_status(self.path("batches_dir"))
        max_live_runs, cap_error = self._max_live_runs()
        recent = now - FINISHED_WINDOW
        counts = Counts(
            queued=sum(
                len(batch.runs)
                for batch in queued
                if batch.status not in ("unsupported_legacy_batch", "error")
            ),
            live=len(runs),
            finished_recent=sum(1 for run in history if run.run_date and run.run_date >= recent),
            finished_total=len(history),
        )
        snapshot = MonitorSnapshot(
            taken_at=now,
            locations=self.locations,
            config_file=self.config.path,
            config_error=self._config_error or cap_error,
            docker_error=docker_error,
            running=views,
            queued=queued,
            profiles=self._profiles(profiles, history, self._records.applicable_records(), now),
            counts=counts,
            repo=self._repo,
            exclusion_error=self.history_store.exclusion_error,
            host_label=self.host_label,
            records=self._records.applicable_by_run(),
            dispatch=dispatch,
            ledger=ledger,
            ledger_error=ledger_error,
            batch_runs=batch_runs(self.path("batches_dir")),
            gpu_slots=self._gpu_slots(held, runs, now),
            orphaned_gpu_schedules=orphaned_gpu_schedules(
                self.path("state_root"), self.config.gpu_slots, now=now
            ),
            max_live_runs=max_live_runs,
        )
        self._save_cache()
        return snapshot

    def _max_live_runs(self) -> tuple[int | None, str | None]:
        """The cap read from the host configuration afresh, so a snapshot's cap is never older
        than its ``taken_at``; an unreadable file is no cap and a config error message."""
        try:
            return load_host_config(environ=self.environ).max_live_runs, None
        except CONFIG_ERRORS as error:
            return None, _config_message(error)

    def _read_gpus(self) -> GpuReading:
        if self.gpu_reader is not None:
            return self.gpu_reader()
        state_root = self.path("state_root")
        return read_gpus(state_root=state_root, record=False) if state_root else read_gpus()

    def _gpu_slots(self, held, runs, now: datetime) -> list[GpuSlotStatus]:
        """Only a host configured for a local model server has GPU Slots to show."""
        if self.config.gpu_slots is None and not self.config.llama_cpp:
            return []
        return gpu_slot_statuses(
            self.path("state_root"), self.config.gpu_slots, held, self._read_gpus(), runs, now=now
        )

    def output(self, run_id: str, stream: str | None = None, since: int = 0) -> list[LogLine]:
        """Redacted output lines of a run after sequence number ``since``.

        A live run's lines come from its follower; a finished or stopped one's from the
        retained ``host/*.log`` files in its run directory, when this host has them.
        """
        entry = self._live.get(run_id)
        if entry is not None and entry.follower is not None:
            return entry.follower.lines_since(since, stream)
        if entry is not None and entry.withheld:
            return []
        run_dir = self.run_dir(run_id)
        if run_dir is None:
            return []
        streams = (stream,) if stream else ("stdout", "stderr")
        lines = [line for name in streams for line in retained_lines(run_dir, name)]
        # Retained streams number their lines separately; together they are renumbered.
        lines = [replace(line, seq=index) for index, line in enumerate(lines, 1)]
        return [line for line in lines if line.seq > since]

    def output_status(self, run_id: str) -> str | None:
        """Why a live run's output is withheld, or None when it is shown."""
        entry = self._live.get(run_id)
        return entry.withheld if entry is not None else None

    def run_dir(self, run_id: str) -> Path | None:
        """The run's directory on this host: the live one, else under the run directory."""
        entry = self._live.get(run_id)
        if entry is not None:
            return entry.run.run_dir
        runs_dir = self.path("runs_dir")
        if runs_dir is None or "/" in run_id or run_id.startswith(".") or not run_id:
            return None
        return Path(runs_dir) / run_id

    def local_candidate_hash(self, run_id: str) -> str | None:
        """The Candidate Hash this host's run directory for ``run_id`` was launched with."""
        return run_candidate_hash(self.run_dir(run_id))

    def workspace(self, run_id: str) -> WorkspaceView:
        """The run's snapshot timeline and the agent's commits, when this host has them."""
        return workspace_view(self.run_dir(run_id))

    def record_detail(self, summary: RunSummary) -> RecordDetail | None:
        """Requests, cost breakdown and failure facts from a recorded run's Run Record."""
        return record_detail(summary.path)

    def provisional_requests(self, run_id: str):
        entry = self._live.get(run_id)
        return entry.cost.requests if entry is not None else []

    def begin_shutdown(self) -> None:
        """Stop every log follower without waiting, and start no new ones.

        Safe from any thread while a poll is in progress; ``close`` still does the waiting.
        """
        self._stopping = True
        for entry in list(self._live.values()):
            if entry.follower is not None:
                entry.follower.signal_stop()

    def close(self) -> None:
        self._stopping = True
        for entry in list(self._live.values()):
            if entry.follower is not None:
                entry.follower.stop()
        self._live.clear()
