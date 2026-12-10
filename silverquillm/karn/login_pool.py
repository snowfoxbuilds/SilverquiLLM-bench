"""Per-provider pools of subscription logins, each serving one run at a time.

A pool holds one enrolled login per slot under ``<state-root>/logins/<plugin-id>/<slot>``;
any construct with that login plugin may use any free slot, so the number of slots is the
number of concurrent runs on that provider. A credential is never copied between slots:
refresh tokens rotate on use, so a copy would invalidate its original.
"""

from __future__ import annotations

import contextlib
import fcntl
import itertools
import os
import re
import secrets
import shutil
import stat
import sys
import time
from collections.abc import Callable, Collection
from dataclasses import dataclass
from pathlib import Path

from .cooldowns import held_until
from .definition import KarnError, canonical, read_regular, strict_json
from .login import LOGIN_PLUGINS, LoginInUseError, LoginProfile, private_directory, write_private
from .login_block import is_blocked

SLOT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
# ASCII digits only: ``str.isdigit`` also accepts characters ``int`` refuses, such as ``²``.
_DIGITS = re.compile(r"([0-9]+)")
DEFAULT_POLL_SECONDS = 5.0
SLOT_RECORD = "pool.json"
ENROLMENT_ID = "enrolment-id"
_ENROLMENT_ID = re.compile(r"[0-9a-f]{32}")
# A secret file holds one JSON string of at most 64 KiB, escaped: the bound its store keeps.
SECRET_FILE_LIMIT = 2 * 65536 + 2
# What each plugin's store keeps in its secret document: the login file it requires, and
# every file it may hold. The two sets are disjoint, so a document names its plugin.
STORED_LOGIN_FILES = {
    "karn-codex-login": ("auth.json", frozenset({"auth.json"})),
    "karn-claude-login": (".credentials.json", frozenset({".credentials.json", ".claude.json"})),
}


def slot_order(name: str) -> tuple:
    """Sort key putting ``slot-2`` before ``slot-10``: digit runs compare as numbers."""
    return tuple(
        (0, int(part), part) if _DIGITS.fullmatch(part) else (1, 0, part)
        for part in _DIGITS.split(name)
        if part
    )


class LoginPoolUnavailableError(KarnError):
    """No slot can ever serve this run until the operator enrolls or recovers one."""


class LoginPoolBusyError(KarnError):
    """Usable slots exist, but their owners or cooldowns prevent an immediate claim."""

    model: str | None = None
    """The refused run's model, when known: which slots a Fable-only Cooldown keeps from it."""


def logins_root(state_root: Path) -> Path:
    return Path(state_root).resolve() / "logins"


def _fsync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _announce(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def enrolled_slots(pool: Path, plugin_id: str) -> list[str]:
    """A pool's enrolled slots, like ``LoginPool.enrolled`` but never creating the pool directory."""
    try:
        entries = sorted(os.scandir(pool), key=lambda entry: slot_order(entry.name))
    except OSError:
        return []
    return [
        entry.name
        for entry in entries
        if SLOT_NAME.fullmatch(entry.name)
        and entry.is_dir(follow_symlinks=False)
        and (Path(entry.path) / "secret.json").is_file()
        and recorded_plugin(Path(entry.path)) == plugin_id
    ]


def write_enrolment_id(directory: Path) -> str:
    """Give a slot directory a new random enrolment id, replacing any it holds."""
    value = secrets.token_hex(16)
    write_private(directory / ENROLMENT_ID, value.encode())
    return value


def enrolment_id(directory: Path) -> str:
    """The slot's enrolment id, written now for a slot enrolled before ids existed.

    A directory's inode is reused as soon as it is freed, so a slot removed and enrolled
    again under its name would otherwise look like the one a removal was confirmed for.
    Callers hold the pool's lock, under which every slot is created, adopted and removed,
    so the id read is the enrolled slot's own and a missing one is written once.
    """
    path = directory / ENROLMENT_ID
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return write_enrolment_id(directory)
    except OSError:
        raise KarnError("login_slot_identity_unavailable") from None
    with os.fdopen(descriptor, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise KarnError("login_slot_identity_unavailable")
        value = stream.read(64).decode("ascii", "replace")
    if not _ENROLMENT_ID.fullmatch(value):
        raise KarnError("login_slot_identity_unavailable")
    return value


def recorded_plugin(directory: Path) -> str | None:
    """The plugin a slot was created for, or None when its record is missing or malformed."""
    try:
        value = strict_json(read_regular(directory / SLOT_RECORD, limit=4096))
    except KarnError:
        return None
    return value.get("plugin_id") if isinstance(value, dict) else None


def stored_login_plugin(document: object) -> str | None:
    """The plugin whose store wrote this secret document, judged by its exact shape."""
    try:
        value = strict_json(document.encode()) if isinstance(document, str) else None
    except (KarnError, UnicodeError):
        # A tampered secret can carry a lone surrogate, which no store ever writes.
        return None
    if not isinstance(value, dict) or set(value) != {"format", "revision", "files"}:
        return None
    revision, files = value["revision"], value["files"]
    if (
        value["format"] != 1
        or not isinstance(revision, str)
        or not re.fullmatch(r"[0-9a-f]{32}", revision)
        or not isinstance(files, dict)
        or not all(isinstance(content, str) for content in files.values())
    ):
        return None
    for plugin_id, (required, allowed) in STORED_LOGIN_FILES.items():
        if required in files and set(files) <= allowed:
            return plugin_id
    return None


def stored_secret_plugin(directory: Path) -> str:
    """The plugin whose store wrote the secret document in ``directory``.

    The file is read with its store's bound and never followed through a link. A failure
    names only what is wrong with the file, never its content.
    """
    try:
        raw = read_regular(directory / "secret.json", limit=SECRET_FILE_LIMIT)
    except KarnError:
        raise KarnError("login_secret_unreadable") from None
    try:
        document = strict_json(raw)
    except KarnError:
        raise KarnError("login_secret_malformed") from None
    owner = stored_login_plugin(document)
    if owner is None:
        raise KarnError("login_secret_unrecognized")
    return owner


@dataclass(frozen=True)
class LoginPool:
    root: Path
    plugin_id: str

    @classmethod
    def of(cls, state_root: Path, plugin_id: str) -> LoginPool:
        if plugin_id not in LOGIN_PLUGINS:
            raise KarnError("invalid_login_pool")
        return cls(private_directory(logins_root(state_root) / plugin_id), plugin_id)

    def ref(self, profile: LoginProfile) -> str:
        """The name a run input and record carry, from which recovery finds the slot again."""
        return f"{self.plugin_id}/{profile.name}"

    def slot(self, name: str) -> LoginProfile:
        """The slot a run names.

        A removed slot's directory may be recreated here, harmlessly: without its pool
        record and secret it is never allocated, and its lock file is a new one.
        """
        if not SLOT_NAME.fullmatch(name):
            raise KarnError("invalid_login_slot")
        return LoginProfile(self.root / name, name)

    @contextlib.contextmanager
    def _creating(self):
        """Serialize creating, adopting and discarding slots, which all change the pool root."""
        descriptor = os.open(
            self.root / ".pool.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600
        )
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            yield
        finally:
            os.close(descriptor)

    def _claim(self, name: str) -> LoginProfile:
        profile = self.slot(name)
        recorded = recorded_plugin(profile.directory)
        if recorded is None and (profile.directory / "secret.json").exists():
            raise KarnError("login_slot_unrecorded")
        if recorded not in (None, self.plugin_id):
            raise KarnError("login_slot_belongs_to_other_plugin")
        if recorded is None:
            write_private(profile.directory / SLOT_RECORD, canonical({"plugin_id": self.plugin_id}))
        if not (profile.directory / "secret.json").exists():
            # Whatever id an unenrolled directory holds belongs to no login this pool knows.
            write_enrolment_id(profile.directory)
        return profile

    def enrolled(self) -> list[str]:
        """Slots of this plugin holding a stored login; an unfinished enrollment is not one."""
        names = []
        for entry in sorted(self.root.iterdir(), key=lambda entry: slot_order(entry.name)):
            if (
                SLOT_NAME.fullmatch(entry.name)
                and entry.is_dir()
                and not entry.is_symlink()
                and (entry / "secret.json").is_file()
                and recorded_plugin(entry) == self.plugin_id
            ):
                names.append(entry.name)
        return names

    def has_claimable_slot(
        self, *, model: str | None = None, slots: Collection[str] | None = None
    ) -> bool:
        """Read-only admission hint for settled slots; acquisition remains authoritative.

        A slot with a Cooldown in force for a run of ``model`` is not claimable; with no
        model known, only a Cooldown that holds back every run counts. With ``slots``, only
        those slots count.
        """
        return bool(self.claimable_slots(model=model, slots=slots, limit=1))

    def claimable_slots(
        self,
        *,
        model: str | None = None,
        slots: Collection[str] | None = None,
        limit: int | None = None,
    ) -> list[str]:
        """The slots ``has_claimable_slot`` would find claimable, in slot order, at most
        ``limit``: a Launch Group is retried only once each member could take one of them."""
        found: list[str] = []
        for name in enrolled_slots(self.root, self.plugin_id):
            if limit is not None and len(found) >= limit:
                break
            if slots is not None and name not in slots:
                continue
            directory = self.root / name
            descriptor = None
            try:
                if held_until(directory, model=model) is not None or is_blocked(directory):
                    continue
                try:
                    descriptor = os.open(directory / "runner.lock", os.O_RDONLY | os.O_NOFOLLOW)
                except FileNotFoundError:
                    # A newly enrolled slot may never have been locked. Do not create its lock.
                    pass
                if descriptor is not None:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    if not os.path.samestat(
                        os.fstat(descriptor),
                        os.stat(directory / "runner.lock", follow_symlinks=False),
                    ):
                        continue
                # A run releasing the slot may have blocked it since the check above.
                if is_blocked(directory):
                    continue
                # Unlike acquire's artifact-specific recovery, a capacity probe cannot settle.
                journal = directory / "active.json"
                if journal.exists() or journal.is_symlink():
                    continue
                if stored_secret_plugin(directory) == self.plugin_id:
                    found.append(name)
            except (KarnError, OSError):
                continue
            finally:
                if descriptor is not None:
                    os.close(descriptor)
        return found

    def new_slot(self) -> LoginProfile:
        """Claim the lowest unused ``slot-N``; mkdir is the claim, so two enrollments never share."""
        with self._creating():
            for number in itertools.count(1):
                name = f"slot-{number}"
                try:
                    os.mkdir(self.root / name, 0o700)
                except FileExistsError:
                    continue
                return self._claim(name)
        raise AssertionError("unreachable")

    def named_slot(self, name: str) -> LoginProfile:
        """The named slot of this pool, created when it does not exist yet."""
        with self._creating():
            return self._claim(name)

    def discard_unenrolled(self, profile: LoginProfile) -> None:
        """Remove a slot this enrollment created, only if no login was stored in it.

        The check and the removal happen under the slot's own lock, so a concurrent
        enrollment of the same name either holds the slot (and it is kept) or finds it gone.
        """
        with self._creating(), contextlib.suppress(LoginInUseError), profile.exclusive():
            if not (profile.directory / "secret.json").exists():
                shutil.rmtree(profile.directory)

    def identity(self, name: str) -> str:
        """The slot's enrolment id, so a removal confirmed for it never takes a successor.

        Read under the pool's lock, so it is the id of the slot enrolled at that moment: no
        removal or new enrollment of the name can come between the check and the read.
        """
        with self._creating():
            return self._identity(name)

    def _identity(self, name: str) -> str:
        if name not in self.enrolled():
            raise KarnError("login_slot_not_enrolled")
        return enrolment_id(self.root / name)

    def remove(self, name: str, *, identity: str | None = None) -> None:
        """Delete an enrolled slot and its stored login, under the pool's and the slot's locks.

        A slot in use, or holding an interrupted run's login that is not yet settled, is
        refused: that run's recovery still needs it. With ``identity``, a slot removed and
        enrolled again under the same name since is refused rather than deleted. The slot
        is first renamed out of the pool in one step, so a run or enrollment opening it
        concurrently finds no slot rather than a half-deleted one.
        """
        with self._creating():
            if name not in self.enrolled():
                raise KarnError("login_slot_not_enrolled")
            profile = self.slot(name)
            with profile.exclusive():
                if identity is not None and self._identity(name) != identity:
                    raise KarnError("login_slot_replaced")
                for pending in (
                    profile.directory / "active.json",
                    profile.directory / "plugin" / "mounted.json",
                ):
                    if pending.exists() or pending.is_symlink():
                        raise KarnError("login_slot_pending")
                # A leading dot is never a slot name, so the moved directory is never enrolled.
                doomed = self.root / f".removing-{name}-{os.urandom(8).hex()}"
                os.rename(profile.directory, doomed)
            _fsync_directory(self.root)
        shutil.rmtree(doomed)

    def acquire(
        self,
        hold: contextlib.ExitStack,
        *,
        settle_artifact: str | None = None,
        poll_seconds: float = DEFAULT_POLL_SECONDS,
        on_wait: Callable[[str], None] | None = None,
        wait: bool = True,
        model: str | None = None,
        slots: Collection[str] | None = None,
    ) -> LoginProfile:
        """Lock a free slot into ``hold``, waiting while every usable slot is busy.

        A settled slot is preferred once its stored login is read, unchanged, and found to
        have this pool's plugin's shape; a damaged one is skipped instead of failing the run
        it would serve. A slot with a pending journal belongs to an interrupted run: it is
        taken only when no settled slot is free and the journal names ``settle_artifact``,
        the plugin artifact this run brings, so the host can preserve that run's native state
        and settle it as a login's next run always has. Its stored login is left for that
        plugin to judge. Any other pending slot waits for ``recover``. A slot with a Cooldown
        in force for a run of ``model`` counts as busy until it ends, and a slot under a Login
        Block until it is re-enrolled or unblocked, so a run waits for it rather than refusing. With no
        slot enrolled, or none usable and none busy, cooling down or blocked, waiting could
        never end, so those refuse instead.

        With ``slots``, only those slots are considered, so a Batch restricted to some slots
        waits for one of them rather than taking another. A named slot that is not enrolled
        is reported once and skipped; when none of them is enrolled, the run is refused.
        """
        report = on_wait or _announce
        announced, skipped = False, set()

        def skip(name: str, error: Exception) -> None:
            # One damaged slot must not stop the pool; the operator is told once.
            if name not in skipped:
                skipped.add(name)
                report(f"skipping login slot {self.plugin_id}/{name}: {error}")

        while True:
            names = self.enrolled()
            if slots is not None:
                # Checked on an empty pool too, so the refusal names the slots asked for.
                for name in slots:
                    if name not in names:
                        skip(name, KarnError("login_slot_not_enrolled"))
                names = [name for name in names if name in slots]
                if not names:
                    raise LoginPoolUnavailableError("login_slots_not_enrolled:" + self.plugin_id)
            elif not names:
                raise LoginPoolUnavailableError("login_pool_empty:" + self.plugin_id)
            busy = cooling = blocked = damaged_logins = 0
            # Every lock taken while choosing is released here unless handed to ``hold``.
            with contextlib.ExitStack() as candidates:
                settleable = None
                for name in names:
                    lock = contextlib.ExitStack()
                    try:
                        profile = self.slot(name)
                        if held_until(profile.directory, model=model) is not None:
                            cooling += 1
                            continue
                        # Checked before locking too, so polling never makes a sign-in
                        # of the blocked slot find it in use.
                        if is_blocked(profile.directory):
                            blocked += 1
                            continue
                        lock.enter_context(profile.exclusive())
                        # The run that held the slot until now may have blocked it, or
                        # set a Cooldown (a Usage Limit) just before releasing it.
                        if held_until(profile.directory, model=model) is not None:
                            lock.close()
                            cooling += 1
                            continue
                        if is_blocked(profile.directory):
                            lock.close()
                            blocked += 1
                            continue
                    except LoginInUseError:
                        busy += 1
                        continue
                    except (KarnError, OSError) as error:
                        skip(name, error)
                        continue
                    candidates.enter_context(lock)
                    try:
                        pending = profile.pending()
                    except KarnError as error:
                        skip(name, error)
                        continue
                    if pending is None:
                        try:
                            if stored_secret_plugin(profile.directory) != self.plugin_id:
                                raise KarnError("login_secret_belongs_to_other_plugin")
                        except KarnError as error:
                            damaged_logins += 1
                            skip(name, error)
                            continue
                        hold.enter_context(lock.pop_all())
                        return profile
                    if (
                        settleable is None
                        and settle_artifact is not None
                        and pending.get("plugin_artifact") == settle_artifact
                    ):
                        settleable = (profile, lock)
                if settleable is not None:
                    hold.enter_context(settleable[1].pop_all())
                    return settleable[0]
            if not busy and not cooling and not blocked:
                # Only a damaged login needs re-enrolling; anything else waits for recovery.
                reason = "unusable" if damaged_logins == len(names) else "pending"
                raise LoginPoolUnavailableError(f"login_pool_{reason}:{self.plugin_id}")
            if not wait:
                raise LoginPoolBusyError("login_pool_busy:" + self.plugin_id)
            if not announced:
                held = [
                    (count, what)
                    for count, what in (
                        (busy, "busy"),
                        (cooling, "cooling down"),
                        (blocked, "blocked until re-enrolled"),
                    )
                    if count
                ]
                if len(held) == 1:
                    ((count, what),) = held
                    text = f"all {count} usable {self.plugin_id} slots are {what}"
                else:
                    (count, what), *rest = held
                    text = f"{count} usable {self.plugin_id} slots are {what} and " + " and ".join(
                        f"{n} {w}" for n, w in rest
                    )
                report(f"waiting for a login slot: {text}")
                announced = True
            time.sleep(poll_seconds)


def adopt_legacy_login(state_root: Path, construct: str, plugin_id: str) -> str:
    """Move one per-construct login from before pools into its plugin's pool, by the operator.

    The login must be settled and its stored document must be the one ``plugin_id``'s store
    writes, so a login enrolled through another plugin can never join this pool. The move
    happens under the legacy profile's own lock, as one rename that never replaces a slot.
    Returns the slot's name as runs record it.
    """
    if plugin_id not in LOGIN_PLUGINS:
        raise KarnError("invalid_login_pool")
    if construct in LOGIN_PLUGINS or not SLOT_NAME.fullmatch(construct):
        raise KarnError("invalid_legacy_login")
    root = logins_root(state_root)
    legacy = root / construct
    if legacy.is_symlink() or not legacy.is_dir():
        raise KarnError("legacy_login_not_found")
    try:
        # No O_CREAT: a directory that was never locked was never an enrolled profile.
        descriptor = os.open(legacy / "runner.lock", os.O_RDWR | os.O_NOFOLLOW)
    except OSError:
        raise KarnError("legacy_login_not_found") from None
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise LoginInUseError("login_in_use") from None
        try:
            # Another adoption may have moved the directory between the open and the lock.
            locked = os.path.samestat(
                os.fstat(descriptor), os.stat(legacy / "runner.lock", follow_symlinks=False)
            )
        except OSError:
            locked = False
        if not locked:
            raise KarnError("legacy_login_not_found")
        if (legacy / "active.json").exists() or (legacy / "plugin" / "mounted.json").exists():
            raise KarnError("legacy_login_pending")
        try:
            owner = stored_secret_plugin(legacy)
        except KarnError as error:
            if str(error) == "login_secret_unrecognized":
                raise KarnError("legacy_login_unrecognized") from None
            raise KarnError("legacy_login_not_enrolled") from None
        if owner != plugin_id:
            raise KarnError("legacy_login_belongs_to_other_plugin")
        pool = LoginPool.of(state_root, plugin_id)
        target = pool.root / construct
        # The record goes in first, so a crash leaves a legacy login, never an unrecorded slot.
        write_private(legacy / SLOT_RECORD, canonical({"plugin_id": plugin_id}))
        write_enrolment_id(legacy)
        with pool._creating():
            # rename() would replace an empty directory, so the check and the move share a lock.
            if target.exists() or target.is_symlink():
                raise KarnError("login_slot_exists")
            os.rename(legacy, target)
        _fsync_directory(root)
        _fsync_directory(pool.root)
        return f"{plugin_id}/{construct}"
    finally:
        os.close(descriptor)
