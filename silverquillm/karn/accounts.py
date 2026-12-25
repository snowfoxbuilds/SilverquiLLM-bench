"""Which Login Profiles of one Login Pool are signed in to the same subscription account.

A provider meters the account, not the login, so every slot signed in to it spends one weekly
allowance. The account is told from the stored login and kept beside it only as a keyed digest
(``account.json``), under a random key of this host: two slots can be compared, and nothing
says which account it is. Neither the digest nor the ids it is made from are ever printed or
recorded. A login whose account cannot be told has no mark and shares with no other slot.
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import fcntl
import hashlib
import hmac
import json
import os
import re
import secrets
import time
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path

from .cooldowns import remove_usage_limit_holds
from .definition import KarnError, canonical, read_regular, strict_json
from .login import LOGIN_PLUGINS, write_private
from .login_pool import SECRET_FILE_LIMIT

ACCOUNT_FILE = "account.json"
KEY_FILE = ".account-key"
LOCK_FILE = ".account.lock"
SIGN_IN_FILE = "account-sign-in"
KEY_BYTES = 32
LOCK_WAIT = 10.0
_DIGEST = re.compile(r"[0-9a-f]{64}")
_UNREADABLE = (KarnError, OSError, KeyError, TypeError, ValueError, RecursionError)


@dataclass(frozen=True)
class AccountMark:
    """The account a slot is signed in to, comparable only with other marks of this host."""

    account: str | None = field(repr=False)
    """None after a sign-in to an account that cannot be told."""
    since: datetime
    """When the slot was first known to be on this account. What other slots of the account
    may use of this slot's readings and spend starts here: anything older may belong to an
    account the slot was signed in to before."""
    own_since: datetime | None = None
    """When a sign-in last changed the slot's account, None when none is known to have. Its
    own readings and spend from before say nothing about this account either."""
    key: str = field(default="", repr=False)
    """Which of this host's keys made ``account``: marks of two keys cannot be compared."""


def _claims(token: object) -> dict:
    """A JWT's payload, unverified: it is only compared with those of this host's own logins."""
    payload = token.split(".")[1]
    claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    return claims if isinstance(claims, dict) else {}


def _identity(plugin_id: str, secret: object) -> tuple[str, str] | None:
    """The account ids in a stored login: the workspace or organization and the user in it.

    Both are needed, since members of one organization each have an allowance of their own.
    """
    try:
        files = strict_json(secret.encode())["files"]
        if plugin_id == "karn-codex-login":
            tokens = strict_json(files["auth.json"].encode())["tokens"]
            claims = _claims(tokens["id_token"])["https://api.openai.com/auth"]
            user = claims.get("chatgpt_user_id") or claims["user_id"]
            found = claims["chatgpt_account_id"], user
        elif plugin_id == "karn-claude-login":
            account = strict_json(files[".claude.json"].encode())["oauthAccount"]
            found = account["organizationUuid"], account["accountUuid"]
        else:
            return None
    except (*_UNREADABLE, AttributeError, IndexError, binascii.Error):
        return None
    return found if all(isinstance(part, str) and part.strip() for part in found) else None


@contextlib.contextmanager
def _locked(root: Path, wait: float) -> Iterator[None]:
    """One writer of marks at a time, so a mark made from a login just replaced is never
    written over the new login's."""
    descriptor = os.open(root / LOCK_FILE, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        deadline = time.monotonic() + wait
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise KarnError("login_accounts_busy") from None
                time.sleep(0.05)
        yield
    finally:
        os.close(descriptor)


def _key(root: Path) -> bytes:
    """This host's key, made anew when it is gone or damaged: that costs only the comparison
    with marks of the old one, which the next look at the pool's slots replaces."""
    path = root / KEY_FILE
    with contextlib.suppress(KarnError):
        key = read_regular(path, limit=KEY_BYTES)
        if len(key) == KEY_BYTES:
            return key
    key = secrets.token_bytes(KEY_BYTES)
    write_private(path, key)
    return key


def _moment(value: object) -> datetime:
    moment = datetime.fromisoformat(value)
    if moment.tzinfo is None:
        raise ValueError("naive time")
    return moment.astimezone(UTC)


def read_state(directory: Path) -> AccountMark | None:
    """What the slot was last found signed in to, even an account that cannot be told; None
    when it was never looked at."""
    path = Path(directory) / ACCOUNT_FILE
    try:
        if not path.exists():
            return None
        document = strict_json(read_regular(path, limit=4096))
        account, key, own_since = document["account"], document["key"], document["own_since"]
        if document["format"] != 1 or not isinstance(key, str):
            return None
        if account is not None and not _DIGEST.fullmatch(account):
            return None
        return AccountMark(
            account,
            _moment(document["since"]),
            None if own_since is None else _moment(own_since),
            key,
        )
    except _UNREADABLE:
        return None


def _store(directory: Path, stored: AccountMark) -> None:
    document = {
        "format": 1,
        "account": stored.account,
        "since": stored.since.isoformat(),
        "own_since": stored.own_since and stored.own_since.isoformat(),
        "key": stored.key,
    }
    write_private(directory / ACCOUNT_FILE, canonical(document))


def read_mark(directory: Path) -> AccountMark | None:
    """The slot's mark; None when its account cannot be told or was never looked at."""
    state = read_state(directory)
    return state if state is not None and state.account is not None else None


def still_signed_in(directory: Path, before: AccountMark | None) -> bool:
    """Whether no sign-in has changed the slot's account since its state was ``before``."""
    now = read_state(directory)
    if (now and now.own_since) != (before and before.own_since):
        return False
    if now is None or before is None or before.account is None:
        return True
    # After a new key only the missing sign-in tells that the account is the same.
    return now.account == before.account or now.key != before.key


def _mark(
    directory: Path, plugin_id: str, key: bytes, *, now: datetime, wait: float
) -> AccountMark | None:
    try:
        secret = strict_json(read_regular(directory / "secret.json", limit=SECRET_FILE_LIMIT))
    except KarnError:
        secret = None
    identity = _identity(plugin_id, secret)
    known, now = read_state(directory), now.astimezone(UTC)
    # Only a sign-in changes a slot's account. Without one, a new digest is a new key, or an
    # id that a refreshed token spells differently, and ids that are gone are the login's.
    signed_in = (directory / SIGN_IN_FILE).exists()
    name = _key_name(key)
    if identity is None:
        if known is None or not signed_in:
            return read_mark(directory)
        if known.account is not None:
            _store(directory, AccountMark(None, now, now, name))
        return None
    # JSON keeps the parts apart, so no two identities share one message.
    message = json.dumps([plugin_id, *identity]).encode()
    account = hmac.new(key, message, hashlib.sha256).hexdigest()
    if known is not None and (known.account, known.key) == (account, name):
        return read_mark(directory)
    changed = signed_in and (known is not None or _first_sign_in(directory))
    if changed:
        stored = AccountMark(account, now, now, name)
    elif known is not None and known.account is not None and known.key != name:
        stored = replace(known, account=account, key=name)
    else:
        stored = AccountMark(account, now, known.own_since if known is not None else None, name)
    _store(directory, stored)
    if changed and known is not None:
        # They rest on the account the slot has left. Whoever writes one looks at the mark
        # under the schedule's lock, so none can follow this for that account.
        with contextlib.suppress(KarnError, OSError):
            remove_usage_limit_holds(directory, now=now, wait=wait)
    return read_mark(directory)


def _key_name(key: bytes) -> str:
    return hmac.new(key, b"name", hashlib.sha256).hexdigest()[:16]


def _first_sign_in(directory: Path) -> bool:
    try:
        return read_regular(directory / SIGN_IN_FILE, limit=16) == b"first"
    except KarnError:
        return False


def mark_accounts(
    pool: Path, plugin_id: str, slots: list[str], *, now: datetime, wait: float = LOCK_WAIT
) -> dict[str, AccountMark]:
    """Bring the marks of a pool's ``slots`` up to date with their stored logins, and return
    those that have one. ``pool`` is ``<state-root>/logins/<plugin-id>``."""
    if plugin_id not in LOGIN_PLUGINS or not slots:
        return {}
    root = Path(pool).parent
    marks = {}
    with _locked(root, wait):
        key = _key(root)
        for slot in slots:
            with contextlib.suppress(OSError):  # one slot removed meanwhile leaves the others
                mark = _mark(Path(pool) / slot, plugin_id, key, now=now, wait=wait)
                if mark is not None:
                    marks[slot] = mark
    return marks


@contextlib.contextmanager
def signing_in(directory: Path, plugin_id: str) -> Iterator[None]:
    """Mark one slot around its sign-in, so a change of account counts from then.

    A small file says that a sign-in ran until its login has been looked at, so a look that
    fails here is made up for by the next Usage Limit check. No failure fails the sign-in.
    """
    directory = Path(directory)
    if directory.parent.name != plugin_id:
        yield
        return

    def look() -> None:
        mark_accounts(directory.parent, plugin_id, [directory.name], now=datetime.now(UTC))

    first = not (directory / "secret.json").exists()
    if not first:
        with contextlib.suppress(Exception):
            look()
    with contextlib.suppress(Exception):
        write_private(directory / SIGN_IN_FILE, b"first" if first else b"again")
    try:
        yield
    finally:
        with contextlib.suppress(Exception):
            look()
            (directory / SIGN_IN_FILE).unlink(missing_ok=True)
