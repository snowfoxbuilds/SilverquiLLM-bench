"""One data-collection lifecycle shared by direct runs and batches."""

from __future__ import annotations

import contextlib
import dataclasses
import fcntl
import functools
import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path

from silverquillm.benchmark_targets import target_cards
from silverquillm.evaluator import _target_card_id, fdn_target_card_ids
from silverquillm.queue_state import _write_atomically
from silverquillm.review.layout import check_review_item
from silverquillm.review.runs import harvest, load_review_task, settle_outcome

from .baseline import BaselineStore, baseline_comparison, baseline_reference_grade
from .benchmark import load_benchmark, stage_benchmark
from .definition import KarnError, canonical, load_candidate
from .exclusions import exclude_by_rule
from .grader import DEFAULT_GRADING_TIMEOUT, ContainerGrader, GraderError, select_grader
from .grading_inputs import grading_inputs
from .host import DEFAULT_BUDGET_SECONDS, DockerHost, HostResult
from .login import LOGIN_PLUGINS, LoginProfile
from .login_pool import DEFAULT_POLL_SECONDS, LoginPool, LoginPoolBusyError, logins_root
from .model_server import (
    DEFAULT_ANTHROPIC_CONCURRENCY,
    TELEMETRY_ADAPTER,
    AnthropicRelayCollector,
    AnthropicRelayPlan,
    ModelRelayCollector,
    ModelServerHost,
    claim_gpu_slot,
    claim_relay_slot,
    gpu_slots,
    model_server_spec,
    plan_anthropic_relay,
    plan_model_server,
)
from .provenance import collect as collect_provenance
from .records import SCHEMA_VERSION, KarnIdentity, KarnRunRecord, missing_scores, write_record
from .snapshots import WorkspaceSnapshots, retain_git_history
from .subscription_usage import codex_usage, subscription_usage
from .subscription_usage import provider_for as usage_provider
from .toolchain import prepare_toolchain
from .usage_limit import check_quietly, pool_has_limit, run_readings, run_spend
from .workspace_archive import ArchiveRefused, archive_run


@contextlib.contextmanager
def observation_session(factory, directory: Path, problems: list[str], **options):
    collector = factory(directory, **options)
    collector.__enter__()
    try:
        yield collector
    finally:
        try:
            collector.__exit__(*sys.exc_info())
        except Exception:  # noqa: BLE001 -- observation teardown cannot erase stopped implementation evidence.
            problems.append("collector_teardown_failed")


def measure(collector, exit_kind: str, adapter: str) -> dict:
    """The run's measurements from its collector; a failure to finalize them still yields a
    summary, flagged, so measurement never suppresses grading or the Usage Limit check."""
    try:
        return collector.finalize(exit_kind=exit_kind)
    except Exception:  # noqa: BLE001 -- measurement failure must not suppress grading.
        from .observations import summarize_events

        return summarize_events(
            getattr(collector, "events", []),
            exit_kind=exit_kind,
            collection_reasons=["measurement_finalization_failed"],
            adapter=adapter,
        )


def mark_observation_problems(measurements: dict, problems: list[str]) -> None:
    fields = [
        *measurements.get("agent_turns", {}).values(),
        measurements.get("usage"),
        measurements.get("reported_cost"),
        measurements.get("estimated_cost"),
        measurements.get("run_cost"),
        measurements.get("cost_breakdown"),
    ]
    for field in fields:
        if isinstance(field, dict):
            field["reasons"] = sorted(set(field.get("reasons", [])) | set(problems))
            field["completeness"] = "missing" if field.get("value") is None else "partial"


NATIVE_TELEMETRY = ("auto", "codex", "claude", "none")
# The native home each adapter's journals and telemetry configuration require.
NATIVE_HOMES = {"codex": "CODEX_HOME", "claude": "CLAUDE_CONFIG_DIR"}


def select_native_telemetry(candidate, requested: str) -> dict:
    """Native journals and the OTel relay, chosen by the operator or batch spec.

    The v4 Construct Definition has no telemetry field, so this is bench-side configuration;
    ``auto`` keeps the documented fallback of detecting the adapter's declared native home.
    The adapter selects which native journals are read even when the relay is off.
    """
    if requested not in NATIVE_TELEMETRY:
        raise KarnError("invalid_native_telemetry")
    if model_server_spec(candidate.runtime) is not None:
        # The relay sees every request; there is no native journal to choose (issue #262).
        if requested != "auto":
            raise KarnError("native_telemetry_unavailable_with_model_server")
        return {
            "requested": requested,
            "enabled": True,
            "source": "model_server",
            "adapter": TELEMETRY_ADAPTER,
        }
    environment = candidate.runtime["environment"]
    declared = [name for name, home in NATIVE_HOMES.items() if home in environment]
    if len(declared) > 1:
        raise KarnError("native_telemetry_home_ambiguous")
    if requested in NATIVE_HOMES and requested not in declared:
        raise KarnError("native_telemetry_requires_" + NATIVE_HOMES[requested].lower())
    adapter = requested if requested in NATIVE_HOMES else (declared or ["codex"])[0]
    return {
        "requested": requested,
        "enabled": bool(declared) if requested == "auto" else requested in NATIVE_HOMES,
        "source": "native_home_heuristic" if requested == "auto" else "operator",
        "adapter": adapter,
    }


def telemetry_collector(telemetry: dict):
    """Runs recorded before adapters existed were Codex runs.

    A model-server run's live collector is built from its plan in ``_collect``; recovery
    only needs a passive receiver, and re-summarizes the relay's events by adapter.
    """
    if telemetry.get("adapter", "codex") == "claude":
        from .claude_observations import ClaudeTelemetryCollector

        return ClaudeTelemetryCollector
    from .observations import CodexTelemetryCollector

    return CodexTelemetryCollector


@contextlib.contextmanager
def run_lock(run_dir: Path):
    """Held while a process executes or recovers a run, so recovery never races a live runner."""
    descriptor = os.open(run_dir / ".runner.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise KarnError("run_in_progress") from None
        yield
    finally:
        os.close(descriptor)


def login_profile(state_root: Path, name: str | None) -> LoginProfile | None:
    """The login a run input names: a pool slot ``<plugin-id>/<slot>``, or a legacy construct's."""
    if name is None:
        return None
    plugin, separator, slot = name.partition("/")
    if separator:
        return LoginPool.of(state_root, plugin).slot(slot)
    # A plugin id names a pool, never one login.
    if name in LOGIN_PLUGINS or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", name):
        raise KarnError("invalid_login_profile_name")
    return LoginProfile(logins_root(state_root) / name, name)


def host_model_server() -> ModelServerHost:
    from silverquillm.host_config import HostConfigError, load_host_config

    try:
        config = load_host_config()
    except HostConfigError as error:
        raise KarnError("host_config_invalid") from error
    return ModelServerHost(
        config.models_dir,
        dict(config.llama_cpp),
        dict(config.model_server_environment),
        config.gpu_slots,
        config.anthropic_concurrency or DEFAULT_ANTHROPIC_CONCURRENCY,
    )


def host_max_live_runs() -> int | None:
    """The host configuration's cap on live scheduler runs, read afresh on every call."""
    from silverquillm.host_config import HostConfigError, load_host_config

    try:
        return load_host_config().max_live_runs
    except HostConfigError as error:
        raise KarnError(f"host_config_invalid: {error}") from error


def _login_pool(state_root: Path, candidate) -> LoginPool | None:
    """The pool of the candidate's one login plugin; the host refuses any other plugin set."""
    ids = [artifact.row["id"] for artifact in candidate.plugins]
    if len(ids) != 1 or ids[0] not in LOGIN_PLUGINS:
        return None
    return LoginPool.of(state_root, ids[0])


def collector_address() -> str:
    try:
        address = socket.gethostbyname(socket.gethostname())
        if not ipaddress.ip_address(address).is_loopback:
            return address
    except (OSError, ValueError):
        pass
    result = subprocess.run(
        ["docker", "network", "inspect", "bridge"], capture_output=True, timeout=30, check=False
    )
    try:
        return json.loads(result.stdout)[0]["IPAM"]["Config"][0]["Gateway"]
    except (ValueError, KeyError, IndexError, TypeError):
        raise KarnError("collector_host_required") from None


def attach_to_record(results_repo: Path, record: KarnRunRecord, run_dir: Path) -> dict:
    """Archive the graded workspace and write any rule exclusion beside a just-written record.

    Neither changes the record. What happened is kept in the run artifacts; anything left
    undone is finished later by ``silverquillm results archive`` and ``results check``.
    """
    outcome = {"run_id": record.run_id}
    try:
        outcome["workspace"] = archive_run(results_repo, record, run_dir)
    except ArchiveRefused as error:
        outcome["workspace"] = {"status": "refused", "reason": str(error)}
    except Exception as error:  # noqa: BLE001 -- the record is written; the archive can be retried.
        outcome["workspace"] = {"status": "failed", "reason": type(error).__name__}
    try:
        written = exclude_by_rule(results_repo, record)
        outcome["exclusion"] = written.reason if written else None
    except Exception as error:  # noqa: BLE001 -- `results check` finds a missing rule exclusion.
        outcome["exclusion_error"] = (
            str(error) if isinstance(error, KarnError) else type(error).__name__
        )
    with contextlib.suppress(OSError):
        _write_atomically(
            run_dir / f"results-attachments.{record.run_id}.json",
            canonical(outcome).decode() + "\n",
            prefix=".results-attachments-",
        )
    return outcome


def _scored_not_run(value) -> int:
    """Expected functions that did not run and count as failed tests."""
    return sum(row["reason"] != "grading_support_missing" for row in value.not_run)


def _suite_counts(value) -> tuple[int, int]:
    """A graded suite's passed and total for its score, the same for cards and engine.

    The total is the nodes that ran plus each scored function that did not (SCORING.md).
    A suite graded with node reporting counts its reported nodes, never a collection-error
    row; only a result with no node reporting at all falls back to pytest's summary counts,
    which the evaluator result keeps unchanged either way.
    """
    if value.test_nodes or value.expected_test_functions is not None:
        executed = [
            node
            for node in value.test_nodes
            if "::" in node["test_node"] and "<collection-error>" not in node["test_node"]
        ]
        passed, total = sum(node["outcome"] == "pass" for node in executed), len(executed)
    else:
        passed, total = value.tests_passed, value.tests_total
    return passed, total + _scored_not_run(value)


def _scores(evaluated, benchmark) -> dict:
    result = missing_scores("grading_did_not_execute")
    for name, cards in (
        ("target", evaluated.sos_results),
        ("fdn", evaluated.fdn_results),
    ):
        if name == "target":
            expected = {
                _target_card_id(card_set, number, benchmark.root / "data/tests/audited" / card_set)
                for card_set, number in target_cards(benchmark.target_set, benchmark.cards)
            }
        else:
            directory = benchmark.root / "workspace/cards/fdn"
            expected = (
                {path.name for path in directory.iterdir() if (path / "card_spec.json").is_file()}
                if directory.is_dir()
                else set()
            ) - fdn_target_card_ids(
                benchmark.target_set, benchmark.cards, benchmark.root / "data/tests/audited"
            )

        counts = {key: _suite_counts(value) for key, value in cards.items()}
        observed = {key for key, (_, total) in counts.items() if total > 0}
        total = sum(total for _, total in counts.values())
        passed = sum(passed for passed, _ in counts.values())
        missing = sorted(expected - observed)
        reasons = sorted(
            {
                error
                for value in cards.values()
                for error in value.errors
                if not error.startswith("FAILED ")
            }
        )
        if missing:
            reasons.append("some_cards_have_no_executed_audited_tests")
        result[name] = {
            "evaluated": total > 0,
            "complete": bool(total) and not reasons,
            "pass_rate": passed / total if total else None,
            "tests_passed": passed if total else None,
            "tests_total": total or None,
            "missing_reasons": reasons or ([] if total else ["no_executed_tests"]),
            "coverage": {
                "population_cards": sorted(expected),
                "evaluated_cards": sorted(observed),
                "uncovered_cards": missing,
            },
            "cards": {key: dataclasses.asdict(value) for key, value in cards.items()},
        }
    engine = evaluated.engine_result
    engine_passed, engine_total = _suite_counts(engine)
    result["engine"] = {
        "evaluated": engine_total > 0,
        "complete": engine_total > 0
        and not any(not error.startswith("FAILED ") for error in engine.errors),
        "pass_rate": engine_passed / engine_total if engine_total else None,
        "tests_passed": engine_passed if engine_total else None,
        "tests_total": engine_total or None,
        "missing_reasons": [error for error in engine.errors if not error.startswith("FAILED ")]
        or ([] if engine_total else ["no_executed_engine_tests"]),
        "diagnostics": engine.errors,
        "test_nodes": [dict(node) for node in engine.test_nodes],
        "expected_test_functions": engine.expected_test_functions,
        "not_run": [dict(row) for row in engine.not_run],
        "failure_messages": dict(engine.failure_messages),
    }
    # Fail here, inside the caller's grading guard, rather than when the record is written.
    canonical(result)
    return result


def run_benchmark(
    *,
    build_output: Path,
    construct: str,
    benchmark_id: str,
    bench_root: Path,
    results_dir: Path,
    results_repo: Path,
    state_root: Path,
    budget_seconds: int = DEFAULT_BUDGET_SECONDS,
    run_id: str | None = None,
    snapshot_seconds: float = 60,
    collector_host: str | None = None,
    host: DockerHost | None = None,
    collector_factory=None,
    grader_image: str | None = None,
    grading_timeout: int = DEFAULT_GRADING_TIMEOUT,
    grader: ContainerGrader | None = None,
    evaluator=None,
    native_telemetry: str = "auto",
    login_poll_seconds: float = DEFAULT_POLL_SECONDS,
    login_wait=None,
    login_blocking: bool = True,
    login_slots: tuple[str, ...] | None = None,
    on_launch=None,
    on_login_selected=None,
    on_login_released=None,
    on_gpu_slot_selected=None,
    on_relay_slot_selected=None,
    allow_dirty: bool = False,
    model_server_host: ModelServerHost | None = None,
    review_item: str | None = None,
) -> KarnRunRecord:
    """Refuse what cannot run before any evidence exists, then collect under both locks.

    A run takes any free slot of its login plugin's pool, or of ``login_slots`` when its
    Batch names them, and holds it until its login is harvested; while every usable slot is busy it waits, before creating any run directory.
    ``on_launch`` is called once the run holds its login and is about to create evidence,
    so a caller can count the run as started only from then. Bench code or data with
    uncommitted changes is refused unless ``allow_dirty``; a candidate built from an
    uncommitted recipe runs, and the record keeps its provenance either way.

    A model-server run first claims a free GPU Slot, before the host preflight and the server's
    ``--version`` probe, so a run that cannot be served costs nothing more; it is refused with
    ``model_server_busy`` when none is free, and ``on_gpu_slot_selected`` hears which. The slot
    is released once the run's server is confirmed stopped.

    With ``review_item`` the run is a review of that Review Item: nothing is graded, so it
    needs no grader and none of its Python probes, and its record carries Findings instead of scores.
    """
    check_review_item(benchmark_id, review_item)
    candidate = load_candidate(
        build_output, construct, **({"image_inspector": host.docker.inspect_image} if host else {})
    )
    if review_item is None:
        benchmark = load_benchmark(bench_root, benchmark_id)
    else:
        benchmark = load_review_task(bench_root, results_repo, review_item, candidate.runtime)
    provenance = collect_provenance(candidate.image_labels, bench_root, allow_dirty=allow_dirty)
    pool = _login_pool(state_root, candidate) if candidate.plugins else None
    if review_item is not None:
        grader = evaluator = None
    else:
        grader = grader or select_grader(candidate.image_id, grader_image, timeout=grading_timeout)
        evaluator = evaluator or grader.evaluate_run
    host = host or DockerHost(plugin_cache=Path(state_root).resolve() / "plugins")
    telemetry = select_native_telemetry(candidate, native_telemetry)
    spec = model_server_spec(candidate.runtime)
    server_host = (model_server_host or host_model_server()) if spec is not None else None
    run_id = run_id or uuid.uuid4().hex
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", run_id):
        raise KarnError("invalid_run_id")
    run_dir = Path(results_dir).resolve() / run_id
    with contextlib.ExitStack() as held:
        model_server = None
        if spec is not None and spec.relays_to_anthropic:
            # No server and no GPU Slot (#289): a relay slot, first, as for a GPU Slot, and
            # the key that slot uses (#291).
            relay = claim_relay_slot(state_root, server_host.anthropic_concurrency)
            held.callback(relay.release)
            model_server = plan_anthropic_relay(spec, state_root, relay)
            if on_relay_slot_selected is not None:
                on_relay_slot_selected(relay.slot.index)
        elif spec is not None:
            # First, so a run the scheduler admitted on a stale reading is refused before it
            # pays for the preflight and the version probe.
            claim = claim_gpu_slot(gpu_slots(state_root, server_host.gpu_slots))
            held.callback(claim.release)
            model_server = plan_model_server(spec, server_host, state_root, claim)
            if on_gpu_slot_selected is not None:
                on_gpu_slot_selected(claim.slot.value)
        host.preflight(candidate, budget_seconds)
        toolchain = prepare_toolchain(state_root) if review_item is None else None
        login_hold = held.enter_context(contextlib.ExitStack())
        selected_login = login = None
        try:
            if pool is not None:
                selected_login = pool.acquire(
                    login_hold,
                    settle_artifact=candidate.plugins[0].row["artifact"],
                    poll_seconds=login_poll_seconds,
                    on_wait=login_wait,
                    wait=login_blocking,
                    model=candidate.model,
                    slots=login_slots,
                )
                login = pool.ref(selected_login)
            if on_login_selected is not None:
                on_login_selected(login)
        except LoginPoolBusyError as error:
            error.model = candidate.model
            raise
        if on_launch is not None:
            on_launch()
        run_dir.mkdir(mode=0o700, parents=True, exist_ok=False)
        held.enter_context(run_lock(run_dir))
        return _collect(
            candidate=candidate,
            construct=construct,
            benchmark=benchmark,
            login=login,
            selected_login=selected_login,
            host=host,
            telemetry=telemetry,
            toolchain=toolchain,
            run_id=run_id,
            run_dir=run_dir,
            results_repo=results_repo,
            budget_seconds=budget_seconds,
            snapshot_seconds=snapshot_seconds,
            collector_host=collector_host,
            collector_factory=collector_factory,
            grader=grader,
            evaluator=evaluator,
            login_hold=login_hold,
            on_login_released=on_login_released,
            provenance=provenance,
            baseline_store=BaselineStore(Path(state_root).resolve() / "baseline-grades"),
            model_server=model_server,
            state_root=state_root,
            review_item=review_item,
        )


def _collect(
    *,
    candidate,
    construct,
    benchmark,
    login,
    selected_login,
    host,
    telemetry,
    toolchain,
    run_id,
    run_dir,
    results_repo,
    budget_seconds,
    snapshot_seconds,
    collector_host,
    collector_factory,
    grader,
    evaluator,
    login_hold,
    on_login_released,
    provenance,
    baseline_store,
    model_server=None,
    state_root=None,
    review_item=None,
) -> KarnRunRecord:
    start = datetime.now(UTC).isoformat()
    artifact_dir = run_dir / "candidate"
    artifact_dir.mkdir()
    selected_dir = artifact_dir / "constructs" / construct
    selected_dir.mkdir(parents=True)
    (selected_dir / "definition.json").write_bytes(candidate.canonical_bytes + b"\n")
    for artifact in candidate.plugins:
        destination = artifact_dir / "plugins" / artifact.install_path.parent.name
        shutil.copytree(artifact.install_path.parent, destination)
    identity = KarnIdentity.from_dict({"scheme": candidate.scheme, **candidate.identity()})
    run_input = {
        "run_id": run_id,
        "construct": construct,
        "candidate_identity": identity.to_dict(),
        "benchmark": benchmark.id,
        "benchmark_identity": benchmark.identity,
        "login": login,
        "budget_seconds": budget_seconds,
        "native_telemetry": telemetry,
        **({} if toolchain is None else {"test_toolchain": toolchain.to_dict()}),
        "provenance": provenance,
        "started_at": start,
    }
    if review_item is not None:
        run_input["review_item"] = review_item
    if model_server is not None:
        # Unknown until the collector verifies the file during the run.
        run_input["model_server"] = model_server.to_dict()
        if not isinstance(model_server, AnthropicRelayPlan):
            run_input["model_server"]["model_sha256_verified"] = None
    if grader is not None and grader.candidate_python is not None:
        # Recovery grades on this version; it never runs the candidate image again.
        run_input["candidate_python"] = grader.candidate_python
    _write_atomically(
        run_dir / "run-input.json", canonical(run_input).decode() + "\n", prefix=".run-input-"
    )

    workspace = run_dir / "workspace"
    scores = missing_scores("run_not_started")
    metadata = {
        "run_date": start,
        "benchmark_input": benchmark.identity,
        "candidate_definition": candidate.definition,
        "login_profile": login,
        "native_telemetry": telemetry,
        **({} if toolchain is None else {"test_toolchain": toolchain.to_dict()}),
        "grading_source": None,
        **({} if grader is None else {"grading_isolation": grader.isolation()}),
        "measurements": None,
        "provenance": provenance,
    }
    if model_server is not None:
        metadata["model_server"] = run_input["model_server"]
    observed = HostResult(
        run_id,
        candidate.identity(),
        "sq-run-" + run_id,
        str(workspace),
        str(run_dir),
        budget_seconds,
    )
    observation_problems = []
    provider, usage = usage_provider(login, telemetry.get("adapter")), {}
    stage = "staging"
    try:
        prompt, metadata["benchmark_input"] = (
            stage_benchmark(benchmark, workspace)
            if review_item is None
            else benchmark.stage(workspace)
        )
        run_input["staged_input"] = metadata["benchmark_input"]
        _write_atomically(
            run_dir / "run-input.json", canonical(run_input).decode() + "\n", prefix=".run-input-"
        )
        (run_dir / "prompt.md").write_text(prompt)
        native = telemetry["enabled"]
        if collector_factory is not None:
            factory = collector_factory
        elif model_server is not None:
            relay = (
                AnthropicRelayCollector
                if isinstance(model_server, AnthropicRelayPlan)
                else ModelRelayCollector
            )
            factory = functools.partial(relay, plan=model_server)
        else:
            factory = telemetry_collector(telemetry)
        bind = collector_host or (collector_address() if native else "127.0.0.1")
        with observation_session(
            factory, run_dir, observation_problems, bind_host=bind
        ) as collector:
            if model_server is not None:
                metadata["model_server"] = {**metadata["model_server"], **collector.facts}
                # Before launch, so a recovered record names the server this run verified.
                run_input["model_server"] = metadata["model_server"]
                _write_atomically(
                    run_dir / "run-input.json",
                    canonical(run_input).decode() + "\n",
                    prefix=".run-input-",
                )
            with (
                # A review's Workspace is read-only, so there is nothing to snapshot.
                contextlib.nullcontext()
                if review_item is not None
                else WorkspaceSnapshots(
                    workspace,
                    run_dir,
                    import_probe=grader.engine_health,
                    interval_seconds=snapshot_seconds,
                )
            ) as snapshots:
                stage = "execution"

                def after_stop(result, native_state):
                    # The login harvest after this hook clears the rollouts that hold it; read
                    # first so a failing journal harvest cannot lose it.
                    if provider == "codex" and native_state is not None:
                        usage["codex"] = codex_usage(native_state)
                    if native_state is not None:
                        collector.harvest_native(native_state)
                    elif model_server is None:
                        collector.mark_incomplete("native_state_unavailable")

                arguments = {}
                if model_server is not None:
                    arguments = {
                        "model_endpoint": collector.endpoint,
                        # Every hop waits as long as the recipe allows one request to take.
                        "model_timeout_seconds": model_server.spec.request_timeout,
                    }
                elif native and telemetry.get("adapter") == "claude":
                    arguments = {
                        "runtime_environment": lambda network: collector.otel_environment(
                            network.telemetry_endpoint
                        ),
                        "collector_endpoint": collector.endpoint,
                    }
                elif native:
                    arguments = {
                        "runtime_config": lambda network: collector.config_toml(
                            network.telemetry_endpoint
                        ),
                        "collector_endpoint": collector.endpoint,
                    }
                if review_item is not None:
                    arguments["workspace_read_only"] = True
                try:
                    observed = host.run(
                        candidate,
                        workspace,
                        run_dir / "host",
                        prompt,
                        run_id=run_id,
                        budget_seconds=budget_seconds,
                        login_profile=selected_login,
                        login_lock_held=selected_login is not None,
                        after_stop=after_stop,
                        test_toolchain=toolchain,
                        **arguments,
                    )
                except (Exception, KeyboardInterrupt) as error:  # noqa: BLE001 -- stop before preserving a host failure.
                    observed.status = (
                        "interrupted" if isinstance(error, KeyboardInterrupt) else "host_failed"
                    )
                    observed.failure_stage = "execution"
                    observed.error = (
                        str(error) if isinstance(error, KarnError) else type(error).__name__
                    )
                    host.docker.stop_and_confirm(observed.container_name, run_id)
                    observed.workspace_stopped = True
                    collector.mark_incomplete("host_execution_failed")
                measured = None
                if (
                    selected_login is not None
                    and state_root is not None
                    and pool_has_limit(selected_login.directory)
                ):
                    # The native sessions were harvested before the login was, so the
                    # reconciled spend the record will charge is known now; measured once,
                    # here, for both the check and the record.
                    measured = measure(collector, observed.status, telemetry["adapter"])
                if selected_login is not None and state_root is not None:
                    # Before the release, so the next run to take the profile sees a Cooldown
                    # its spend has tripped.
                    check_quietly(
                        selected_login.directory,
                        login,
                        provider,
                        state_root=state_root,
                        runs_dir=run_dir.parent,
                        results_repo=results_repo,
                        readings=lambda: run_readings(
                            subscription_usage(
                                provider,
                                codex=usage.get("codex"),
                                stdout=run_dir / "host" / "stdout.log",
                            ),
                            datetime.now(UTC),
                        ),
                        spend=None
                        if measured is None
                        else lambda: run_spend(run_id, measured, candidate.model),
                    )
                # The host has harvested the login; grading must not keep it from other runs.
                login_hold.close()
                if selected_login is not None and on_login_released is not None:
                    on_login_released()
            metadata["measurements"] = (
                measured
                if measured is not None
                else measure(collector, observed.status, telemetry["adapter"])
            )
        if observed.workspace_stopped and review_item is not None:
            stage = "harvest"
            metadata["review"] = harvest(
                review_item,
                candidate.runtime,
                run_dir / "host",
                # Without a login there is no secret to quote.
                quotes_secret=observed.quotes_secret if selected_login else lambda data: False,
            )
        elif observed.workspace_stopped:
            stage = "harvest"
            metadata["git_history"] = retain_git_history(workspace, run_dir)
            selection = snapshots.select()
            metadata["grading_source"] = selection
            if selection["selected"]:
                stage = "grading"
                metadata["grading_inputs"] = grading_inputs(benchmark)
                baseline = baseline_reference_grade(
                    benchmark,
                    evaluate=evaluator,
                    score=_scores,
                    grading_inputs_digest=metadata["grading_inputs"]["digest"],
                    grader_image_id=grader.isolation()["grader_image_id"],
                    store=baseline_store,
                )
                evaluated = evaluator(
                    run_dir, benchmark, workspace_source=run_dir / selection["selected"]
                )
                (run_dir / "evaluation.json").write_bytes(
                    canonical(dataclasses.asdict(evaluated)) + b"\n"
                )
                scores = _scores(evaluated, benchmark)
                after_grading = grading_inputs(benchmark)
                changed = after_grading["digest"] != metadata["grading_inputs"]["digest"]
                if changed:
                    metadata["grading_inputs"]["changed_during_grading"] = True
                    metadata["grading_inputs"]["after"] = after_grading
                comparison = baseline_comparison(
                    scores, evaluated, baseline, inputs_changed=changed
                )
                if comparison is not None:
                    metadata["baseline_comparison"] = comparison
            else:
                scores = missing_scores("no_usable_workspace_or_snapshot")
        else:
            scores = missing_scores("workspace_writers_not_confirmed_stopped")
    except KeyboardInterrupt:
        observed.status, observed.failure_stage, observed.error = (
            "interrupted",
            stage,
            "operator_interruption",
        )
        scores = missing_scores("interrupted_before_grading")
    except GraderError as error:
        metadata["grading_failure"] = error.to_dict()
        scores = missing_scores("grading_container_failed:" + error.reason)
    except Exception as error:  # noqa: BLE001 -- failed collection still produces an immutable observation.
        if stage in ("staging", "execution"):
            observed.status, observed.failure_stage = "host_failed", stage
            observed.error = str(error) if isinstance(error, KarnError) else type(error).__name__
        metadata["collection_error"] = {"stage": stage, "reason": type(error).__name__}
        scores = missing_scores("collection_failed:" + stage)
    if observation_problems:
        observed.observation_errors.extend(observation_problems)
        metadata["observation_errors"] = observation_problems
        if metadata["measurements"] is not None:
            mark_observation_problems(metadata["measurements"], observation_problems)
            _write_atomically(
                run_dir / "observations.json",
                canonical(metadata["measurements"]).decode() + "\n",
                prefix=".observations-",
            )
    if review_item is not None:
        scores = missing_scores("review_run")
        settle_outcome(observed, metadata.get("review"))
    metadata["execution"] = observed.to_dict()
    if metadata["measurements"] is None:
        from .observations import summarize_events

        metadata["measurements"] = summarize_events(
            [],
            exit_kind=observed.status,
            collection_reasons=["measurement_collection_unavailable"],
            adapter=telemetry["adapter"],
        )
    metadata["measurements"]["subscription_usage"] = subscription_usage(
        provider, codex=usage.get("codex"), stdout=run_dir / "host" / "stdout.log"
    )
    record = KarnRunRecord(
        {
            "schema_version": SCHEMA_VERSION,
            "run_id": run_id,
            "candidate": identity.to_dict(),
            "candidate_hash": identity.hash,
            "benchmark": benchmark.id,
            "budget_seconds": budget_seconds,
            "run_metadata": metadata,
            "artifact_pointers": [
                {"kind": "run-artifacts", "location": str(run_dir)},
                {"kind": "karn-definition", "location": str(selected_dir / "definition.json")},
            ],
        },
        scores,
    )
    record.validate()
    _write_atomically(
        run_dir / "run-record.json",
        canonical({"manifest": record.manifest, "scores": record.scores}).decode() + "\n",
        prefix=".run-record-",
    )
    write_record(results_repo, record)
    if selected_login is not None and state_root is not None:
        # Again now the record holds the run's reconciled Run Cost, which can count spend the
        # telemetry never saw. The profile is released, but a trip still holds every later run.
        check_quietly(
            selected_login.directory,
            login,
            provider,
            state_root=state_root,
            runs_dir=run_dir.parent,
            results_repo=results_repo,
        )
    attach_to_record(results_repo, record, run_dir)
    return record
