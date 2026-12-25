"""Operator commands for Karn candidates and local data collection.

``COMMANDS`` lists every command ``silverquillm.cli`` registers at top level.
"""

from __future__ import annotations

import contextlib
import getpass
import json
from pathlib import Path

import click

from silverquillm.host_config import LOCATIONS, location_option

from .definition import KarnError, load_candidate
from .exclusions import REASONS as REASON_CODES
from .grader import DEFAULT_GRADING_TIMEOUT, GRADER_BASES
from .host import DockerHost
from .interruption import terminate_as_interrupt
from .login import LoginInUseError
from .login_admin import AGENTS

BATCHES_DIR_OPTION = location_option("batches_dir", help="The batch queue directory.")


BENCH_ROOT_OPTION = location_option(
    "bench_root",
    help="The SilverquiLLM-bench checkout; else bench_root in the host config, else the current directory.",
)
RESULTS_DIR_OPTION = location_option("runs_dir", help="The run directory.")
RESULTS_REPO_OPTION = location_option("results_repo", help="The results repo clone.")
STATE_ROOT_OPTION = location_option("state_root")
GRADING_TIMEOUT_OPTION = click.option(
    "--grading-timeout",
    type=click.IntRange(min=1),
    default=DEFAULT_GRADING_TIMEOUT,
    show_default=True,
    help="Seconds before the grading container is killed.",
)


ALLOW_DIRTY_OPTION = click.option(
    "--allow-dirty",
    is_flag=True,
    help=(
        "Run even though the bench checkout or the benchmark data has uncommitted "
        "changes; the record keeps what was overridden. A candidate built from an "
        "uncommitted recipe runs without it."
    ),
)


def common_options(function):
    for option in reversed(
        [
            BENCH_ROOT_OPTION,
            RESULTS_DIR_OPTION,
            RESULTS_REPO_OPTION,
            STATE_ROOT_OPTION,
            click.option(
                "--collector-host",
                default=None,
                help="Host address reachable by Docker's telemetry relay; normally detected.",
            ),
            click.option(
                "--grader-image",
                default=None,
                envvar="SILVERQUILLM_GRADER_IMAGE",
                help=(
                    "Local grader image to use instead of the one built for the candidate's "
                    "Python; it must still be built for that version. Never pulled or built "
                    "by a run."
                ),
            ),
            GRADING_TIMEOUT_OPTION,
        ]
    ):
        function = option(function)
    return function


@click.command()
@click.option(
    "--build-output", required=True, type=click.Path(exists=True, file_okay=False, path_type=Path)
)
@click.option("--construct", required=True)
@click.option("--benchmark", "benchmark_id", required=True)
@click.option(
    "--review-item",
    metavar="ITEM",
    help="The Review Item to review; required on fra-review, refused on any other benchmark.",
)
@click.option("--budget-seconds", type=click.IntRange(min=1), default=86400, show_default=True)
@click.option("--snapshot-seconds", type=click.FloatRange(min=0.1), default=60, show_default=True)
@click.option(
    "--native-telemetry",
    type=click.Choice(["auto", "codex", "claude", "none"]),
    default="auto",
    show_default=True,
    help="Collect native journals and OTel; auto detects CODEX_HOME or CLAUDE_CONFIG_DIR.",
)
@ALLOW_DIRTY_OPTION
@common_options
def run(**options):
    """Execute a fixed definition and image, grade available work, and retain a record.

    On fra-review the candidate reviews one Review Item: nothing is graded, and the record
    keeps its Findings.
    """
    from .execution import run_benchmark
    from .model_server import ModelServerBusyError
    from .records import RecordWritePendingError

    try:
        with terminate_as_interrupt():
            record = run_benchmark(**options)
    except RecordWritePendingError as error:
        raise click.ClickException(
            f"{error}: retry with `silverquillm recover {error.record.run_id}`"
        ) from None
    except ModelServerBusyError as error:
        raise click.ClickException(error.explained()) from None
    except (KarnError, OSError, ValueError) as error:
        raise click.ClickException(str(error)) from None
    _report(record)


def _report(record, *, exit_on_status=True):
    execution = record.run_metadata["execution"]
    click.echo(
        json.dumps(
            {
                "run_id": record.run_id,
                "benchmark": record.benchmark,
                "execution": execution["status"],
                "scores": record.scores,
                "measurements": record.run_metadata["measurements"],
            },
            sort_keys=True,
        )
    )
    if exit_on_status and execution["status"] != "completed":
        raise click.exceptions.Exit(130 if execution["status"] == "interrupted" else 1)


# A `--state-root` given to `login` itself carries down to its subcommands.
_LOGIN_STATE_ROOT = "silverquillm.login.state_root"


class _LoginGroup(click.Group):
    def resolve_command(self, ctx, args):
        if args and args[0] not in self.commands and not args[0].startswith("-"):
            raise click.UsageError(
                f"unexpected extra argument ({args[0]}): name a slot through a subcommand "
                "(subcommands: " + ", ".join(sorted(self.commands)) + ")",
                ctx,
            )
        return super().resolve_command(ctx, args)


@click.group("login", cls=_LoginGroup, invoke_without_command=True)
@click.option(
    "--build-output",
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    help="A build output; needed only before any run has installed the login plugin.",
)
@click.option("--construct", help="Any construct using the login plugin.")
@click.option("--slot", help="Re-enroll this slot of the pool; omitted, enroll a new slot.")
@click.option(
    "--adopt",
    metavar="LEGACY",
    help="Move the per-construct login LEGACY, enrolled before pools, into the pool as a slot.",
)
@STATE_ROOT_OPTION
@click.pass_context
def enroll(ctx, build_output, construct, slot, adopt, state_root):
    """Manage the Login Pools' slots: one subscription login each, serving one run at a time.

    Day to day, use the subcommands: `login ls`, `login add claude`, `login refresh codex 3`,
    `login remove codex 3`, `login unblock claude 2`, `login cooldown`, `login limit`. They
    find the login plugin among those runs installed on this host. Without a subcommand,
    `--build-output` and `--construct` enroll from a construct's own plugin, as on a host that
    has never run one, and `--adopt` moves a login from before pools.
    """
    if ctx.invoked_subcommand is not None:
        if ctx.get_parameter_source("state_root") is click.core.ParameterSource.COMMANDLINE:
            ctx.meta[_LOGIN_STATE_ROOT] = state_root
        return
    missing = [
        flag
        for flag, value in (("--build-output", build_output), ("--construct", construct))
        if value is None
    ]
    if missing:
        raise click.UsageError(
            f"Missing option {' and '.join(missing)}, or use a subcommand"
            " (`login add claude`, `login refresh codex 3`; see `login --help`).",
            ctx,
        )
    from .login import LOGIN_PLUGINS
    from .login_pool import LoginPool, adopt_legacy_login

    try:
        if slot and adopt:
            raise KarnError("login_slot_and_adopt_are_exclusive")
        candidate = load_candidate(build_output, construct)
        artifacts = [
            artifact for artifact in candidate.plugins if artifact.row["id"] in LOGIN_PLUGINS
        ]
        if len(artifacts) != 1:
            raise KarnError("candidate_requires_login_plugin")
        plugin_id = artifacts[0].row["id"]
        if adopt:
            click.echo("Adopted login slot " + adopt_legacy_login(state_root, adopt, plugin_id))
            return
        pool = LoginPool.of(state_root, plugin_id)
        profile = pool.named_slot(slot) if slot else pool.new_slot()
        click.echo(f"Enrolling login slot {pool.ref(profile)}", err=True)
        try:
            status = DockerHost(plugin_cache=state_root.resolve() / "plugins").enroll_login(
                profile, artifacts[0]
            )
        finally:
            if not slot:
                # The enrollment's own error, if any, is the one to report.
                with contextlib.suppress(OSError):
                    pool.discard_unenrolled(profile)
    except (KarnError, OSError, ValueError) as error:
        raise click.ClickException(str(error)) from None
    raise click.exceptions.Exit(status)


def _login_state_root(ctx, state_root):
    if ctx.get_parameter_source("state_root") is not click.core.ParameterSource.COMMANDLINE:
        return ctx.meta.get(_LOGIN_STATE_ROOT, state_root)
    return state_root


AGENT_ARGUMENT = click.argument("agent", type=click.Choice(sorted(AGENTS)))
SLOT_ARGUMENT = click.argument("slot", metavar="SLOT")


def _enrolled(state_root, agent, text) -> str:
    """The enrolled slot ``text`` names (``3`` or ``slot-3``), or a usage error listing them."""
    from .login_admin import slot_name
    from .login_pool import enrolled_slots, logins_root

    plugin_id = AGENTS[agent]
    enrolled = enrolled_slots(logins_root(state_root) / plugin_id, plugin_id)
    try:
        name = slot_name(text)
    except KarnError:
        name = None
    if name not in enrolled:
        listed = ", ".join(enrolled) or "none"
        raise click.UsageError(f"Not enrolled in the {agent} pool: {text} (enrolled: {listed}).")
    return name


def _sign_in(state_root, agent, slot):
    from .login_admin import enroll_slot

    try:
        ref, status = enroll_slot(state_root, agent, slot)
    except (KarnError, OSError, ValueError) as error:
        message = str(error)
        if message.startswith("login_plugin_not_cached:"):
            message += (
                ": no run on this host has installed it yet; enroll once with"
                " `silverquillm login --build-output <build> --construct <construct>`"
            )
        raise click.ClickException(message) from None
    click.echo(f"{ref}: " + ("enrolled" if status == 0 else f"sign-in failed (exit {status})"))
    raise click.exceptions.Exit(status)


def _local_stamp(moment) -> str:
    from datetime import UTC

    try:
        local = moment.astimezone()
    except (OverflowError, ValueError):
        # Local time cannot hold the calendar's very ends; UTC still can.
        local = moment.astimezone(UTC)
    return local.strftime("%a %Y-%m-%d %H:%M %Z")


def _limit_text(limit) -> str:
    ceilings = []
    if limit.weekly_percent is not None:
        ceilings.append(f"weekly {limit.weekly_percent:g}%")
    if limit.fable_percent is not None:
        ceilings.append(f"Fable {limit.fable_percent:g}%")
    return "limit " + ", ".join(ceilings)


@enroll.command("ls")
@click.argument("agent", required=False, type=click.Choice(sorted(AGENTS)))
@STATE_ROOT_OPTION
@click.pass_context
def list_slots(ctx, agent, state_root):
    """List every enrolled slot with its state: free, busy, cooldown, blocked or pending."""
    from silverquillm.monitor.headless import login_state
    from silverquillm.monitor.locks import held_locks
    from silverquillm.monitor.pools import account_slots, login_profiles

    state_root = _login_state_root(ctx, state_root)
    enrolled = login_profiles(state_root, held_locks())
    profiles = [s for s in enrolled if agent is None or s.plugin_id == AGENTS[agent]]
    if not profiles:
        click.echo("no login slots enrolled")
        return
    for status in profiles:
        detail = ""
        if status.pending:
            detail = f"run {status.pending_run} must be recovered" if status.pending_run else ""
        elif status.blocked is not None:
            detail = status.blocked + (
                f" after run {status.blocked_run}" if status.blocked_run else ""
            )
            detail += "; `login refresh` re-enrolls"
        elif status.cooldown_until is not None:
            detail = "until " + _local_stamp(status.cooldown_until)
        elif status.fable_cooldown_until is not None:
            detail = "Fable runs held until " + _local_stamp(status.fable_cooldown_until)
        elif status.next_cooldown is not None:
            detail = "cooldown from " + _local_stamp(status.next_cooldown)
        if status.usage_limit is not None:
            detail = "; ".join(filter(None, (detail, _limit_text(status.usage_limit))))
        if shared := [other.slot for other in account_slots(status, enrolled)]:
            detail = "; ".join(filter(None, (detail, "same account as " + ", ".join(shared))))
        line = f"{status.provider:<7} {status.slot:<12} {login_state(status):<9} {detail}"
        click.echo(line.rstrip())


@enroll.command("add")
@AGENT_ARGUMENT
@STATE_ROOT_OPTION
@click.pass_context
def add_slot(ctx, agent, state_root):
    """Sign a new slot in to the AGENT pool (claude or codex)."""
    _sign_in(_login_state_root(ctx, state_root), agent, None)


@enroll.command("refresh")
@AGENT_ARGUMENT
@SLOT_ARGUMENT
@STATE_ROOT_OPTION
@click.pass_context
def refresh_slot(ctx, agent, slot, state_root):
    """Sign SLOT (3 or slot-3) in again, as after its login expired; lifts its Login Block."""
    state_root = _login_state_root(ctx, state_root)
    _sign_in(state_root, agent, _enrolled(state_root, agent, slot))


@enroll.command("remove")
@AGENT_ARGUMENT
@SLOT_ARGUMENT
@click.option("--yes", is_flag=True, help="Do not ask for confirmation.")
@STATE_ROOT_OPTION
@click.pass_context
def remove_slot_command(ctx, agent, slot, yes, state_root):
    """Delete SLOT and its stored login. A slot in use or with a pending login is refused."""
    from .login_admin import remove_slot, slot_identity

    state_root = _login_state_root(ctx, state_root)
    name = _enrolled(state_root, agent, slot)
    try:
        identity = slot_identity(state_root, agent, name)
        if not yes:
            click.confirm(f"Remove {AGENTS[agent]}/{name} and its stored login?", abort=True)
        ref = remove_slot(state_root, agent, name, identity=identity)
    except LoginInUseError:
        raise click.ClickException("login_in_use: a run or enrollment holds the slot") from None
    except (KarnError, OSError) as error:
        raise click.ClickException(str(error)) from None
    click.echo(f"{ref}: removed")


@enroll.command("unblock")
@AGENT_ARGUMENT
@click.argument("slots", nargs=-1, required=True, metavar="SLOT...")
@STATE_ROOT_OPTION
@click.pass_context
def unblock_slots(ctx, agent, slots, state_root):
    """Lift the Login Block on SLOTs without signing in again, as after a false alarm."""
    from .login_block import unblock
    from .login_pool import logins_root

    state_root = _login_state_root(ctx, state_root)
    names = list(dict.fromkeys(_enrolled(state_root, agent, slot) for slot in slots))
    pool_root = logins_root(state_root) / AGENTS[agent]
    for name in names:
        try:
            lifted = unblock(pool_root / name)
        except OSError as error:
            raise click.ClickException(str(error)) from None
        click.echo(f"{AGENTS[agent]}/{name}: " + ("block lifted" if lifted else "not blocked"))


@enroll.command("cooldown")
@click.option(
    "--agent",
    required=True,
    type=click.Choice(sorted(AGENTS)),
    help="The provider whose Login Pool holds the slots.",
)
@click.option("--slots", multiple=True, metavar="SLOT", help="A slot to hold; repeat or list.")
@click.option("--all", "every", is_flag=True, help="Every enrolled slot of the pool.")
@click.option(
    "--from",
    "starts",
    metavar="WHEN",
    help="When it starts (default now): 14:00, Fri 09:00, 2026-11-20 09:00, or +3h.",
)
@click.option("--until", "ends", metavar="WHEN", help="When it ends; an offset counts from --from.")
@click.option("--duration", metavar="SPAN", help="How long from --from, such as 30m, 5h or 2d.")
@click.option("--fable-only", is_flag=True, help="Hold back only Fable runs (claude-fable-*).")
@click.option("--note", metavar="TEXT", help="Why, shown beside the Cooldown.")
@click.option("--clear", is_flag=True, help="Remove every Cooldown of the slots instead.")
@click.argument("more_slots", nargs=-1, metavar="[SLOT]...")
@STATE_ROOT_OPTION
@click.pass_context
def cooldown(
    ctx,
    agent,
    slots,
    every,
    starts,
    ends,
    duration,
    fable_only,
    note,
    clear,
    more_slots,
    state_root,
):
    """Add a Cooldown to Login Profiles: a window in which they take no new run.

    Times are the host's local time. A run already holding a slot keeps it; runs and batch
    entries wait for a free one.
    """
    from datetime import UTC, datetime

    from .cooldowns import add_cooldown, clear_schedule, parse_duration, parse_time
    from .cooldowns import cooldown as new_cooldown
    from .login_pool import enrolled_slots, logins_root

    state_root = _login_state_root(ctx, state_root)
    names = [*slots, *more_slots]
    if every and names:
        raise click.UsageError("Pass --slots or --all, not both.")
    if not every and not names:
        raise click.UsageError("Name the slots with --slots, or pass --all.")
    if clear and (starts or ends or duration or fable_only or note):
        raise click.UsageError(
            "--clear takes no --from, --until, --duration, --fable-only or --note."
        )
    if not clear and (ends is None) == (duration is None):
        raise click.UsageError("Pass exactly one of --until or --duration, or --clear.")
    plugin_id = AGENTS[agent]
    pool_root = logins_root(state_root) / plugin_id
    enrolled = enrolled_slots(pool_root, plugin_id)
    unknown = [name for name in names if name not in enrolled]
    if unknown:
        listed = ", ".join(enrolled) or "none"
        raise click.UsageError(
            f"Not enrolled in the {agent} pool: {', '.join(unknown)} (enrolled: {listed})."
        )
    chosen = enrolled if every else list(dict.fromkeys(names))
    now = datetime.now(UTC)
    try:
        if clear:
            for name in chosen:
                removed = clear_schedule(pool_root / name, now=now)
                click.echo(
                    f"{plugin_id}/{name}: "
                    + (f"{removed} cooldown(s) removed" if removed else "no cooldown")
                )
            return
        start = parse_time(starts, now=now) if starts else now
        end = (
            parse_time(ends, now=now, base=start)
            if ends is not None
            else start + parse_duration(duration)
        )
        window = new_cooldown(
            start, end, now=now, scope="fable" if fable_only else "all", note=note
        )
        for name in chosen:
            add_cooldown(pool_root / name, window, now=now)
            scope = "Fable runs held" if fable_only else "cooling down"
            begins = "" if window.start <= now else f" from {_local_stamp(window.start)}"
            click.echo(f"{plugin_id}/{name}: {scope}{begins} until {_local_stamp(window.end)}")
    except (KarnError, OSError) as error:
        raise click.ClickException(str(error)) from None


@enroll.command("limit")
@click.option(
    "--agent",
    required=True,
    type=click.Choice(sorted(AGENTS)),
    help="The provider whose Login Pool holds the slots.",
)
@click.option("--slots", multiple=True, metavar="SLOT", help="A slot to limit; repeat or list.")
@click.option("--all", "every", is_flag=True, help="Every enrolled slot of the pool.")
@click.option(
    "--weekly", type=float, metavar="PERCENT", help="The ceiling on the Estimated Weekly Usage."
)
@click.option(
    "--fable",
    type=float,
    metavar="PERCENT",
    help="The ceiling on the Fable limit (claude only); it holds back only Fable runs.",
)
@click.option("--clear", is_flag=True, help="Remove the slots' Usage Limits instead.")
@click.argument("more_slots", nargs=-1, metavar="[SLOT]...")
@STATE_ROOT_OPTION
@click.pass_context
def limit(ctx, agent, slots, every, weekly, fable, clear, more_slots, state_root):
    """Set a Usage Limit on Login Profiles, reserving the rest of the subscription.

    When a run's release of a slot finds its estimate at or above a ceiling, the slot cools
    down until that window's next reset. Setting a limit checks it at once. Runs in flight
    are never stopped, so usage may pass a ceiling by what they spend.
    """
    from datetime import UTC, datetime

    from .login_pool import enrolled_slots, logins_root
    from .usage_limit import check_account, clear_limit, host_locations, set_limit, usage_limit

    state_root = _login_state_root(ctx, state_root)
    names = [*slots, *more_slots]
    if every and names:
        raise click.UsageError("Pass --slots or --all, not both.")
    if not every and not names:
        raise click.UsageError("Name the slots with --slots, or pass --all.")
    if clear and (weekly is not None or fable is not None):
        raise click.UsageError("--clear takes no --weekly or --fable.")
    if not clear and weekly is None and fable is None:
        raise click.UsageError("Pass --weekly, --fable or both, or --clear.")
    if fable is not None and agent != "claude":
        raise click.UsageError("Only the claude pool has a Fable limit.")
    plugin_id = AGENTS[agent]
    pool_root = logins_root(state_root) / plugin_id
    if every:
        chosen = enrolled_slots(pool_root, plugin_id)
    else:
        chosen = list(dict.fromkeys(_enrolled(state_root, agent, name) for name in names))
    now = datetime.now(UTC)
    try:
        if clear:
            for name in chosen:
                removed = clear_limit(pool_root / name)
                click.echo(f"{plugin_id}/{name}: " + ("limit removed" if removed else "no limit"))
            return
        ceilings = usage_limit(weekly, fable)
        for name in chosen:
            set_limit(pool_root / name, ceilings, now=now)
            click.echo(f"{plugin_id}/{name}: {_limit_text(ceilings)}")
    except (KarnError, OSError) as error:
        raise click.ClickException(str(error)) from None
    locations = host_locations(state_root)
    for name in chosen:
        ref = f"{plugin_id}/{name}"
        try:
            written = check_account(pool_root / name, ref, agent, now=now, **locations)
        except Exception as error:  # noqa: BLE001 -- the limit is set; the next release checks it.
            reason = str(error) if isinstance(error, KarnError) else type(error).__name__
            click.echo(f"{ref}: usage_limit_check_failed: {reason}", err=True)
            continue
        for limited, cooldowns in written.items():
            for cooldown in cooldowns:
                held = "Fable runs held" if cooldown.scope == "fable" else "cooling down"
                click.echo(f"{limited}: limit reached; {held} until {_local_stamp(cooldown.end)}")


@enroll.command("usage-reset")
@AGENT_ARGUMENT
@click.argument("slots", nargs=-1, required=True, metavar="SLOT...")
@STATE_ROOT_OPTION
@click.pass_context
def usage_reset(ctx, agent, slots, state_root):
    """Say that the provider reset the weekly usage of SLOTS early.

    Every reading and all spend up to now stops counting toward the weekly usage and the Fable
    limit of the slots and of every other slot on the same subscription account, and the
    Cooldowns their Usage Limits wrote are removed, even one lengthened since; other Cooldowns
    stay. The next run's reading sets the new window.
    """
    from datetime import UTC, datetime

    from .login_pool import logins_root
    from .usage_limit import note_reset, slots_of_account

    state_root = _login_state_root(ctx, state_root)
    plugin_id = AGENTS[agent]
    pool_root = logins_root(state_root) / plugin_id
    names = list(dict.fromkeys(_enrolled(state_root, agent, slot) for slot in slots))
    now = datetime.now(UTC)
    found = {}
    for name in names:
        found.update(slots_of_account(pool_root / name, f"{plugin_id}/{name}", now=now))
    try:
        for ref, slot in found.items():
            click.echo(f"{ref}: usage counts from now")
            for hold in note_reset(slot.directory, now=now):
                scope = "Fable runs" if hold.scope == "fable" else "every run"
                click.echo(
                    f"{ref}: removed the usage-limit cooldown on {scope}"
                    f" until {_local_stamp(hold.end)}"
                )
    except (KarnError, OSError) as error:
        raise click.ClickException(str(error)) from None


@click.command()
@BATCHES_DIR_OPTION
@click.option("--once", is_flag=True)
@click.option("--poll-seconds", type=click.FloatRange(min=0.1), default=30)
@click.option("--replay-without-state", multiple=True, metavar="BATCH_ID")
@ALLOW_DIRTY_OPTION
@common_options
def scheduler(batches_dir, once, poll_seconds, replay_without_state, allow_dirty, **options):
    """Execute due batches across every available login slot."""
    from silverquillm.queue_state import SchedulerLockedError

    from .batching import KarnScheduler
    from .grader import ContainerGrader

    runner = KarnScheduler(
        batches_dir,
        replay_without_state=replay_without_state,
        allow_dirty=allow_dirty,
        **options,
    )
    try:
        # Without an override the grader depends on each entry's candidate, checked per run.
        if options["grader_image"] is not None:
            ContainerGrader.from_image(options["grader_image"])
        if once:
            with terminate_as_interrupt():
                executed = runner.run_until_idle()
            click.echo(f"scheduler idle: {executed} run(s) executed")
        else:
            with terminate_as_interrupt():
                runner.serve(poll_seconds)
    except (KarnError, OSError, SchedulerLockedError) as error:
        raise click.ClickException(str(error)) from None
    except KeyboardInterrupt:
        click.echo("scheduler stopped; interrupted run evidence retained", err=True)
        raise click.exceptions.Exit(130) from None


@click.command()
@click.argument("run_id")
@click.option("--stop", is_flag=True, help="Stop the run's container if it is still running.")
@common_options
def recover(run_id, stop, **options):
    """Settle an interrupted run: stop its workload, harvest, grade, and write its record."""
    from .recovery import LoginSettlementPendingError, RunNeverLaunchedError, recover_run

    try:
        with terminate_as_interrupt():
            record = recover_run(run_id=run_id, stop=stop, **options)
    except LoginSettlementPendingError as error:
        _report(error.record, exit_on_status=False)
        raise click.ClickException(
            f"{error}: the record is final; run `silverquillm recover {run_id}` again to settle"
        ) from None
    except RunNeverLaunchedError as error:
        click.echo(json.dumps({"run_id": run_id, "execution": str(error)}, sort_keys=True))
        raise click.exceptions.Exit(1) from None
    except (KarnError, OSError, ValueError) as error:
        message = str(error)
        if message == "run_container_still_running":
            message += "; pass --stop to stop it and recover"
        raise click.ClickException(message) from None
    except KeyboardInterrupt:
        click.echo("recovery interrupted; run it again to finish", err=True)
        raise click.exceptions.Exit(130) from None
    _report(record, exit_on_status=False)


@click.command()
@click.option("--benchmark", "benchmark_id", required=True)
@click.option(
    "--out",
    required=True,
    type=click.Path(file_okay=False, path_type=Path),
    help=(
        "Directory for one JSON file per run plus summary.json; inside the results repo only "
        "regrades/<grading-inputs digest hex>/, for publishing."
    ),
)
@click.option(
    "--run", "runs", multiple=True, metavar="RUN_ID", help="Run id or prefix; repeatable."
)
@click.option(
    "--candidate",
    "candidates",
    multiple=True,
    metavar="HASH",
    help="Candidate hash or prefix; repeatable.",
)
@click.option("--workers", type=click.IntRange(min=1), default=2, show_default=True)
@click.option(
    "--force", is_flag=True, help="Re-grade runs already graded in --out on these inputs."
)
@click.option(
    "--substitute-grader",
    is_flag=True,
    help=(
        "Grade a run whose recorded grader image is absent here, e.g. one from another "
        "host, on this host's grader for the same Python; the output names both images."
    ),
)
@location_option("state_root", help="Where baseline reference grades are kept, as for run.")
@BENCH_ROOT_OPTION
@RESULTS_DIR_OPTION
@RESULTS_REPO_OPTION
@GRADING_TIMEOUT_OPTION
def regrade(**options):
    """Re-grade retained runs on the current grading inputs, e.g. after Audited Tests change.

    Each run is graded again from the workspace it was graded from, on its recorded grader
    image. The workspace comes from the local run artifacts, else from the results repo's
    workspace archive. Records stay untouched; the new scores are written under --out, which
    may be the results repo's regrades/<digest hex>/ for the inputs being graded on.
    """
    from .regrade import regrade as run_regrade

    try:
        with terminate_as_interrupt():
            summary = run_regrade(**options)
    except (KarnError, OSError) as error:
        raise click.ClickException(str(error)) from None
    except KeyboardInterrupt:
        click.echo("regrade interrupted; finished runs are kept in --out", err=True)
        raise click.exceptions.Exit(130) from None
    for line in _regrade_table(summary):
        click.echo(line)
    if summary["excluded"]:
        click.echo("excluded from the comparison:")
    for row in summary["excluded"]:
        click.echo(f"  {row['run_id'][:8]}  {row['reason']:20} {row['note']}")
    for row in summary["skipped"]:
        click.echo(f"skipped {row['run_id']}: {row['reason']}", err=True)
    for row in summary["errors"]:
        click.echo(f"error {row['run_id']}: {row['reason']}", err=True)
    if summary.get("grading_inputs_changed_during_regrade"):
        click.echo("grading inputs changed during the regrade; run it again", err=True)
    if summary["errors"] or summary.get("grading_inputs_changed_during_regrade"):
        raise click.exceptions.Exit(1)


def _regrade_table(summary):
    def percent(value):
        return "   -  " if value is None else f"{value * 100:5.1f}%"

    def graded_on(row):
        digest = row["source_grading_inputs_digest"]
        if digest is None:
            return "unknown " + row["run_id"][:8]
        return digest.removeprefix("sha256:")[:12]

    def net_card(row):
        value = row.get("net_card_score")
        if value is None or value["mean_score"] is None:
            return f"{'-':>11}"
        return f"{value['mean_score']:+6.2f} ({value['scored_runs']:>2})"

    yield f"grading inputs {summary['grading_inputs_digest']}"
    if "scoring_data_digest" in summary:
        yield f"scoring data {summary['scoring_data_digest']}"
    yield (
        f"{'candidate':12} {'name':28} {'graded on':16} {'runs':>4}  {'net card':>11}  "
        f"{'target before':>13} {'after':>6} {'pairs':>5}  {'fdn':>6}  {'engine':>6}"
    )
    for row in summary["cohorts"]:
        target, fdn, engine = (row[name] for name in ("target", "fdn", "engine"))
        yield (
            f"{row['candidate_hash'][:12]:12} {str(row['name'])[:28]:28} {graded_on(row):16} "
            f"{row['runs']:>4}  {net_card(row)}  {percent(target['before_mean_pass_rate']):>13} "
            f"{percent(target['after_mean_pass_rate'])} {target['paired_runs']:>5}  "
            f"{percent(fdn['after_mean_pass_rate'])}  {percent(engine['after_mean_pass_rate'])}"
        )


@click.command("grading-inputs")
@click.argument("benchmark_id", metavar="BENCHMARK")
@BENCH_ROOT_OPTION
def grading_inputs_command(benchmark_id, bench_root):
    """Print BENCHMARK's current grading-inputs digest as JSON.

    The digest a run graded now, or a regrade, would record; Results Repo scripts compare it
    with a cohort's to tell whether the cohort needs re-scoring.
    """
    from .benchmark import load_benchmark
    from .grading_inputs import grading_inputs

    try:
        inputs = grading_inputs(load_benchmark(bench_root, benchmark_id))
    except (KarnError, OSError) as error:
        raise click.ClickException(str(error)) from None
    click.echo(
        json.dumps(
            {"benchmark": benchmark_id, "digest": inputs["digest"], "problems": inputs["problems"]},
            sort_keys=True,
        )
    )


@click.command("net-card-score")
@click.argument(
    "paths",
    nargs=-1,
    required=True,
    type=click.Path(exists=True, path_type=Path),
    metavar="PATH...",
)
@BENCH_ROOT_OPTION
def net_card_score_command(paths, bench_root):
    """Print the Net Card Score of Run Records and regrade outputs, one JSON line each.

    A PATH is a record directory (manifest.json and scores.json), a regrade output
    (<candidate hash>/<run id>.json), or a directory holding either, such as the results
    repo's results/ or a regrades/<hex>/. The score is derived from the bench checkout's
    scoring data, never stored; each line names its scoring_data_digest, or says why the
    score is unavailable (SCORING.md, Deriving the score).
    """
    from silverquillm.net_card_score import score_paths

    for row in score_paths(paths, bench_root):
        click.echo(json.dumps(row, sort_keys=True))


@click.group()
def queue():
    """Inspect the batch queue, and pause, drain or resume its dispatch."""


@queue.command("ls")
@BATCHES_DIR_OPTION
@click.option("--json", "as_json", is_flag=True, help="Print the raw queue rows as JSON.")
def queue_ls(batches_dir, as_json):
    """Show every batch, including interrupted, partially observed and unsupported ones."""
    from .batching import queue_rows, read_control
    from .queue_view import render_rows

    rows = queue_rows(batches_dir)
    if as_json:
        click.echo(json.dumps(rows, sort_keys=True))
        return
    control = read_control(batches_dir)
    if control["mode"] != "running":
        click.echo(_dispatch_line(control))
    for line in render_rows(rows):
        click.echo(line)


def _dispatch_line(control: dict) -> str:
    line = "dispatch: " + control["mode"]
    if control.get("since"):
        line += f" since {control['since']}"
    if control.get("error"):
        line += f" ({control['error']}; `queue pause`, `queue drain` or `queue resume` replaces it)"
    return line


def _set_dispatch(batches_dir, mode: str) -> None:
    from .batching import write_control

    try:
        control = write_control(batches_dir, mode)
    except (KarnError, OSError) as error:
        raise click.ClickException(str(error)) from None
    click.echo(_dispatch_line(control))


@queue.command("pause")
@BATCHES_DIR_OPTION
def queue_pause(batches_dir):
    """Stop launching new runs; runs in flight continue, and the scheduler keeps serving.

    The pause persists across scheduler restarts until `queue resume`.
    """
    _set_dispatch(batches_dir, "paused")


@queue.command("drain")
@BATCHES_DIR_OPTION
def queue_drain(batches_dir):
    """Pause, then stop the scheduler once every run in flight is graded and recorded.

    The scheduler exits 0 when the drain finishes and leaves dispatch paused.
    """
    _set_dispatch(batches_dir, "draining")


@queue.command("resume")
@BATCHES_DIR_OPTION
def queue_resume(batches_dir):
    """Let a paused scheduler launch new runs again; a drained one must be started again."""
    _set_dispatch(batches_dir, "running")


def _monitor_location(key: str, help: str):
    """A location flag that, unlike the run commands', may stay unset: the monitor shows it."""
    return click.option(
        LOCATIONS[key].flag,
        key,
        type=click.Path(file_okay=False, path_type=Path),
        default=None,
        help=help + " Defaults to the environment, then the host configuration file.",
    )


@click.command()
@click.option(
    "--interval", type=float, default=2.0, show_default=True, help="Refresh interval in seconds."
)
@click.option("--no-flair", is_flag=True, help="Monochrome theme with plain glyphs.")
@click.option(
    "--no-mouse", is_flag=True, help="Leave the mouse to the terminal; every action has a key."
)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    help="Print one snapshot of what the monitor shows as JSON and exit; needs no terminal.",
)
@click.option(
    "--rebuild-cache",
    is_flag=True,
    help="With --json, rebuild the Monitor Cache from nothing instead of reusing it.",
)
@_monitor_location("results_repo", "The results repo clone.")
@_monitor_location("batches_dir", "The batch queue directory.")
@_monitor_location("runs_dir", "The run directory.")
@_monitor_location("state_root", "The state root holding the Login Pools.")
def top(interval, no_flair, no_mouse, as_json, rebuild_cache, **locations):
    """Read-only monitor: live runs, queue, Login Profiles, history and run details.

    Every action has a key; press ? in the monitor for the list. q quits. With --json, one
    snapshot of the same facts is printed for scripts and agents without a terminal.
    """
    from silverquillm.top import launch, print_snapshot

    if as_json:
        raise SystemExit(print_snapshot(locations, rebuild_cache=rebuild_cache))
    if rebuild_cache:
        raise click.UsageError("--rebuild-cache needs --json; opening the monitor rebuilds anyway")

    raise SystemExit(launch(locations, interval=interval, no_flair=no_flair, mouse=not no_mouse))


@click.group()
def gpu():
    """The host's GPU Slots and their Cooldown Schedules."""


def _gpu_slot_values() -> tuple[str, ...] | None:
    from silverquillm.host_config import HostConfigError, load_host_config

    try:
        return load_host_config().gpu_slots
    except HostConfigError as error:
        raise click.ClickException(str(error)) from None


def _cooldown_line(window) -> str:
    line = f"  {_local_stamp(window.start)} – {_local_stamp(window.end)}  {window.source}"
    if window.extensions:
        line += f" (busy +{window.extensions})"
    if not window.extend:
        line += "  no-extend"
    return line + (f"  {window.note}" if window.note else "")


@gpu.command("ls")
@STATE_ROOT_OPTION
def gpu_ls(state_root):
    """List every GPU Slot with its state and Cooldowns, then any orphaned schedules."""
    from silverquillm.monitor.gpus import gpu_slot_statuses, orphaned_gpu_schedules
    from silverquillm.monitor.locks import held_locks

    from .model_server import read_gpus

    configured = _gpu_slot_values()
    statuses = []
    if configured is not None:
        reading = read_gpus(state_root=Path(state_root), record=False)
        statuses = gpu_slot_statuses(Path(state_root), configured, held_locks(), reading, [])
    else:
        click.echo("no GPU Slots: this host's config lists no [model_server] gpu_slots")
    for status in statuses:
        if status.state == "cooldown":
            detail = "until " + _local_stamp(status.cooldown_until)
            if status.cooldown_extensions:
                detail += f" (busy +{status.cooldown_extensions})"
        elif status.state == "unusable":
            detail = status.unusable
        elif status.state == "busy":
            detail = status.busy
        else:
            detail = ""
        if status.next_cooldown is not None and status.state != "cooldown":
            upcoming = "cooldown from " + _local_stamp(status.next_cooldown)
            detail = f"{detail}; {upcoming}" if detail else upcoming
        click.echo(f"gpu {status.value:<8} {status.state:<9} {detail}".rstrip())
        for window in status.cooldowns:
            click.echo(_cooldown_line(window))
    for orphan in orphaned_gpu_schedules(Path(state_root), configured):
        click.echo(f"gpu {orphan.value:<8} orphaned  not in gpu_slots; holds back nothing")
        for window in orphan.cooldowns:
            click.echo(_cooldown_line(window))


@gpu.command("cooldown")
@click.option("--all", "every", is_flag=True, help="Every GPU Slot the host config lists.")
@click.option(
    "--from",
    "starts",
    metavar="WHEN",
    help="When it starts (default now): 14:00, Fri 09:00, 2026-11-20 09:00, or +3h.",
)
@click.option("--until", "ends", metavar="WHEN", help="When it ends; an offset counts from --from.")
@click.option("--duration", metavar="SPAN", help="How long from --from, such as 30m, 5h or 2d.")
@click.option("--note", metavar="TEXT", help="Why, shown beside the Cooldown.")
@click.option(
    "--no-extend",
    is_flag=True,
    help="End exactly on time, even while the GPU is used outside the bench.",
)
@click.option("--clear", is_flag=True, help="Remove every Cooldown of the GPU Slots instead.")
@click.argument("values", nargs=-1, metavar="[VALUE]...")
@STATE_ROOT_OPTION
def gpu_cooldown(every, starts, ends, duration, note, no_extend, clear, values, state_root):
    """Add a Cooldown to GPU Slots, named by their gpu_slots value (0, or 0,1).

    No new model-server run claims a GPU Slot while one is in force; a run already holding it
    keeps it. While the slot's GPUs are used outside the bench as it ends, the Cooldown is
    extended 30 minutes at a time, unless --no-extend. Times are the host's local time.
    --clear also removes the schedule of a value gpu_slots no longer lists.
    """
    from datetime import UTC, datetime

    from .cooldowns import add_cooldown, clear_schedule, parse_duration, parse_time
    from .cooldowns import cooldown as new_cooldown
    from .model_server import (
        GPU_SLOT_VALUE,
        gpu_schedule_dir,
        scheduled_gpu_slot_values,
        writable_gpu_schedule_dir,
    )

    if every and values:
        raise click.UsageError("Name GPU Slots or pass --all, not both.")
    if not every and not values:
        raise click.UsageError("Name the GPU Slots by value, or pass --all.")
    if clear and (starts or ends or duration or note or no_extend):
        raise click.UsageError(
            "--clear takes no --from, --until, --duration, --note or --no-extend."
        )
    if not clear and (ends is None) == (duration is None):
        raise click.UsageError("Pass exactly one of --until or --duration, or --clear.")
    invalid = [value for value in values if not GPU_SLOT_VALUE.fullmatch(value)]
    if invalid:
        raise click.UsageError(f"Not a GPU Slot value: {', '.join(invalid)} (like 0 or 0,1).")
    configured = _gpu_slot_values() or ()
    if not configured and not clear:
        raise click.UsageError(
            "This host's config lists no [model_server] gpu_slots, so it has no GPU Slot "
            "to hold; list them to keep GPUs free at set times."
        )
    if not configured and every:
        raise click.UsageError(
            "This host's config lists no [model_server] gpu_slots, so --all names no GPU "
            "Slot; clear an orphaned schedule with gpu cooldown <value> --clear."
        )
    root = Path(state_root)
    known = set(configured) | (set(scheduled_gpu_slot_values(root)) if clear else set())
    unknown = [value for value in values if value not in known]
    if unknown:
        listed = ", ".join(configured) or "none"
        raise click.UsageError(f"Not a GPU Slot: {', '.join(unknown)} (gpu_slots: {listed}).")
    chosen = list(configured) if every else list(dict.fromkeys(values))
    now = datetime.now(UTC)
    try:
        if clear:
            for value in chosen:
                removed = (
                    clear_schedule(writable_gpu_schedule_dir(root, value), now=now)
                    if gpu_schedule_dir(root, value).is_dir()
                    else 0
                )
                click.echo(
                    f"gpu {value}: "
                    + (f"{removed} cooldown(s) removed" if removed else "no cooldown")
                )
            return
        start = parse_time(starts, now=now) if starts else now
        end = (
            parse_time(ends, now=now, base=start)
            if ends is not None
            else start + parse_duration(duration)
        )
        window = new_cooldown(start, end, now=now, note=note, extend=not no_extend)
        for value in chosen:
            add_cooldown(writable_gpu_schedule_dir(root, value), window, now=now)
            begins = "" if window.start <= now else f" from {_local_stamp(window.start)}"
            click.echo(f"gpu {value}: cooling down{begins} until {_local_stamp(window.end)}")
    except (KarnError, OSError) as error:
        raise click.ClickException(str(error)) from None


@click.group()
def grader():
    """Build the network-less image that grades candidate work."""


@grader.command("build")
@click.option(
    "--python",
    "versions",
    multiple=True,
    type=click.Choice(sorted(GRADER_BASES)),
    help="Python minor version to build a grader for; repeatable. Default: every version.",
)
@click.option(
    "--tag", default=None, help="Tag other than silverquillm-grader:pyX.Y; one --python only."
)
def grader_build(versions, tag):
    """Build pinned grader images and print each one's tag and image ID."""
    from .grader import build_grader_image, grader_tag

    versions = versions or tuple(sorted(GRADER_BASES))
    if tag is not None and len(versions) != 1:
        raise click.UsageError("--tag needs exactly one --python")
    try:
        for version in versions:
            image_id = build_grader_image(version, tag)
            click.echo(f"{tag or grader_tag(version)} {image_id}")
    except KarnError as error:
        raise click.ClickException(str(error)) from None


@click.group()
def results():
    """Workspace archives and exclusions kept beside the records in the results repo."""


@results.command("archive")
@click.option(
    "--run", "runs", multiple=True, metavar="RUN_ID", help="Record id or prefix; repeatable."
)
@click.option("--dry-run", is_flag=True, help="Verify each archive without writing it.")
@RESULTS_DIR_OPTION
@RESULTS_REPO_OPTION
def results_archive(runs, dry_run, results_dir, results_repo):
    """Archive the graded workspace of every record whose run artifacts this host holds.

    Runs write their own archive; this backfills records from before archives existed
    and retries any that failed. Each archive is rebuilt and verified before it is written.
    """
    from .workspace_archive import backfill

    rows = backfill(results_repo, results_dir, runs=runs, dry_run=dry_run)
    counts: dict[str, int] = {}
    size = 0
    for row in rows:
        counts[row["status"]] = counts.get(row["status"], 0) + 1
        size += row.get("bytes", 0) if row["status"] in ("archived", "would_archive") else 0
        if row["status"] in ("skipped", "refused"):
            click.echo(f"{row['status']} {row['run_id']}: {row['reason']}", err=True)
    click.echo(
        json.dumps({"counts": counts, "patch_bytes": size, "dry_run": dry_run}, sort_keys=True)
    )
    if counts.get("refused"):
        raise click.exceptions.Exit(1)


@results.command("exclude")
@click.argument("run_id")
@click.option("--reason", required=True, type=click.Choice(sorted(REASON_CODES)))
@click.option("--note", required=True, help="Why, in a sentence a later reader can check.")
@click.option("--superseded-by", metavar="RUN_ID", help="The record replacing it (superseded).")
@click.option("--by", "excluded_by", default=getpass.getuser, show_default="current user")
@RESULTS_REPO_OPTION
def results_exclude(run_id, reason, note, superseded_by, excluded_by, results_repo):
    """Exclude a recorded run from analyses, with the reason and a note.

    Writes exclusions/<candidate-hash>/<run-id>.json once; delete the file to include the
    run again.
    """
    from .exclusions import exclude

    try:
        exclusion = exclude(
            results_repo,
            run_id,
            reason=reason,
            note=note,
            excluded_by=excluded_by,
            superseded_by=superseded_by,
        )
    except KarnError as error:
        raise click.ClickException(str(error)) from None
    click.echo(json.dumps(exclusion.to_dict(), sort_keys=True))


@results.command("check")
@click.option(
    "--write-rules", is_flag=True, help="Write the missing rule exclusions instead of listing them."
)
@RESULTS_REPO_OPTION
def results_check(write_rules, results_repo):
    """List records a rule excludes that have no exclusion, and exclusions without records."""
    from .exclusions import check

    try:
        report = check(results_repo, write_rules=write_rules)
    except KarnError as error:
        raise click.ClickException(str(error)) from None
    for row in report["written"]:
        click.echo(f"excluded {row['run_id']}: {row['reason']} ({row['note']})")
    for row in report["unexcluded_rule_matches"]:
        click.echo(f"unexcluded {row['run_id']}: rule {row['rule']}", err=True)
    for row in report["orphaned_exclusions"]:
        click.echo(f"orphaned exclusion {row['run_id']}: no such record", err=True)
    for row in report["missing_superseding_runs"]:
        click.echo(
            f"superseding run {row['superseded_by']} of {row['run_id']} not recorded", err=True
        )
    if any(report[key] for key in report if key != "written"):
        raise click.exceptions.Exit(1)


@results.command("exclusions")
@click.option("--json", "as_json", is_flag=True, help="Print the exclusion files as JSON lines.")
@RESULTS_REPO_OPTION
def results_exclusions(as_json, results_repo):
    """Every excluded run with its reason and note, for the short list under a table."""
    from .exclusions import load_exclusions

    try:
        exclusions = load_exclusions(results_repo)
    except KarnError as error:
        raise click.ClickException(str(error)) from None
    for exclusion in sorted(exclusions.values(), key=lambda e: (e.reason, e.run_id)):
        if as_json:
            click.echo(json.dumps(exclusion.to_dict(), sort_keys=True))
        else:
            click.echo(f"{exclusion.run_id[:8]}  {exclusion.reason:20} {exclusion.note}")


COMMANDS = (
    run,
    enroll,
    scheduler,
    recover,
    regrade,
    grading_inputs_command,
    net_card_score_command,
    queue,
    top,
    gpu,
    grader,
    results,
)
