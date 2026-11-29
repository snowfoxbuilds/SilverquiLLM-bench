"""Host configuration: flag, else environment, else ``config.toml`` for every Karn location."""

from __future__ import annotations

import json
import os
from decimal import Decimal
from pathlib import Path

import pytest
from click.testing import CliRunner

from silverquillm import host_config as hc
from silverquillm.cli import main

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def config_file():
    path = Path(os.environ["XDG_CONFIG_HOME"]) / "silverquillm" / "config.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    yield path
    path.unlink(missing_ok=True)


def test_the_file_lives_under_an_absolute_xdg_config_home_else_the_home_config():
    assert hc.config_path({"XDG_CONFIG_HOME": "/xdg"}) == Path("/xdg/silverquillm/config.toml")
    assert hc.config_path({"XDG_CONFIG_HOME": "relative"}) == (
        Path.home() / ".config/silverquillm/config.toml"
    )
    assert hc.config_path({}) == Path.home() / ".config/silverquillm/config.toml"


def test_a_missing_file_gives_the_defaults(tmp_path):
    config = hc.load_host_config(tmp_path / "absent.toml")
    assert not config.loaded
    assert config.locations == {}
    assert config.usage_rates == {"codex": Decimal(5), "claude": Decimal(25)}
    assert config.theme is None


def test_locations_expand_home_and_resolve_relative_to_the_file(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text(
        'results_repo = "~/bench-results"\nbatches_dir = "queue"\nruns_dir = "/abs/runs"\n'
        '[usage_rates]\nclaude = 30\n[monitor]\ntheme = "plain"\n'
    )
    config = hc.load_host_config(path)
    assert config.locations == {
        "results_repo": Path.home() / "bench-results",
        "batches_dir": tmp_path / "queue",
        "runs_dir": Path("/abs/runs"),
    }
    assert config.usage_rates == {"codex": Decimal(5), "claude": Decimal(30)}
    assert config.theme == "plain"


@pytest.mark.parametrize(
    "text, message",
    [
        ('result_repo = "/x"\n', "unknown key(s) result_repo"),
        ("results_repo = 3\n", "results_repo must be a non-empty path string"),
        ('results_repo = " "\n', "results_repo must be a non-empty path string"),
        ("[usage_rates]\ncodex = 0\n", "usage_rates.codex must be positive"),
        ("[usage_rates]\ncodex = true\n", "usage_rates.codex must be a number"),
        ('[usage_rates]\ncodex = "5"\n', "usage_rates.codex must be a number"),
        ("[usage_rates]\ncodex = nan\n", "usage_rates.codex must be positive"),
        ("usage_rates = 5\n", "usage_rates must be a table"),
        ('[monitor]\ncolour = "x"\n', "unknown key(s) monitor.colour"),
        ("[monitor]\ntheme = 1\n", "monitor.theme must be a non-empty string"),
        ("results_repo = \n", "config.toml:"),
        (
            'runs_dir = "~raw-bench-results/runs"\n',
            "config.toml: runs_dir '~raw-bench-results/runs'",
        ),
        (
            '[model_server]\nmodels_dir = "~nobody-here/models"\n',
            "config.toml: model_server.models_dir '~nobody-here/models'",
        ),
        (
            '[model_server.llama_cpp]\nb12182 = "~nobody-here/llama"\n',
            "config.toml: model_server.llama_cpp.b12182",
        ),
        ("max_live_runs = 0\n", "max_live_runs must be a positive integer"),
        ("max_live_runs = true\n", "max_live_runs must be a positive integer"),
        ('max_live_runs = "4"\n', "max_live_runs must be a positive integer"),
        ("max_live_runs = 2.0\n", "max_live_runs must be a positive integer"),
    ],
)
def test_a_malformed_file_is_refused_with_its_path(tmp_path, text, message):
    path = tmp_path / "config.toml"
    path.write_text(text)
    with pytest.raises(hc.HostConfigError, match="config.toml") as error:
        hc.load_host_config(path)
    assert message in str(error.value)


def test_a_flag_beats_the_environment_which_beats_the_file(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('results_repo = "/from/config"\n')
    config = hc.load_host_config(path)
    env = {"SILVERQUILLM_RESULTS_REPO": "/from/env"}

    def resolved(given, environ):
        location = hc.resolve_location("results_repo", given, environ=environ, config=config)
        return location.path, location.source

    assert resolved("/from/flag", env) == (Path("/from/flag"), "flag")
    assert resolved(None, env) == (Path("/from/env"), "env")
    assert resolved(None, {"SILVERQUILLM_RESULTS_REPO": "  "}) == (Path("/from/config"), "config")
    assert resolved(None, {}) == (Path("/from/config"), "config")


def test_unset_locations_are_reported_and_only_the_state_and_bench_roots_have_defaults(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    config = hc.load_host_config(tmp_path / "absent.toml")
    locations = hc.resolve_locations(environ={}, config=config)
    assert {key: location.source for key, location in locations.items()} == {
        "results_repo": "unset",
        "batches_dir": "unset",
        "runs_dir": "unset",
        "state_root": "default",
        "bench_root": "default",
    }
    assert locations["state_root"].path == Path.home() / ".local/state/silverquillm"
    assert locations["bench_root"].path == tmp_path
    with pytest.raises(hc.HostConfigError) as error:
        hc.require(locations["results_repo"], Path("/c/config.toml"))
    assert str(error.value) == (
        "no results repo: pass --results-repo, set SILVERQUILLM_RESULTS_REPO, "
        "or set results_repo in /c/config.toml"
    )
    assert hc.missing_location_message("runs_dir", Path("/c.toml")) == (
        "no run directory: pass --results-dir, or set runs_dir in /c.toml"
    )


def test_commands_take_an_unflagged_location_from_the_file(tmp_path, config_file, monkeypatch):
    (tmp_path / "queue").mkdir()
    config_file.write_text(f'batches_dir = "{tmp_path / "queue"}"\n')
    monkeypatch.chdir(tmp_path.parent)
    result = CliRunner().invoke(main, ["queue", "ls"])
    assert result.exit_code == 0, result.output
    assert result.output.strip() == "no batches"


def test_a_command_refuses_an_unset_location_instead_of_using_the_working_directory(
    tmp_path, config_file, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "batches").mkdir()
    result = CliRunner().invoke(main, ["queue", "ls"])
    assert result.exit_code == 2
    assert f"no batch queue directory: pass --batches-dir, or set batches_dir in {config_file}" in (
        result.output
    )


def test_the_environment_still_sets_the_results_repo(tmp_path, monkeypatch):
    monkeypatch.setenv("SILVERQUILLM_RESULTS_REPO", str(tmp_path / "results"))
    result = CliRunner().invoke(main, ["results", "exclusions"])
    assert "no results repo" not in result.output


def test_a_malformed_file_does_not_block_a_fully_flagged_command(tmp_path, config_file):
    config_file.write_text("not toml [")
    (tmp_path / "queue").mkdir()
    result = CliRunner().invoke(main, ["queue", "ls", "--batches-dir", str(tmp_path / "queue")])
    assert result.exit_code == 0, result.output
    config_file.write_text("not toml [")
    result = CliRunner().invoke(main, ["queue", "ls"])
    assert result.exit_code == 2
    assert str(config_file) in result.output


def test_the_file_carries_the_bench_root_and_this_hosts_label(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('bench_root = "bench"\nhost_label = "lab-1"\n')
    config = hc.load_host_config(path)
    assert config.locations["bench_root"] == tmp_path / "bench"
    assert config.host_label == "lab-1"
    assert hc.resolve_location("bench_root", environ={}, config=config).source == "config"
    assert hc.resolve_location("bench_root", tmp_path, environ={}, config=config).path == tmp_path


@pytest.mark.parametrize("value", ['host_label = ""', "host_label = 3"])
def test_a_malformed_host_label_is_refused(tmp_path, value):
    path = tmp_path / "config.toml"
    path.write_text(value + "\n")
    with pytest.raises(hc.HostConfigError, match="host_label must be a non-empty string"):
        hc.load_host_config(path)


def test_the_bench_root_has_no_environment_variable(tmp_path, monkeypatch):
    # SILVERQUILLM_BENCH_ROOT names the benchmark data root inside grading; it never moves
    # the host's bench root.
    monkeypatch.chdir(tmp_path)
    resolved = hc.resolve_location(
        "bench_root",
        environ={"SILVERQUILLM_BENCH_ROOT": "/elsewhere"},
        config=hc.load_host_config(tmp_path / "absent.toml"),
    )
    assert (resolved.path, resolved.source) == (tmp_path, "default")


def test_grading_inputs_finds_the_bench_root_in_the_file(tmp_path, config_file, monkeypatch):
    config_file.write_text(f'bench_root = "{REPO_ROOT}"\n')
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(main, ["grading-inputs", "smoke"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["benchmark"] == "smoke"
    assert payload["digest"].startswith("sha256:") and len(payload["digest"]) == 71
    assert payload["problems"] == []
    elsewhere = CliRunner().invoke(main, ["grading-inputs", "smoke", "--bench-root", str(tmp_path)])
    assert elsewhere.exit_code != 0


def test_a_config_that_is_not_utf8_is_refused_with_its_path(tmp_path):
    path = tmp_path / "config.toml"
    path.write_bytes(b'results_repo = "\xff"\n')
    with pytest.raises(hc.HostConfigError, match=str(path)):
        hc.load_host_config(path)


def test_a_minimal_config_round_trips_any_path(tmp_path):
    repo = tmp_path / 'r "quoted" \\ x😀y'
    path = tmp_path / "config.toml"
    assert hc.write_minimal_config(path, repo, tmp_path)
    assert hc.load_host_config(path).locations["results_repo"] == repo.resolve()


def test_max_live_runs_is_read_and_absent_means_no_cap(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text("max_live_runs = 3\n")
    assert hc.load_host_config(path).max_live_runs == 3
    assert hc.load_host_config(tmp_path / "absent.toml").max_live_runs is None


@pytest.mark.parametrize(
    "text",
    [
        "max_live_runs = " + "[" * 3000 + "]" * 3000 + "\n",
        "x = " + "{a=" * 3000 + "1" + "}" * 3000 + "\n",
        '[model_server]\ngpu_slots = ["' + "1" * 5000 + '"]\n',
    ],
    ids=["deep_array", "deep_inline_table", "huge_gpu_index"],
)
def test_any_failure_reading_the_config_is_a_host_config_error_naming_the_file(tmp_path, text):
    # Callers catch only HostConfigError (via KarnError); anything else escaping a scheduler
    # pass would interrupt every live run.
    path = tmp_path / "config.toml"
    path.write_text(text)
    with pytest.raises(hc.HostConfigError, match=str(path)):
        hc.load_host_config(path)


def test_a_huge_gpu_slots_entry_names_its_key_and_a_keyless_failure_keeps_the_error_type(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('[model_server]\ngpu_slots = ["' + "1" * 5000 + '"]\n')
    with pytest.raises(hc.HostConfigError, match=r"model_server\.gpu_slots") as named:
        hc.load_host_config(path)
    assert str(path) in str(named.value) and "limit" in str(named.value)
    path.write_text("max_live_runs = " + "[" * 3000 + "]" * 3000 + "\n")
    with pytest.raises(hc.HostConfigError, match="RecursionError") as keyless:
        hc.load_host_config(path)
    assert str(path) in str(keyless.value) and "model_server" not in str(keyless.value)
