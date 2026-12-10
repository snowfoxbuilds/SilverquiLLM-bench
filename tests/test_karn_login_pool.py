"""Per-provider login pools: allocation, waiting, enrollment slots and legacy adoption."""

from __future__ import annotations

import contextlib
import json
import os
import threading
from datetime import UTC, datetime, timedelta

import pytest

from silverquillm.karn.cooldowns import COOLDOWNS_FILE, add_cooldown, cooldown
from silverquillm.karn.definition import KarnError, canonical
from silverquillm.karn.execution import login_profile
from silverquillm.karn.login import LoginProfile
from silverquillm.karn.login_pool import (
    ENROLMENT_ID,
    SLOT_RECORD,
    LoginPool,
    LoginPoolBusyError,
    adopt_legacy_login,
    stored_login_plugin,
)

PLUGIN = "karn-claude-login"
STORED = {
    "karn-claude-login": {".credentials.json": "e30=", ".claude.json": "e30="},
    "karn-codex-login": {"auth.json": "e30="},
}


def pool(tmp_path) -> LoginPool:
    return LoginPool.of(tmp_path / "state", PLUGIN)


def document(plugin=PLUGIN) -> str:
    """A secret document shaped as the plugin's own store writes it."""
    return canonical({"format": 1, "revision": "a" * 32, "files": STORED[plugin]}).decode()


def enroll(profile: LoginProfile, plugin=PLUGIN) -> LoginProfile:
    profile.set_secret("login." + profile.name, document(plugin))
    return profile


def slot(target: LoginPool, name: str) -> LoginProfile:
    return enroll(target.named_slot(name), target.plugin_id)


def pend(profile: LoginProfile, artifact="sha256:" + "a" * 64, run_id="run-x") -> None:
    profile.journal({"run_id": run_id, "plugin_artifact": artifact})


def acquire(target: LoginPool, **options):
    hold = contextlib.ExitStack()
    return hold, target.acquire(hold, poll_seconds=0.01, **options)


def test_capacity_probe_is_read_only_and_obeys_settled_slot_eligibility(tmp_path):
    target = LoginPool(tmp_path / "missing", PLUGIN)
    assert not target.has_claimable_slot()
    assert not target.root.exists()
    target = pool(tmp_path)
    profile = slot(target, "one")
    assert target.has_claimable_slot()
    assert not (profile.directory / "runner.lock").exists()
    with profile.exclusive():
        assert not target.has_claimable_slot()
    assert target.has_claimable_slot()
    now = datetime.now(UTC)
    add_cooldown(profile.directory, cooldown(now, now + timedelta(hours=1), now=now), now=now)
    assert not target.has_claimable_slot()
    ended = {"start": "2026-01-01T00:00:00Z", "end": "2026-01-01T01:00:00Z"}
    ended |= {"set_at": "2026-01-01T00:00:00Z", "scope": "all", "source": "operator"}
    (profile.directory / COOLDOWNS_FILE).write_text(json.dumps({"format": 1, "cooldowns": [ended]}))
    before = {path: path.read_bytes() for path in profile.directory.iterdir() if path.is_file()}
    assert target.has_claimable_slot()
    assert before == {
        path: path.read_bytes() for path in profile.directory.iterdir() if path.is_file()
    }
    pend(profile)
    assert not target.has_claimable_slot()
    assert profile.pending() is not None
    profile.settled()
    profile.set_secret("login.one", "malformed")
    assert not target.has_claimable_slot()
    enroll(profile, "karn-codex-login")
    assert not target.has_claimable_slot()
    enroll(profile)
    assert target.has_claimable_slot()
    with contextlib.ExitStack() as held:
        assert target.acquire(held, wait=False) == profile


@contextlib.contextmanager
def held_elsewhere(profile):
    held, done = threading.Event(), threading.Event()

    def hold():
        with profile.exclusive():
            held.set()
            done.wait(30)

    thread = threading.Thread(target=hold)
    thread.start()
    held.wait()
    try:
        yield done.set
    finally:
        done.set()
        thread.join()


def test_an_empty_pool_refuses_and_names_the_plugin(tmp_path):
    target = pool(tmp_path)
    target.named_slot("unfinished")  # an enrollment that stored nothing is not a slot
    with pytest.raises(KarnError, match="login_pool_empty:karn-claude-login"):
        acquire(target)


def test_nonblocking_acquisition_distinguishes_busy_and_cooling_slots(tmp_path):
    target = pool(tmp_path)
    profile = slot(target, "a")
    with (
        held_elsewhere(profile),
        contextlib.ExitStack() as held,
        pytest.raises(LoginPoolBusyError, match="login_pool_busy:karn-claude-login"),
    ):
        target.acquire(held, wait=False)
    now = datetime.now(UTC)
    add_cooldown(profile.directory, cooldown(now, now + timedelta(hours=1), now=now), now=now)
    with contextlib.ExitStack() as held, pytest.raises(LoginPoolBusyError):
        target.acquire(held, wait=False)


@contextlib.contextmanager
def cooled_while_locking(monkeypatch):
    """As if the run releasing the slot set a Cooldown just before letting its lock go."""
    exclusive = LoginProfile.exclusive

    @contextlib.contextmanager
    def racing(profile):
        with exclusive(profile):
            now = datetime.now(UTC)
            window = cooldown(now - timedelta(seconds=5), now + timedelta(hours=1), now=now)
            add_cooldown(profile.directory, window, now=now)
            yield

    monkeypatch.setattr(LoginProfile, "exclusive", racing)
    yield


def test_a_cooldown_set_while_the_slot_was_held_keeps_the_run_off(tmp_path, monkeypatch):
    target = pool(tmp_path)
    slot(target, "a")
    with (
        cooled_while_locking(monkeypatch),
        contextlib.ExitStack() as held,
        pytest.raises(LoginPoolBusyError),
    ):
        target.acquire(held, wait=False)


def test_a_cooldown_set_while_a_settleable_slot_was_held_keeps_the_run_off(tmp_path, monkeypatch):
    target = pool(tmp_path)
    pend(slot(target, "a"))
    with (
        cooled_while_locking(monkeypatch),
        contextlib.ExitStack() as held,
        pytest.raises(LoginPoolBusyError),
    ):
        target.acquire(held, wait=False, settle_artifact="sha256:" + "a" * 64)


def test_a_free_slot_is_locked_for_the_holder_until_released(tmp_path):
    target = pool(tmp_path)
    slot(target, "a")
    hold, profile = acquire(target)
    assert profile.name == "a" and target.ref(profile) == "karn-claude-login/a"
    with pytest.raises(KarnError, match="login_in_use"), profile.exclusive():
        pass
    hold.close()
    with profile.exclusive():
        pass


def test_a_busy_slot_is_skipped_for_a_free_one(tmp_path):
    target = pool(tmp_path)
    first, second = slot(target, "a"), slot(target, "b")
    with first.exclusive():
        hold, profile = acquire(target)
    assert profile.name == second.name
    hold.close()


def test_named_slots_restrict_acquisition_and_the_capacity_probe(tmp_path):
    target = pool(tmp_path)
    for name in ("slot-1", "slot-2", "slot-3"):
        slot(target, name)
    hold, profile = acquire(target, slots=("slot-3", "slot-2"))
    # The lowest free slot among those named, as without a restriction.
    assert profile.name == "slot-2"
    hold.close()
    with target.slot("slot-2").exclusive(), target.slot("slot-3").exclusive():
        assert target.has_claimable_slot()
        assert not target.has_claimable_slot(slots=("slot-2", "slot-3"))
        with contextlib.ExitStack() as held, pytest.raises(LoginPoolBusyError):
            # slot-1 is free, but it is not one of the named slots.
            target.acquire(held, wait=False, slots=("slot-2", "slot-3"))


def test_claimable_slots_lists_up_to_its_limit_under_a_models_cooldowns(tmp_path):
    target = pool(tmp_path)
    for name in ("slot-1", "slot-2", "slot-3"):
        slot(target, name)
    assert target.claimable_slots() == ["slot-1", "slot-2", "slot-3"]
    assert target.claimable_slots(limit=2) == ["slot-1", "slot-2"]
    with target.slot("slot-1").exclusive():
        assert target.claimable_slots() == ["slot-2", "slot-3"]
        assert target.claimable_slots(slots=("slot-1", "slot-2")) == ["slot-2"]
    now = datetime.now(UTC)
    add_cooldown(
        target.root / "slot-2",
        cooldown(now, now + timedelta(hours=1), now=now, scope="fable"),
        now=now,
    )
    assert target.claimable_slots(model="claude-fable-5-2") == ["slot-1", "slot-3"]
    assert target.claimable_slots(model="claude-opus-5-5") == ["slot-1", "slot-2", "slot-3"]


def test_a_named_slot_that_is_not_enrolled_is_skipped_or_refuses(tmp_path):
    target = pool(tmp_path)
    slot(target, "slot-1")
    messages = []
    hold, profile = acquire(target, slots=("slot-9", "slot-1"), on_wait=messages.append)
    assert profile.name == "slot-1"
    assert messages == ["skipping login slot karn-claude-login/slot-9: login_slot_not_enrolled"]
    hold.close()
    with pytest.raises(KarnError, match="^login_slots_not_enrolled:karn-claude-login$"):
        acquire(target, slots=("slot-9",))


def test_an_empty_pool_names_the_slots_a_restricted_run_asked_for(tmp_path):
    target = pool(tmp_path)
    messages = []
    with pytest.raises(KarnError, match="^login_slots_not_enrolled:karn-claude-login$"):
        acquire(target, slots=("slot-6", "slot-7"), on_wait=messages.append)
    assert messages == [
        f"skipping login slot karn-claude-login/slot-{n}: login_slot_not_enrolled" for n in (6, 7)
    ]
    with pytest.raises(KarnError, match="^login_pool_empty:karn-claude-login$"):
        acquire(target)


def test_the_run_waits_while_every_usable_slot_is_busy(tmp_path):
    target = pool(tmp_path)
    only = slot(target, "a")
    messages = []
    with held_elsewhere(only) as release:
        hold, profile = acquire(target, on_wait=lambda m: (messages.append(m), release()))
    assert profile.name == "a"
    assert messages == ["waiting for a login slot: all 1 usable karn-claude-login slots are busy"]
    hold.close()


def test_a_pending_slot_of_another_plugin_artifact_is_skipped(tmp_path):
    target = pool(tmp_path)
    pend(slot(target, "a"), artifact="sha256:" + "b" * 64)
    with pytest.raises(KarnError, match="login_pool_pending:karn-claude-login"):
        acquire(target, settle_artifact="sha256:" + "a" * 64)
    slot(target, "b")
    hold, profile = acquire(target, settle_artifact="sha256:" + "a" * 64)
    assert profile.name == "b"
    hold.close()


def test_a_settled_slot_is_preferred_over_one_this_run_could_settle(tmp_path):
    target = pool(tmp_path)
    pending = slot(target, "a")
    pend(pending)
    slot(target, "b")
    hold, profile = acquire(target, settle_artifact="sha256:" + "a" * 64)
    assert profile.name == "b"
    # The pending slot was released again, not left locked.
    with pending.exclusive():
        pass
    hold.close()


def test_a_pending_slot_the_run_can_settle_is_the_last_resort(tmp_path):
    target = pool(tmp_path)
    pending = slot(target, "a")
    pend(pending)
    hold, profile = acquire(target, settle_artifact="sha256:" + "a" * 64)
    assert profile.name == "a" and profile.pending()["run_id"] == "run-x"
    hold.close()
    with pytest.raises(KarnError, match="login_pool_pending"):
        acquire(target)


def test_a_waiting_run_does_not_take_a_pending_slot_while_another_is_only_busy(tmp_path):
    target = pool(tmp_path)
    pend(slot(target, "a"), artifact="sha256:" + "b" * 64)
    busy = slot(target, "b")
    with held_elsewhere(busy) as release:
        hold, profile = acquire(target, on_wait=lambda _: release())
    assert profile.name == "b"
    hold.close()


def test_new_slots_are_numbered_and_never_shared(tmp_path):
    target = pool(tmp_path)
    names = []
    threads = [
        threading.Thread(target=lambda: names.append(target.new_slot().name)) for _ in range(8)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(names, key=lambda n: int(n.split("-")[1])) == [f"slot-{i}" for i in range(1, 9)]


def test_a_failed_new_enrollment_leaves_no_slot_behind(tmp_path):
    target = pool(tmp_path)
    unfinished = target.new_slot()
    target.discard_unenrolled(unfinished)
    assert not unfinished.directory.exists()
    kept = enroll(target.new_slot())  # enrollment stored a login, so it is kept
    target.discard_unenrolled(kept)
    assert kept.directory.exists() and kept.name == "slot-1"


@pytest.mark.parametrize("name", ["", ".hidden", "a/b", "x" * 65])
def test_slot_names_are_validated(tmp_path, name):
    with pytest.raises(KarnError, match="invalid_login_slot"):
        pool(tmp_path).slot(name)


def test_run_inputs_resolve_to_pool_slots_and_legacy_profiles(tmp_path):
    state = tmp_path / "state"
    slot = login_profile(state, "karn-claude-login/slot-1")
    assert (slot.directory, slot.name) == (
        state.resolve() / "logins/karn-claude-login/slot-1",
        "slot-1",
    )
    legacy = login_profile(state, "bare-claude-opus")
    assert legacy.directory == state.resolve() / "logins/bare-claude-opus"
    for invalid in ("other-plugin/slot-1", "karn-claude-login/../x", "karn-claude-login/"):
        with pytest.raises(KarnError):
            login_profile(state, invalid)


def legacy_profile(tmp_path, construct="bare-claude-opus", plugin=PLUGIN) -> LoginProfile:
    """A login enrolled before pools existed; enrollment always took its lock."""
    profile = LoginProfile((tmp_path / "state").resolve() / "logins" / construct, construct)
    with profile.exclusive():
        enroll(profile, plugin)
    return profile


STATE = "state"


def adopt(tmp_path, construct="bare-claude-opus", plugin=PLUGIN):
    return adopt_legacy_login(tmp_path / STATE, construct, plugin)


def test_a_settled_legacy_login_moves_into_its_plugins_pool_once(tmp_path):
    legacy = legacy_profile(tmp_path)
    secret = (legacy.directory / "secret.json").read_bytes()
    assert adopt(tmp_path) == "karn-claude-login/bare-claude-opus"
    assert not legacy.directory.exists()
    moved = pool(tmp_path).slot("bare-claude-opus")
    assert (moved.directory / "secret.json").read_bytes() == secret
    assert moved.get_secret("login.bare-claude-opus")
    with pytest.raises(KarnError, match="legacy_login_not_found"):
        adopt(tmp_path)
    assert pool(tmp_path).enrolled() == ["bare-claude-opus"]


def test_a_codex_login_is_never_adopted_into_the_claude_pool(tmp_path):
    legacy = legacy_profile(tmp_path, "bare", plugin="karn-codex-login")
    with pytest.raises(KarnError, match="legacy_login_belongs_to_other_plugin"):
        adopt(tmp_path, "bare", "karn-claude-login")
    assert legacy.directory.exists() and pool(tmp_path).enrolled() == []
    assert adopt(tmp_path, "bare", "karn-codex-login") == "karn-codex-login/bare"


def test_a_legacy_login_without_a_recognizable_store_is_refused(tmp_path):
    legacy = LoginProfile((tmp_path / STATE).resolve() / "logins/odd", "odd")
    with legacy.exclusive():
        legacy.set_secret("login.odd", canonical({"synthetic": "odd"}).decode())
    with pytest.raises(KarnError, match="legacy_login_unrecognized"):
        adopt(tmp_path, "odd")
    assert legacy.directory.exists()


@pytest.mark.parametrize(
    ("files", "plugin"),
    [
        ({"auth.json": "x"}, "karn-codex-login"),
        ({".credentials.json": "x"}, "karn-claude-login"),
        ({".credentials.json": "x", ".claude.json": "y"}, "karn-claude-login"),
        ({"auth.json": "x", ".credentials.json": "y"}, None),
        ({".claude.json": "x"}, None),
        ({}, None),
    ],
)
def test_a_stored_document_names_its_plugin_by_shape(files, plugin):
    value = {"format": 1, "revision": "a" * 32, "files": files}
    assert stored_login_plugin(canonical(value).decode()) == plugin
    assert stored_login_plugin(canonical({**value, "revision": "short"}).decode()) is None
    assert stored_login_plugin(canonical({**value, "extra": 1}).decode()) is None


def test_a_pending_or_busy_legacy_login_stays_where_its_run_names_it(tmp_path):
    legacy = legacy_profile(tmp_path)
    pend(legacy)
    with pytest.raises(KarnError, match="legacy_login_pending"):
        adopt(tmp_path)
    assert legacy.pending() is not None
    legacy.settled()
    (legacy.state / "mounted.json").write_text("{}")  # a harvest not yet finished
    with pytest.raises(KarnError, match="legacy_login_pending"):
        adopt(tmp_path)
    (legacy.state / "mounted.json").unlink()
    with legacy.exclusive(), pytest.raises(KarnError, match="login_in_use"):
        adopt(tmp_path)
    assert adopt(tmp_path)


def test_an_adopted_login_is_never_the_slot_a_removal_was_confirmed_for(tmp_path):
    target = pool(tmp_path)
    enroll(target.named_slot("bare-claude-opus"), PLUGIN)
    confirmed = target.identity("bare-claude-opus")
    target.remove("bare-claude-opus")
    legacy_profile(tmp_path)
    adopt(tmp_path)
    with pytest.raises(KarnError, match="login_slot_replaced"):
        target.remove("bare-claude-opus", identity=confirmed)
    assert target.enrolled() == ["bare-claude-opus"]


def test_adoption_never_replaces_an_existing_slot(tmp_path):
    legacy = legacy_profile(tmp_path)
    existing = pool(tmp_path).named_slot("bare-claude-opus")  # an empty, just-created slot
    with pytest.raises(KarnError, match="login_slot_exists"):
        adopt(tmp_path)
    assert legacy.directory.exists() and existing.directory.exists()
    assert not (existing.directory / "secret.json").exists()


def test_adoption_refuses_what_is_not_a_legacy_login(tmp_path):
    logins = (tmp_path / STATE).resolve() / "logins"
    (logins / "never-locked").mkdir(parents=True)
    (logins / "never-locked/secret.json").write_text('"x"')
    with pytest.raises(KarnError, match="legacy_login_not_found"):
        adopt(tmp_path, "never-locked")
    legacy_profile(tmp_path, "real")
    os.symlink(logins / "real", logins / "linked")
    with pytest.raises(KarnError, match="legacy_login_not_found"):
        adopt(tmp_path, "linked")
    with pytest.raises(KarnError, match="invalid_legacy_login"):
        adopt(tmp_path, PLUGIN)
    with pytest.raises(KarnError, match="invalid_login_pool"):
        adopt(tmp_path, "real", "karn-unknown-login")
    assert (logins / "real/secret.json").exists()


def test_concurrent_adoptions_move_a_legacy_login_exactly_once(tmp_path):
    legacy_profile(tmp_path)
    results, start = [], threading.Barrier(6)

    def attempt():
        start.wait()
        try:
            results.append(adopt(tmp_path))
        except KarnError as error:
            results.append(str(error))

    threads = [threading.Thread(target=attempt) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert results.count("karn-claude-login/bare-claude-opus") == 1
    assert pool(tmp_path).enrolled() == ["bare-claude-opus"]


def test_a_slot_recorded_for_another_plugin_is_never_allocated(tmp_path):
    claude = pool(tmp_path)
    codex = LoginPool.of(tmp_path / STATE, "karn-codex-login")
    stray = slot(codex, "moved")
    os.rename(stray.directory, claude.root / "moved")
    assert claude.enrolled() == []
    with pytest.raises(KarnError, match="login_pool_empty"):
        acquire(claude)
    with pytest.raises(KarnError, match="login_slot_belongs_to_other_plugin"):
        claude.named_slot("moved")


def test_an_unrecorded_slot_holding_a_login_is_never_claimed(tmp_path):
    target = pool(tmp_path)
    unrecorded = slot(target, "a")
    (unrecorded.directory / SLOT_RECORD).unlink()
    assert target.enrolled() == []
    with pytest.raises(KarnError, match="login_slot_unrecorded"):
        target.named_slot("a")


def test_discarding_an_unenrolled_slot_waits_for_no_holder_and_keeps_a_login(tmp_path):
    target = pool(tmp_path)
    fresh = target.new_slot()
    with fresh.exclusive():
        target.discard_unenrolled(fresh)  # another enrollment holds it: kept
    assert fresh.directory.exists()
    enroll(fresh)
    target.discard_unenrolled(fresh)  # it now holds a login: kept
    assert fresh.directory.exists()


def test_a_holder_of_a_removed_slot_is_refused_its_lock(tmp_path):
    target = pool(tmp_path)
    fresh = target.new_slot()
    with fresh.exclusive():  # creates its lock file, as an enrollment's lock would
        pass
    stale = os.open(fresh.directory / "runner.lock", os.O_RDWR)
    try:
        target.discard_unenrolled(fresh)
        assert not fresh.directory.exists()
        recreated = target.named_slot(fresh.name)
        # The new lock file is its own; a lock on the removed one guards nothing.
        with recreated.exclusive():
            pass
        assert not os.path.samestat(os.fstat(stale), os.stat(recreated.directory / "runner.lock"))
    finally:
        os.close(stale)


def test_a_moved_lock_file_is_refused_after_it_is_locked(tmp_path, monkeypatch):
    import fcntl

    original = fcntl.flock
    target = pool(tmp_path)
    profile = slot(target, "a")
    moved = tmp_path / "elsewhere"

    def flock_then_move(descriptor, operation):
        original(descriptor, operation)
        if not moved.exists():
            os.rename(profile.directory, moved)

    monkeypatch.setattr("silverquillm.karn.login.fcntl.flock", flock_then_move)
    with pytest.raises(KarnError, match="login_in_use"), profile.exclusive():
        pass


def test_a_damaged_slot_is_skipped_with_a_warning_and_others_serve(tmp_path):
    target = pool(tmp_path)
    damaged = slot(target, "a")
    slot(target, "b")
    damaged.directory.chmod(0o755)
    warnings = []
    hold, profile = acquire(target, on_wait=warnings.append)
    assert profile.name == "b"
    assert warnings == ["skipping login slot karn-claude-login/a: login_directory_must_be_private"]
    hold.close()
    damaged.directory.chmod(0o700)


def test_locks_taken_while_choosing_are_released_deterministically(tmp_path):
    target = pool(tmp_path)
    pending = slot(target, "a")
    pend(pending)
    unreadable = slot(target, "b")
    (unreadable.directory / "active.json").write_text("[]")  # a malformed journal
    with pytest.raises(KarnError, match="login_pool_pending"):
        acquire(target)
    for profile in (pending, unreadable):
        with profile.exclusive():
            pass
    hold, chosen = acquire(target, settle_artifact="sha256:" + "a" * 64)
    assert chosen.name == "a"
    with unreadable.exclusive():
        pass
    hold.close()


@pytest.mark.parametrize("name", ["karn-claude-login", "karn-codex-login"])
def test_a_plugin_id_is_never_a_legacy_login_name(tmp_path, name):
    with pytest.raises(KarnError, match="invalid_login_profile_name"):
        login_profile(tmp_path / STATE, name)


def test_a_secret_with_a_lone_surrogate_is_unrecognized_not_a_crash(tmp_path):
    assert stored_login_plugin("\ud800") is None
    legacy = legacy_profile(tmp_path)
    tampered = document().replace('"format"', '"\ud800format"')
    (legacy.directory / "secret.json").write_text(json.dumps(tampered))
    with pytest.raises(KarnError, match="legacy_login_unrecognized"):
        adopt(tmp_path)
    assert legacy.directory.exists()


def test_a_slot_with_an_invalid_journal_is_skipped_with_a_warning(tmp_path):
    target = pool(tmp_path)
    broken = slot(target, "a")
    (broken.directory / "active.json").write_text("[]")
    slot(target, "b")
    warnings = []
    hold, profile = acquire(target, on_wait=warnings.append)
    assert profile.name == "b"
    assert warnings == ["skipping login slot karn-claude-login/a: invalid_login_recovery_journal"]
    hold.close()
    with broken.exclusive():
        pass


OTHER = {"karn-claude-login": "karn-codex-login", "karn-codex-login": "karn-claude-login"}
MARKER = "synthetic-credential-marker"


def damage(profile: LoginProfile, kind: str, plugin: str) -> None:
    """Replace a settled slot's secret with one its pool must refuse, holding a marker value."""
    path = profile.directory / "secret.json"
    if kind == "malformed_json":
        path.write_text('"' + MARKER)
    elif kind == "not_a_string":
        path.write_bytes(canonical({"format": 1, "files": {"auth.json": MARKER}}))
    elif kind == "unrecognized_envelope":
        path.write_bytes(canonical(canonical({"synthetic": MARKER}).decode()))
    elif kind == "wrong_plugin":
        path.write_bytes(canonical(document(OTHER[plugin])))
    elif kind == "symlink":
        target = profile.directory.parent / "elsewhere.json"
        target.write_bytes(canonical(document(plugin)))
        path.unlink()
        path.symlink_to(target)
    elif kind == "hardlink":
        os.link(path, profile.directory.parent / "second-name.json")
    elif kind == "oversized":
        path.write_bytes(canonical(MARKER * 20000))
    elif kind == "empty":
        path.write_bytes(b"")
    elif kind == "lone_surrogate":
        path.write_text(json.dumps(document(plugin).replace('"format"', '"\ud800format"')))
    elif kind == "unreadable":
        path.chmod(0)
    else:
        raise AssertionError(kind)


DAMAGE = {
    "malformed_json": "login_secret_malformed",
    "not_a_string": "login_secret_unrecognized",
    "unrecognized_envelope": "login_secret_unrecognized",
    "wrong_plugin": "login_secret_belongs_to_other_plugin",
    "symlink": "login_secret_unreadable",
    "hardlink": "login_secret_unreadable",
    "oversized": "login_secret_unreadable",
    "empty": "login_secret_malformed",
    "lone_surrogate": "login_secret_unrecognized",
    "unreadable": "login_secret_unreadable",
}


def secret_state(profile: LoginProfile):
    path = profile.directory / "secret.json"
    if path.is_symlink():
        return ("link", os.readlink(path), path.stat().st_nlink)
    info = path.stat()
    path.chmod(info.st_mode | 0o600)
    content = path.read_bytes()
    path.chmod(info.st_mode)
    return ("file", content, info.st_nlink, info.st_mode)


@pytest.mark.parametrize("plugin", sorted(STORED))
@pytest.mark.parametrize("kind", sorted(DAMAGE))
def test_a_settled_slot_with_a_damaged_login_is_skipped_for_a_healthy_one(tmp_path, plugin, kind):
    target = LoginPool.of(tmp_path / "state", plugin)
    damaged = slot(target, "a")
    slot(target, "b")
    damage(damaged, kind, plugin)
    before = secret_state(damaged)
    warnings = []
    hold, profile = acquire(target, on_wait=warnings.append)
    assert profile.name == "b"
    assert warnings == [f"skipping login slot {plugin}/a: {DAMAGE[kind]}"]
    assert MARKER not in "".join(warnings)
    # Validation never rewrites, moves, or removes what it refused, and releases its lock.
    assert secret_state(damaged) == before
    assert sorted(p.name for p in damaged.directory.iterdir()) == [
        ENROLMENT_ID,
        SLOT_RECORD,
        "runner.lock",
        "secret.json",
    ]
    with damaged.exclusive():
        pass
    hold.close()


@pytest.mark.parametrize("plugin", sorted(STORED))
def test_a_pool_whose_every_free_slot_is_damaged_refuses_as_unusable(tmp_path, plugin):
    target = LoginPool.of(tmp_path / "state", plugin)
    for name, kind in (("a", "malformed_json"), ("b", "wrong_plugin")):
        damage(slot(target, name), kind, plugin)
    warnings = []
    with pytest.raises(KarnError, match=f"login_pool_unusable:{plugin}"):
        acquire(target, on_wait=warnings.append)
    assert len(warnings) == 2


def test_a_damaged_slot_is_warned_once_while_the_run_waits_for_a_busy_one(tmp_path):
    target = pool(tmp_path)
    damage(slot(target, "a"), "malformed_json", PLUGIN)
    busy = slot(target, "b")
    messages = []

    def waited(message):
        messages.append(message)
        if message.startswith("waiting"):
            release()

    with held_elsewhere(busy) as release:
        hold, profile = acquire(target, on_wait=waited)
    assert profile.name == "b"
    assert messages == [
        "skipping login slot karn-claude-login/a: login_secret_malformed",
        "waiting for a login slot: all 1 usable karn-claude-login slots are busy",
    ]
    hold.close()


def test_a_pending_slot_is_settleable_whatever_its_stored_login_holds(tmp_path):
    """Its plugin judges and may repair the login while settling; the pool does not."""
    target = pool(tmp_path)
    pending = slot(target, "a")
    damage(pending, "malformed_json", PLUGIN)
    pend(pending)
    hold, profile = acquire(target, settle_artifact="sha256:" + "a" * 64)
    assert profile.name == "a" and profile.pending()["run_id"] == "run-x"
    hold.close()
    with pytest.raises(KarnError, match="login_pool_pending:karn-claude-login"):
        acquire(target)


@pytest.mark.parametrize("plugin", sorted(STORED))
def test_a_stored_login_at_its_stores_size_bound_still_serves(tmp_path, plugin):
    target = LoginPool.of(tmp_path / "state", plugin)
    profile = target.named_slot("a")
    padded = canonical({"format": 1, "revision": "a" * 32, "files": dict(STORED[plugin])})
    required = next(iter(STORED[plugin]))
    files = dict(STORED[plugin], **{required: "e" * (65536 - len(padded) + 4)})
    stored = canonical({"format": 1, "revision": "a" * 32, "files": files}).decode()
    assert len(stored.encode()) == 65536
    profile.set_secret("login.a", stored)
    hold, chosen = acquire(target)
    assert chosen.name == "a"
    hold.close()


def test_a_pool_blocked_only_by_unreadable_journals_is_pending_not_unusable(tmp_path):
    """Re-enrolling cannot fix a slot whose recovery journal is broken, so it is not unusable."""
    target = pool(tmp_path)
    (slot(target, "a").directory / "active.json").write_text("[]")
    damage(slot(target, "b"), "malformed_json", PLUGIN)
    with pytest.raises(KarnError, match="login_pool_pending:karn-claude-login"):
        acquire(target, on_wait=lambda _: None)
    pend(target.slot("a"), artifact="sha256:" + "b" * 64)
    with pytest.raises(KarnError, match="login_pool_pending:karn-claude-login"):
        acquire(target, on_wait=lambda _: None)


def test_a_state_root_under_a_linked_parent_is_created_on_first_use(tmp_path):
    # A state root whose parent is a valid link and whose final directory does not exist yet
    # is a supported first use: the pool resolves through the link and creates what is missing.
    real = tmp_path / "real"
    real.mkdir()
    (tmp_path / "linked").symlink_to(real)
    pool = LoginPool.of(tmp_path / "linked" / "state", "karn-claude-login")
    assert (real / "state" / "logins" / "karn-claude-login").is_dir()
    assert pool.root.resolve() == (real / "state" / "logins" / "karn-claude-login").resolve()
