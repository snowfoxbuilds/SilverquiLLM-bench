"""Slots of one subscription account: how they are told, what counts together, and the way out
after an early reset (KARN-BENCHMARK-CONTRACT.md, Subscription authentication; RUN-MONITORING.md,
Estimated Weekly Usage)."""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from click.testing import CliRunner

from silverquillm.cli import main
from silverquillm.karn import accounts, usage_limit
from silverquillm.karn.accounts import ACCOUNT_FILE, KEY_FILE, mark_accounts, read_mark, signing_in
from silverquillm.karn.cooldowns import (
    add_cooldown,
    cooldown,
    edit_schedule,
    edited,
    read_schedule,
)
from silverquillm.karn.unrecorded_usage import add_quietly, add_unrecorded, read_unrecorded
from silverquillm.karn.usage_limit import UsageLimit, check_account, note_reset, set_limit
from silverquillm.monitor import usage as monitor_usage
from silverquillm.monitor.estimates import newest_reading
from silverquillm.monitor.headless import _login
from silverquillm.monitor.history import WEEKLY, UsageReading

from .test_karn_subscription_usage import claude_event, write_lines
from .test_karn_usage_limit import CONFIG
from .test_monitor import NOW, enroll_slot
from .test_monitor import publish as publish_record
from .test_monitor_records import Host, claude_usage

CODEX, CLAUDE = "karn-codex-login", "karn-claude-login"
ACCOUNT, USER = "account-private-id", "user-private-id"
RESET = datetime(2026, 10, 9, tzinfo=UTC)
EARLIER = NOW - timedelta(days=5)


def stored(files):
    document = json.dumps({"format": 1, "revision": "0" * 32, "files": files})
    return json.dumps(document)


def codex_secret(account=ACCOUNT, user=USER, *, token=None):
    claims = {"https://api.openai.com/auth": {"chatgpt_account_id": account}}
    if user is not None:
        claims["https://api.openai.com/auth"]["chatgpt_user_id"] = user
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    tokens = {"id_token": token or f"head.{payload}.sign", "access_token": "token-secret"}
    return stored({"auth.json": json.dumps({"tokens": tokens})})


def claude_secret(account=ACCOUNT, user=USER):
    config = {"oauthAccount": {"organizationUuid": account, "accountUuid": user}}
    return stored({".credentials.json": "{}", ".claude.json": json.dumps(config)})


def sign_in(directory: Path, secret: str):
    """As ``enroll_login`` runs a sign-in."""
    with signing_in(directory, directory.parent.name):
        (directory / "secret.json").write_text(secret)


def refresh_token(directory: Path, secret: str):
    """As a run's login harvest leaves another secret, with no sign-in."""
    (directory / "secret.json").write_text(secret)


class Pool:
    """A Claude pool on one host: the fixture host's own slot and more beside it."""

    def __init__(self, tmp_path, **slots):
        self.host = Host(tmp_path)
        self.root = self.host.state / "logins" / CLAUDE
        for name, secret in slots.items():
            enroll_slot(self.host.state, CLAUDE, name, secret)

    def __getitem__(self, name) -> Path:
        return self.root / name

    def mark(self, now=EARLIER):
        return mark_accounts(self.root, CLAUDE, [p.name for p in self.root.iterdir()], now=now)

    def limit(self, percent=90.0, *names):
        for name in names:
            set_limit(self[name], UsageLimit(percent), now=NOW)

    def publish(self, run_id, slot, percent, **extra):
        usage = claude_usage(percent, resets="2026-10-09T00:00:00Z")
        login = f"{CLAUDE}/{slot}"
        publish_record(self.host.repo, run_id, usage=usage, requests=[], login=login, **extra)

    def check(self, name, **extra):
        return check_account(
            self[name],
            f"{CLAUDE}/{name}",
            "claude",
            state_root=self.host.state,
            runs_dir=self.host.runs,
            results_repo=self.host.repo,
            now=self.host.now,
            config=CONFIG,
            **extra,
        )

    def held(self, name):
        return [c.end for c in read_schedule(self[name], now=self.host.now)]

    def percents(self):
        return {
            view.status.slot: view.weekly.percent if view.weekly else None
            for view in self.host.snapshot().profiles
        }


def reading(percent, at=NOW, resets=RESET):
    return UsageReading("claude", percent, 10080, resets, at, window=WEEKLY)


# Telling the account ---------------------------------------------------------------


@pytest.mark.parametrize(("plugin", "secret"), [(CODEX, codex_secret), (CLAUDE, claude_secret)])
def test_slots_of_one_account_get_one_mark_that_names_nothing(tmp_path, plugin, secret):
    pool = tmp_path / "logins" / plugin
    slots = {
        "slot-1": secret(),
        "slot-2": secret(),
        "slot-3": secret(user="another-member"),
        "slot-4": secret(account="another-account"),
    }
    for name, content in slots.items():
        enroll_slot(tmp_path, plugin, name, content)
    marks = mark_accounts(pool, plugin, list(slots), now=NOW)
    assert marks["slot-1"].account == marks["slot-2"].account
    assert len({mark.account for mark in marks.values()}) == 3
    written = b"".join(p.read_bytes() for p in pool.glob(f"*/{ACCOUNT_FILE}"))
    for private in (ACCOUNT, USER, "another-member", "token-secret"):
        assert private.encode() not in written
    assert marks["slot-1"].account not in repr(marks["slot-1"])
    for path in (pool / "slot-1" / ACCOUNT_FILE, pool.parent / KEY_FILE):
        assert path.stat().st_mode & 0o777 == 0o600


def test_another_host_marks_the_same_account_differently(tmp_path):
    found = set()
    for host in ("a", "b"):
        enroll_slot(tmp_path / host, CODEX, "slot-1", codex_secret())
        root = tmp_path / host / "logins" / CODEX
        found.add(mark_accounts(root, CODEX, ["slot-1"], now=NOW)["slot-1"].account)
    assert len(found) == 2


@pytest.mark.parametrize(
    "secret",
    [
        '"opaque"',
        "not json",
        stored({}),
        stored({"auth.json": "[]"}),
        codex_secret(user=None),
        codex_secret(account=""),
        codex_secret(token="no-claims"),
        codex_secret(token="head.!!!.sign"),
        codex_secret(token="head.é.sign"),
    ],
)
def test_a_login_whose_account_cannot_be_told_has_no_mark(tmp_path, secret):
    directory = enroll_slot(tmp_path, CODEX, "slot-1", secret)
    assert mark_accounts(directory.parent, CODEX, ["slot-1"], now=NOW) == {}
    assert read_mark(directory) is None


def test_slots_whose_account_cannot_be_told_stand_alone(tmp_path):
    pool = Pool(tmp_path, one='"opaque"', two='"opaque"')
    pool.limit(90.0, "one", "two")
    pool.publish("r1", "one", 98.0)
    assert list(pool.check("one")) == [f"{CLAUDE}/one"]
    assert (pool.held("one"), pool.held("two")) == ([RESET], [])
    assert pool.percents()["two"] is None or pool.percents()["two"] < 90


def overlapping(percent, *, ended, resets=RESET):
    """An untimed Claude reading of a container that stopped at ``ended``."""
    return UsageReading("claude", percent, 10080, resets, None, ended, WEEKLY)


# One account, one allowance --------------------------------------------------------


def test_the_newest_reading_of_any_slot_closes_every_slot_of_the_account(tmp_path):
    pool = Pool(tmp_path, one=claude_secret(), two=claude_secret(), other=claude_secret("x"))
    pool.mark()
    pool.limit(90.0, "one", "two", "other")
    pool.publish("r1", "two", 22.0)
    pool.publish("r2", "other", 30.0)
    assert not any(pool.check("one").values())
    written = pool.check("one", readings=[reading(98.0)])
    assert {ref.rpartition("/")[2] for ref, held in written.items() if held} == {"one", "two"}
    assert (pool.held("one"), pool.held("two"), pool.held("other")) == ([RESET], [RESET], [])


def test_a_run_on_a_slot_without_a_limit_closes_the_accounts_limited_ones(tmp_path):
    pool = Pool(tmp_path, one=claude_secret(), two=claude_secret())
    pool.mark()
    pool.limit(90.0, "two")
    usage_limit.check_quietly(
        pool["one"],
        f"{CLAUDE}/one",
        "claude",
        state_root=pool.host.state,
        runs_dir=pool.host.runs,
        results_repo=pool.host.repo,
        now=NOW,
        config=CONFIG,
        readings=lambda: [reading(98.0)],
    )
    assert (pool.held("one"), pool.held("two")) == ([], [RESET])


def test_a_newer_lower_reading_of_another_slot_counts_too(tmp_path):
    pool = Pool(tmp_path, one=claude_secret(), two=claude_secret())
    pool.mark()
    pool.publish("r1", "one", 98.0)
    stamp = pool.host.snapshot()
    before = {v.status.slot: v.weekly.percent for v in stamp.profiles if v.weekly}
    assert before["one"] == before["two"] >= 98.0
    pool.limit(90.0, "two")
    assert not any(pool.check("one", readings=[reading(3.0)]).values())


def test_a_lower_reading_of_a_run_that_ended_later_hides_no_higher_one(tmp_path):
    pool = Pool(tmp_path, one=claude_secret(), two=claude_secret())
    pool.mark()
    pool.limit(90.0, "one", "two")
    higher = overlapping(95.0, ended=NOW - timedelta(hours=2))
    lower = overlapping(60.0, ended=NOW - timedelta(hours=1))
    assert all(pool.check("one", readings=[higher, lower]).values())


def test_a_lower_untimed_reading_wins_only_in_a_window_of_its_own():
    old = overlapping(95.0, ended=NOW - timedelta(hours=2))
    after_reset = overlapping(3.0, ended=NOW, resets=RESET + timedelta(days=5))
    assert newest_reading("claude", [old, after_reset]) == after_reset
    same = overlapping(3.0, ended=NOW)
    assert newest_reading("claude", [old, same]) == old
    timed = reading(3.0)
    assert newest_reading("claude", [old, timed]) == timed


def test_the_monitor_shows_one_figure_and_the_slots_that_share_it(tmp_path):
    pool = Pool(tmp_path, one=claude_secret(), two=claude_secret())
    pool.mark()
    pool.publish("r1", "one", 60.0)
    views = {view.status.slot: view for view in pool.host.snapshot().profiles}
    shown = {name: _login(view) for name, view in views.items()}
    assert shown["two"]["weekly_usage_percent"] == shown["one"]["weekly_usage_percent"] >= 60.0
    assert (shown["one"]["account_slots"], shown["two"]["account_slots"]) == (["two"], ["one"])
    assert shown["bare-claude-opus"]["account_slots"] is None
    assert views["one"].status.account.account not in json.dumps(shown)


# A slot signed in to another account -------------------------------------------------


def test_a_slots_old_account_never_holds_the_slots_of_its_new_one(tmp_path):
    pool = Pool(tmp_path, moved=claude_secret("old"), stays=claude_secret("new"))
    pool.mark()
    pool.limit(90.0, "moved", "stays")
    pool.publish("r1", "moved", 98.0)
    assert pool.percents()["moved"] >= 98.0
    sign_in(pool["moved"], claude_secret("new"))
    assert not any(pool.check("stays").values())
    assert not any(pool.check("moved").values())
    assert (pool.held("moved"), pool.held("stays")) == ([], [])


def test_a_change_of_account_ends_the_hold_of_the_old_one(tmp_path):
    pool = Pool(tmp_path, moved=claude_secret("old"))
    now = datetime.now(UTC).replace(microsecond=0)
    pool.mark(now)
    mine = cooldown(now, now + timedelta(days=2), now=now)
    for held in (mine, cooldown(now, now + timedelta(days=1), now=now, source="usage-limit")):
        add_cooldown(pool["moved"], held, now=now)
    sign_in(pool["moved"], claude_secret("old"))
    assert len(read_schedule(pool["moved"])) == 2
    sign_in(pool["moved"], claude_secret("new"))
    assert read_schedule(pool["moved"]) == [mine]


def test_a_change_through_an_untold_account_still_counts_as_one(tmp_path):
    pool = Pool(tmp_path, moved=claude_secret("old"))
    pool.mark()
    sign_in(pool["moved"], '"opaque"')
    assert "moved" not in pool.mark()
    before = datetime.now(UTC)
    sign_in(pool["moved"], claude_secret("new"))
    assert pool.mark(NOW)["moved"].own_since >= before


def test_signing_in_to_the_same_account_changes_nothing(tmp_path):
    pool = Pool(tmp_path, one=claude_secret())
    known = pool.mark()["one"]
    add_cooldown(pool["one"], cooldown(NOW, RESET, now=NOW, source="usage-limit"), now=NOW)
    sign_in(pool["one"], claude_secret())
    assert pool.mark(NOW)["one"] == known
    assert pool.held("one") == [RESET]


def test_a_look_that_failed_after_a_sign_in_is_made_up_for(tmp_path, monkeypatch):
    pool = Pool(tmp_path, moved=claude_secret("old"))
    known = pool.mark()["moved"]
    add_cooldown(pool["moved"], cooldown(NOW, RESET, now=NOW, source="usage-limit"), now=NOW)
    with monkeypatch.context() as patch:
        patch.setattr(accounts, "mark_accounts", lambda *a, **k: 1 / 0)
        sign_in(pool["moved"], claude_secret("new"))
    assert read_mark(pool["moved"]) == known
    assert pool.mark(NOW)["moved"].own_since == NOW
    assert pool.held("moved") == []


@pytest.mark.parametrize("damage", [None, b"short"])
def test_a_lost_key_costs_no_hold_and_no_reading(tmp_path, damage):
    pool = Pool(tmp_path, one=claude_secret(), two=claude_secret(), alone=claude_secret("x"))
    pool.mark()
    pool.limit(90.0, "one", "two", "alone")
    pool.publish("r1", "one", 98.0)
    pool.publish("r2", "alone", 97.0)
    pool.check("one"), pool.check("alone")
    before = pool.percents()
    key = pool.root.parent / KEY_FILE
    key.unlink() if damage is None else key.write_bytes(damage)
    marks = pool.mark(NOW)
    assert marks["one"].account == marks["two"].account != marks["alone"].account
    assert [pool.held(name) for name in ("one", "two", "alone")] == [[RESET]] * 3
    assert pool.percents() == before


def test_a_token_naming_another_user_without_a_sign_in_lifts_nothing(tmp_path):
    pool = Pool(tmp_path, one=claude_secret(), two=claude_secret())
    pool.mark()
    pool.limit(90.0, "one", "two")
    pool.publish("r1", "one", 98.0)
    pool.check("one")
    refresh_token(pool["one"], claude_secret(user="spelled-differently"))
    mark = pool.mark(NOW)["one"]
    # It lends nothing older to the slots it now matches, yet keeps what it read itself.
    assert (mark.since, mark.own_since) == (NOW, None)
    assert pool.held("one") == [RESET]
    assert pool.percents()["one"] >= 98.0


@pytest.mark.parametrize("told_before", [True, False])
def test_a_sign_in_during_a_check_takes_no_hold_of_the_old_account(
    tmp_path, monkeypatch, told_before
):
    old = claude_secret("old") if told_before else '"opaque"'
    pool = Pool(tmp_path, one=claude_secret("old"), moved=old)
    pool.mark()
    if not told_before:  # a slot signed in once already, to an account that cannot be told
        sign_in(pool["moved"], claude_secret("older"))
        sign_in(pool["moved"], old)
    pool.limit(90.0, "one", "moved")
    estimate = monitor_usage.estimate_account_usage

    def then_sign_in(*args, **kwargs):
        found = estimate(*args, **kwargs)
        sign_in(pool["moved"], claude_secret("new"))
        return found

    monkeypatch.setattr(monitor_usage, "estimate_account_usage", then_sign_in)
    checked = "one" if told_before else "moved"
    pool.check(checked, readings=[reading(98.0, at=datetime.now(UTC) + timedelta(days=1))])
    assert pool.held("moved") == []
    assert pool.held("one") == ([RESET] if told_before else [])


def test_a_login_left_without_its_ids_by_a_run_keeps_its_account(tmp_path):
    pool = Pool(tmp_path, one=claude_secret())
    known = pool.mark()["one"]
    refresh_token(pool["one"], '"opaque"')
    assert pool.mark(NOW)["one"] == known
    refresh_token(pool["one"], claude_secret())
    assert pool.mark(NOW)["one"] == known


def test_a_first_look_keeps_the_slots_own_readings_but_lends_none(tmp_path):
    """What a slot saw before its account was first told may be another account's."""
    pool = Pool(tmp_path, one=claude_secret(), two=claude_secret())
    pool.limit(90.0, "one", "two")
    pool.publish("r1", "one", 98.0)
    pool.check("two")
    assert (pool.held("one"), pool.held("two")) == ([RESET], [])


def test_a_new_slot_under_a_removed_ones_name_starts_afresh(tmp_path):
    directory = tmp_path / "logins" / CLAUDE / "slot-1"
    directory.mkdir(parents=True)
    before = datetime.now(UTC)
    sign_in(directory, claude_secret())
    assert read_mark(directory).own_since >= before
    assert not (directory / accounts.SIGN_IN_FILE).exists()


# Failures ----------------------------------------------------------------------------


def test_accounts_that_cannot_be_compared_leave_the_slot_checked_alone(
    tmp_path, monkeypatch, capsys
):
    pool = Pool(tmp_path, one=claude_secret(), two=claude_secret())
    pool.mark()
    pool.limit(90.0, "one", "two")

    def broken(*args, **kwargs):
        raise OSError(ACCOUNT)

    monkeypatch.setattr(accounts, "mark_accounts", broken)
    pool.check("one", readings=[reading(98.0)])
    assert (pool.held("one"), pool.held("two")) == ([RESET], [])
    error = capsys.readouterr().err
    assert "login_accounts_not_compared" in error and ACCOUNT not in error


def test_one_busy_schedule_leaves_the_others_checked(tmp_path, monkeypatch, capsys):
    pool = Pool(tmp_path, one=claude_secret(), two=claude_secret(), three=claude_secret())
    pool.mark()
    pool.limit(90.0, "one", "two", "three")
    apply = usage_limit.apply_limit

    def busy(directory, *args, **kwargs):
        if directory.name == "two":
            raise usage_limit.KarnError("cooldown_schedule_busy")
        return apply(directory, *args, **kwargs)

    monkeypatch.setattr(usage_limit, "apply_limit", busy)
    pool.check("one", readings=[reading(98.0)])
    assert [bool(pool.held(name)) for name in ("one", "two", "three")] == [True, False, True]
    assert f"{CLAUDE}/two: usage_limit_check_failed" in capsys.readouterr().err


@pytest.mark.parametrize("content", ["", "[]", '{"format":1,"account":7}', '{"format":2}'])
def test_a_damaged_mark_is_none(tmp_path, content):
    (tmp_path / ACCOUNT_FILE).write_text(content)
    assert read_mark(tmp_path) is None


# An early reset ------------------------------------------------------------------------


def test_an_early_reset_voids_what_the_account_read_before_it(tmp_path):
    pool = Pool(tmp_path, one=claude_secret(), two=claude_secret())
    pool.mark()
    pool.limit(90.0, "one", "two")
    pool.publish("r1", "one", 98.0)
    pool.check("one")
    kept = cooldown(NOW, RESET, now=NOW, note="mine")
    add_cooldown(pool["two"], kept, now=NOW)
    [hold] = read_schedule(pool["one"], now=NOW)
    longer = edited(hold, end=RESET + timedelta(days=2))
    edit_schedule(pool["one"], lambda cooldowns: [longer], now=NOW)
    # A hold the operator lengthened is still the limit's; one of their own is not.
    assert note_reset(pool["one"], now=NOW) == [longer]
    assert [c.end for c in note_reset(pool["two"], now=NOW)] == [RESET]
    assert read_schedule(pool["two"], now=NOW) == [kept]
    pool.host.now = NOW + timedelta(hours=1)
    assert not any(pool.check("one").values())
    assert all(p is None or p < 90 for p in pool.percents().values())
    later = [reading(95.0, at=pool.host.now, resets=RESET + timedelta(days=7))]
    assert all(pool.check("two", readings=later).values())


def test_the_command_covers_every_slot_of_the_account_and_no_other(tmp_path):
    pool = Pool(tmp_path, one=claude_secret(), two=claude_secret(), other=claude_secret("x"))
    now = datetime.now(UTC)
    for name in ("one", "two", "other"):
        held = cooldown(now, now + timedelta(days=2), now=now, source="usage-limit")
        add_cooldown(pool[name], held, now=now)
    args = ["login", "usage-reset", "claude", "one", "--state-root", str(pool.host.state)]
    result = CliRunner().invoke(main, args)
    assert result.exit_code == 0, result.output
    lines = result.output.splitlines()
    assert [line for line in lines if "until" not in line] == [
        f"{CLAUDE}/one: usage counts from now",
        f"{CLAUDE}/two: usage counts from now",
    ]
    removed = "removed the usage-limit cooldown on every run until"
    assert [line.split(" until")[0] + " until" for line in lines if "until" in line] == [
        f"{CLAUDE}/one: {removed}",
        f"{CLAUDE}/two: {removed}",
    ]
    assert [len(read_schedule(pool[n])) for n in ("one", "two", "other")] == [0, 0, 1]
    listed = CliRunner().invoke(main, ["login", "ls", "--state-root", str(pool.host.state)]).output
    assert "same account as two" in listed and "same account as one" in listed
    assert ACCOUNT not in listed + result.output


# Containers that leave no record ----------------------------------------------------------


def test_a_judges_claude_reading_counts_for_the_account(tmp_path):
    pool = Pool(tmp_path, one=claude_secret(), two=claude_secret())
    pool.mark()
    pool.limit(90.0, "one", "two")
    stdout = write_lines(tmp_path / "stdout.log", [claude_event(0.97, int(RESET.timestamp()))])
    add_unrecorded(pool["one"], "claude", codex=None, stdout=stdout, model="m", now=NOW)
    assert all(pool.check("two").values())
    assert pool.percents()["two"] == 97.0
    # Nothing but numbers and times is kept of what the container wrote.
    assert "secret-session" not in (pool["one"] / "unrecorded-usage.json").read_text()


def test_a_judges_spend_counts_only_where_it_gave_no_reading(tmp_path):
    result = {"type": "result", "total_cost_usd": 12.5}
    spent = write_lines(tmp_path / "spent.log", [result, result])
    add_unrecorded(tmp_path, "claude", codex=None, stdout=spent, model="claude-fable-5", now=NOW)
    [(stamp, usd, fable)] = read_unrecorded(tmp_path).spend
    assert (stamp, usd, fable) == (int(NOW.timestamp() * 1000), 25, True)
    read = write_lines(tmp_path / "read.log", [claude_event(0.4), result])
    add_unrecorded(tmp_path, "claude", codex=None, stdout=read, model="m", now=NOW)
    found = read_unrecorded(tmp_path)
    assert len(found.spend) == 1 and found.readings[0].utilization_percent == 40.0
    # A later container without a reading keeps the last one seen.
    add_unrecorded(tmp_path, "claude", codex=None, stdout=spent, model="m", now=NOW)
    found = read_unrecorded(tmp_path)
    assert len(found.spend) == 2 and found.readings[0].utilization_percent == 40.0


def test_a_codex_judge_without_a_reading_is_priced_by_its_tokens(tmp_path):
    usage = {"input_tokens": 1_000_000, "cached_input_tokens": 0, "output_tokens": 0}
    usage["cache_write_input_tokens"] = 0
    stdout = write_lines(tmp_path / "out.log", [{"type": "turn.completed", "usage": usage}])
    add_unrecorded(tmp_path, "codex", codex=None, stdout=stdout, model="gpt-6-luna", now=NOW)
    [(_, usd, _)] = read_unrecorded(tmp_path).spend
    assert usd > 0
    add_unrecorded(tmp_path, "codex", codex=None, stdout=stdout, model="unpriced", now=NOW)
    assert len(read_unrecorded(tmp_path).spend) == 1


WEEKLY_90 = {"provider": "claude", "utilization_percent": 90.0, "window_minutes": 10080}


@pytest.mark.parametrize(
    "damaged",
    [
        {"weekly": {"bound": "2026-10-07T11:00:00", "reading": {**WEEKLY_90}}},
        {"weekly": {"bound": 7, "reading": {**WEEKLY_90}}},
        {"spend": [[1791370000000, "NaN", False]]},
        {"spend": [[1791370000000, "Infinity", False]]},
        {"spend": [[1791370000000, "1e400", False]]},
        {"spend": [[10**30, "1", False]]},
    ],
)
def test_one_slots_damaged_file_costs_nobody_else(tmp_path, damaged):
    if "weekly" in damaged:
        damaged["weekly"]["reading"]["resets_at"] = "2026-10-09T00:00:00Z"
    pool = Pool(tmp_path, one=claude_secret(), two=claude_secret())
    pool.mark()
    pool.limit(90.0, "one", "two")
    pool.publish("r1", "two", 60.0)
    (pool["one"] / "unrecorded-usage.json").write_text(json.dumps({"format": 1, **damaged}))
    assert 60.0 <= pool.percents()["two"] < 90.0
    assert not any(pool.check("one").values())
    assert all(pool.check("two", readings=[reading(98.0)]).values())


def test_a_judge_whose_usage_cannot_be_kept_goes_on(tmp_path, capsys):
    gone = tmp_path / "gone"
    add_quietly(gone, "claude", codex=None, stdout=gone, model=None, now=NOW)
    assert "unrecorded_usage_not_kept" in capsys.readouterr().err


@pytest.mark.parametrize(
    "content",
    ["", "[]", '{"format":1,"spend":[["x","y",1]]}', '{"format":1,"weekly":{"bound":"never"}}'],
)
def test_damaged_unrecorded_usage_is_none(tmp_path, content):
    (tmp_path / "unrecorded-usage.json").write_text(content)
    assert read_unrecorded(tmp_path).readings == ()
    stdout = write_lines(tmp_path / "out.log", [claude_event(0.5)])
    add_unrecorded(tmp_path, "claude", codex=None, stdout=stdout, model=None, now=NOW)
    assert read_unrecorded(tmp_path).readings[0].utilization_percent == 50.0
