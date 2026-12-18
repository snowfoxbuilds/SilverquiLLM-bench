"""Host-local configuration: where this host keeps its Karn locations, plus monitor settings.

Every Karn command resolves each location as its flag, else its environment variable,
else the configuration file (KARN-BENCHMARK-CONTRACT.md, Operator entrypoints); only the
state root and the bench root have built-in defaults. The file also carries this host's
label for run provenance and the monitor's settings (RUN-MONITORING.md, Locations and
host configuration).
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import tempfile
import tomllib
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path

import click


class HostConfigError(ValueError):
    """The configuration file is unreadable or malformed, or a required location is unset."""


@dataclass(frozen=True)
class LocationSpec:
    key: str
    label: str
    flag: str
    env: str | None = None
    default: Callable[[], Path] | None = None


LOCATIONS: dict[str, LocationSpec] = {
    spec.key: spec
    for spec in (
        LocationSpec("results_repo", "results repo", "--results-repo", "SILVERQUILLM_RESULTS_REPO"),
        LocationSpec("batches_dir", "batch queue directory", "--batches-dir"),
        LocationSpec("runs_dir", "run directory", "--results-dir"),
        LocationSpec(
            "state_root",
            "state root",
            "--state-root",
            default=lambda: Path.home() / ".local/state/silverquillm",
        ),
        # No environment variable: SILVERQUILLM_BENCH_ROOT already names the benchmark data
        # root inside grading, and a stale host value must not redirect it.
        LocationSpec("bench_root", "bench repo checkout", "--bench-root", default=Path.cwd),
    )
}

# A GPU index as CUDA_VISIBLE_DEVICES takes it: ASCII digits, no leading zero.
GPU_INDEX = re.compile(r"0|[1-9][0-9]*")
DEFAULT_USAGE_RATES: dict[str, Decimal] = {"codex": Decimal(5), "claude": Decimal(25)}


# Anthropic-engine runs live at once, at most (#291), and as many OpenAI-engine runs (#322).
MAX_ANTHROPIC_CONCURRENCY = 64
MAX_RELAY_CONCURRENCY = MAX_ANTHROPIC_CONCURRENCY
RELAY_CONCURRENCY_KEYS = ("anthropic_concurrency", "openai_concurrency")


@dataclass(frozen=True)
class HostConfig:
    path: Path
    loaded: bool
    locations: Mapping[str, Path] = field(default_factory=dict)
    usage_rates: Mapping[str, Decimal] = field(default_factory=lambda: dict(DEFAULT_USAGE_RATES))
    """Estimated Cost in USD that counts as 1% of a provider's weekly allowance."""
    theme: str | None = None
    host_label: str | None = None
    """Validated where run provenance reads it (``karn.provenance.host_label``)."""
    models_dir: Path | None = None
    """``[model_server] models_dir``: where model files a recipe names are found."""
    llama_cpp: Mapping[str, Path] = field(default_factory=dict)
    """``[model_server.llama_cpp]``: each llama.cpp build (``b12182``) to its llama-server."""
    model_server_environment: Mapping[str, str] = field(default_factory=dict)
    """``[model_server] environment``: variables only this host's llama.cpp builds need."""
    gpu_slots: tuple[str, ...] | None = None
    """``[model_server] gpu_slots``: each GPU Slot's ``CUDA_VISIBLE_DEVICES``; None for the
    host's one unpinned GPU Slot."""
    anthropic_concurrency: int | None = None
    """``[model_server] anthropic_concurrency``: how many Anthropic-engine runs may be live at
    once; None for the bench's default (#291)."""
    openai_concurrency: int | None = None
    """``[model_server] openai_concurrency``: how many OpenAI-engine runs may be live at once;
    None for the bench's default (#322)."""
    monitor_snapshot: Path | None = None
    """Where an open dashboard keeps its Monitor Snapshot; None writes none
    (RUN-MONITORING.md, Command and scope)."""
    max_live_runs: int | None = None
    """How many runs the scheduler may have live at once across every pool; None for no cap
    beyond the pools' own."""


@dataclass(frozen=True)
class ResolvedLocation:
    key: str
    path: Path | None
    source: str
    """``flag``, ``env``, ``config``, ``default``, or ``unset`` (``path`` is None)."""


def config_path(environ: Mapping[str, str] | None = None) -> Path:
    environ = os.environ if environ is None else environ
    xdg = environ.get("XDG_CONFIG_HOME", "")
    base = Path(xdg) if xdg and Path(xdg).is_absolute() else Path.home() / ".config"
    return base / "silverquillm" / "config.toml"


def load_host_config(
    path: Path | None = None, environ: Mapping[str, str] | None = None
) -> HostConfig:
    """Read the configuration file; a missing file yields the defaults.

    Whatever else reading or parsing the file raises (``RecursionError`` from deep nesting, a
    ``ValueError`` from an absurd number) is a ``HostConfigError`` naming the file: callers
    catch only that, and one escaping a scheduler pass would interrupt every live run.
    """
    if path is None:
        try:
            path = config_path(environ)
        except RuntimeError as error:
            raise HostConfigError(f"host configuration path: {error}") from None
    try:
        with path.open("rb") as handle:
            document = tomllib.load(handle)
    except FileNotFoundError:
        return HostConfig(path=path, loaded=False)
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise HostConfigError(f"{path}: {error}") from None
    except Exception as error:  # noqa: BLE001 - see the docstring
        raise HostConfigError(f"{path}: {type(error).__name__}: {error}") from None
    try:
        return _host_config(path, document)
    except HostConfigError:
        raise
    except Exception as error:  # noqa: BLE001 - see the docstring
        raise HostConfigError(f"{path}: {type(error).__name__}: {error}") from None


def _host_config(path: Path, document: dict) -> HostConfig:
    unknown = sorted(
        set(document)
        - set(LOCATIONS)
        - {
            "usage_rates",
            "monitor",
            "host_label",
            "model_server",
            "monitor_snapshot",
            "max_live_runs",
        }
    )
    if unknown:
        raise HostConfigError(f"{path}: unknown key(s) {', '.join(unknown)}")
    locations = {key: _file_path(path, key, document[key]) for key in LOCATIONS if key in document}
    monitor_snapshot = (
        _file_path(path, "monitor_snapshot", document["monitor_snapshot"])
        if "monitor_snapshot" in document
        else None
    )
    host_label = document.get("host_label")
    if host_label is not None and (not isinstance(host_label, str) or not host_label.strip()):
        raise HostConfigError(f"{path}: host_label must be a non-empty string")
    max_live_runs = document.get("max_live_runs")
    if max_live_runs is not None and (type(max_live_runs) is not int or max_live_runs < 1):
        raise HostConfigError(f"{path}: max_live_runs must be a positive integer")
    return HostConfig(
        path=path,
        loaded=True,
        locations=locations,
        usage_rates=_usage_rates(path, document.get("usage_rates", {})),
        theme=_theme(path, document.get("monitor", {})),
        host_label=host_label,
        monitor_snapshot=monitor_snapshot,
        max_live_runs=max_live_runs,
        **_model_server(path, document.get("model_server", {})),
    )


def _file_path(path: Path, key: str, value) -> Path:
    if not isinstance(value, str) or not value.strip():
        raise HostConfigError(f"{path}: {key} must be a non-empty path string")
    location = _expanded(path, key, value)
    # A relative path is relative to the file, never to whichever directory a command runs in.
    return location if location.is_absolute() else path.parent / location


def _expanded(path: Path, key: str, value: str) -> Path:
    """``value`` with a leading ``~`` expanded; ``~name`` with no such home is a config error."""
    try:
        return Path(value).expanduser()
    except RuntimeError as error:
        raise HostConfigError(f"{path}: {key} {value!r}: {error}") from None


def _model_server(path: Path, table) -> dict:
    """The local model server's builds and model directory; paths resolve like locations."""
    if not isinstance(table, dict) or set(table) - {
        "models_dir",
        "llama_cpp",
        "environment",
        "gpu_slots",
        *RELAY_CONCURRENCY_KEYS,
    }:
        raise HostConfigError(
            f"{path}: [model_server] takes only models_dir, llama_cpp, environment, gpu_slots,"
            " anthropic_concurrency and openai_concurrency"
        )
    for key in RELAY_CONCURRENCY_KEYS:
        concurrency = table.get(key)
        if concurrency is not None and (
            type(concurrency) is not int or not 1 <= concurrency <= MAX_RELAY_CONCURRENCY
        ):
            raise HostConfigError(
                f"{path}: [model_server] {key} must be an integer from 1 to {MAX_RELAY_CONCURRENCY}"
            )

    def location(value, key):
        if not isinstance(value, str) or not value.strip():
            raise HostConfigError(f"{path}: {key} must be a non-empty path string")
        resolved = _expanded(path, key, value)
        return resolved if resolved.is_absolute() else path.parent / resolved

    builds = table.get("llama_cpp", {})
    if not isinstance(builds, dict) or not all(
        isinstance(build, str) and build.startswith("b") and build[1:].isdigit() for build in builds
    ):
        raise HostConfigError(f"{path}: [model_server.llama_cpp] maps builds like b12182 to paths")
    from silverquillm.karn.model_server import environment_refusal

    environment = table.get("environment", {})
    refusal = environment_refusal(environment, host=True)
    if refusal is not None:
        raise HostConfigError(
            f"{path}: [model_server.environment] maps variable names to strings and may not set "
            f"a variable llama.cpp reads as an option, location or library path, or one the "
            f"bench sets ({refusal})"
        )
    return {
        "models_dir": (
            location(table["models_dir"], "model_server.models_dir")
            if "models_dir" in table
            else None
        ),
        "llama_cpp": {
            build: location(binary, "model_server.llama_cpp." + build)
            for build, binary in builds.items()
        },
        "model_server_environment": dict(environment),
        "gpu_slots": _gpu_slots(path, table["gpu_slots"]) if "gpu_slots" in table else None,
        **{key: table.get(key) for key in RELAY_CONCURRENCY_KEYS},
    }


def _gpu_slots(path: Path, slots) -> tuple[str, ...]:
    """GPU Slots as ``CUDA_VISIBLE_DEVICES`` values of GPU indices, no GPU in two slots."""
    if not isinstance(slots, list) or not slots:
        raise HostConfigError(f"{path}: [model_server] gpu_slots must be a non-empty list")
    seen: set[int] = set()
    for slot in slots:
        indices = slot.split(",") if isinstance(slot, str) else [None]
        if not all(isinstance(index, str) and GPU_INDEX.fullmatch(index) for index in indices):
            raise HostConfigError(
                f'{path}: [model_server] gpu_slots entries are GPU indices like "0" or "0,1"'
            )
        try:
            numbers = {int(index) for index in indices}
        except ValueError as error:
            # An index of thousands of digits passes the pattern but not Python's int limit.
            raise HostConfigError(f"{path}: model_server.gpu_slots: {error}") from None
        if len(numbers) != len(indices) or numbers & seen:
            raise HostConfigError(
                f"{path}: [model_server] gpu_slots may not name a GPU twice ({slot})"
            )
        seen |= numbers
    return tuple(slots)


RAW_ROOT = "~/raw-bench-results"


def _toml_string(path: Path) -> str:
    # JSON's escapes are TOML's, but its ASCII-only surrogate pairs are not valid TOML.
    return json.dumps(str(path), ensure_ascii=False)


def write_minimal_config(path: Path, results_repo: Path, bench_root: Path) -> bool:
    """Write a minimal configuration file at *path* unless one exists; True if written.

    Raw run data and the batch queue default to the host's ``~/raw-bench-results``.
    """
    lines = [
        "# Written by `silverquillm results-init`. See the Results Repo's AGENTS.md.",
        f"results_repo = {_toml_string(Path(results_repo).expanduser().resolve())}",
        f"bench_root = {_toml_string(Path(bench_root).expanduser().resolve())}",
        f'batches_dir = "{RAW_ROOT}/batches"',
        f'runs_dir = "{RAW_ROOT}/runs"',
        '# host_label = "<label>"  # defaults to the hostname\'s first label',
        "",
    ]
    path.parent.mkdir(parents=True, exist_ok=True)
    # Publish a complete file or none: a failed write never leaves a partial
    # configuration that later calls would keep as "existing".
    descriptor, temporary = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write("\n".join(lines))
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(temporary, path)
        except FileExistsError:
            return False
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temporary)
    return True


def _usage_rates(path: Path, table: object) -> dict[str, Decimal]:
    if not isinstance(table, dict):
        raise HostConfigError(f"{path}: usage_rates must be a table")
    rates = dict(DEFAULT_USAGE_RATES)
    for provider, value in table.items():
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise HostConfigError(f"{path}: usage_rates.{provider} must be a number")
        try:
            rate = Decimal(str(value))
        except InvalidOperation:
            raise HostConfigError(f"{path}: usage_rates.{provider} must be a number") from None
        if not rate.is_finite() or rate <= 0:
            raise HostConfigError(f"{path}: usage_rates.{provider} must be positive")
        rates[provider] = rate
    return rates


def _theme(path: Path, table: object) -> str | None:
    if not isinstance(table, dict):
        raise HostConfigError(f"{path}: monitor must be a table")
    unknown = sorted(set(table) - {"theme"})
    if unknown:
        raise HostConfigError(f"{path}: unknown key(s) monitor.{', monitor.'.join(unknown)}")
    theme = table.get("theme")
    if theme is not None and (not isinstance(theme, str) or not theme.strip()):
        raise HostConfigError(f"{path}: monitor.theme must be a non-empty string")
    return theme


def resolve_location(
    key: str,
    given: Path | str | None = None,
    given_source: str = "flag",
    *,
    environ: Mapping[str, str] | None = None,
    config: HostConfig | None = None,
) -> ResolvedLocation:
    """Resolve one location; ``given`` is a value the caller already holds from a flag or env."""
    spec = LOCATIONS[key]
    if given is not None and str(given).strip():
        return ResolvedLocation(key, Path(given).expanduser(), given_source)
    environ = os.environ if environ is None else environ
    if spec.env and environ.get(spec.env, "").strip():
        return ResolvedLocation(key, Path(environ[spec.env].strip()).expanduser(), "env")
    config = load_host_config(environ=environ) if config is None else config
    if key in config.locations:
        return ResolvedLocation(key, config.locations[key], "config")
    if spec.default is not None:
        return ResolvedLocation(key, spec.default(), "default")
    return ResolvedLocation(key, None, "unset")


def resolve_locations(
    given: Mapping[str, Path | str | None] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    config: HostConfig | None = None,
) -> dict[str, ResolvedLocation]:
    """Every location with its source; an unset one is reported, not raised."""
    config = load_host_config(environ=environ) if config is None else config
    given = given or {}
    return {
        key: resolve_location(key, given.get(key), environ=environ, config=config)
        for key in LOCATIONS
    }


def missing_location_message(key: str, config_file: Path | None = None) -> str:
    spec = LOCATIONS[key]
    config_file = config_path() if config_file is None else config_file
    sources = [f"pass {spec.flag}"]
    if spec.env:
        sources.append(f"set {spec.env}")
    sources.append(f"set {key} in {config_file}")
    return f"no {spec.label}: " + ", ".join(sources[:-1]) + ", or " + sources[-1]


def require(location: ResolvedLocation, config_file: Path | None = None) -> Path:
    if location.path is None:
        raise HostConfigError(missing_location_message(location.key, config_file))
    return location.path


def location_option(key: str, **attrs) -> Callable:
    """A click option for one location that falls back to the configuration file."""
    spec = LOCATIONS[key]

    def callback(ctx: click.Context, param: click.Parameter, value: Path | None) -> Path:
        source = ctx.get_parameter_source(param.name)
        given_source = "env" if source is click.core.ParameterSource.ENVIRONMENT else "flag"
        try:
            return require(resolve_location(key, value, given_source))
        except HostConfigError as error:
            raise click.UsageError(str(error), ctx) from None

    return click.option(
        spec.flag,
        type=click.Path(file_okay=False, path_type=Path),
        default=None,
        envvar=spec.env,
        callback=callback,
        **attrs,
    )
