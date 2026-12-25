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
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from .cooldowns import remove_usage_limit_holds
from .definition import KarnError, canonical, read_regular, strict_json
from .login import LOGIN_PLUGINS, write_private
from .login_pool import SECRET_FILE_LIMIT

ACCOUNT_FILE = "account.json"
KEY_FILE = ".account-key"
LOCK_FILE = ".account.lock"
LOCK_WAIT = 10.0
_DIGEST = re.compile(r"[0-9a-f]{64}")
_UNREADABLE = (KarnError, OSError, KeyError, TypeError, ValueError, RecursionError)


@dataclass(frozen=True)
class AccountMark:
    """The account a slot is signed in to, comparable only with other marks of this host."""

    account: str = field(repr=False)
    since: datetime
    """When the slot was first known to be on this account. What other slots of the account
    may use of this slot's readings and spend starts here: anything older may belong to an
    account the slot was signed in to before."""
    changed: bool = False
    """The slot was, or may have been, on another account before ``since``, so its own older
    readings and spend say nothing about this one either."""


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
    path = root / KEY_FILE
    if not path.exists():
        write_private(path, secrets.token_bytes(32))
    key = read_regular(path, limit=32)
    if len(key) != 32:
        raise KarnError("login_account_key_invalid")
    return key


def read_mark(directory: Path) -> AccountMark | None:
    """The slot's mark; None when its account cannot be told or was never looked at."""
    path = Path(directory) / ACCOUNT_FILE
    try:
        if not path.exists():
            return None
        document = strict_json(read_regular(path, limit=4096))
        account, changed = document["account"], document["changed"]
        since = datetime.fromisoformat(document["since"])
        if (
            document["format"] != 1
            or not _DIGEST.fullmatch(account)
            or not isinstance(changed, bool)
            or since.tzinfo is None
        ):
            return None
        return AccountMark(account, since, changed)
    except _UNREADABLE:
        return None


def _write(directory: Path, account: str | None, since: datetime, changed: bool) -> None:
    document = {
        "format": 1,
        "account": account,
        "since": since.isoformat(),
        "changed": changed,
    }
    write_private(directory / ACCOUNT_FILE, canonical(document))


def _mark(
    directory: Path,
    plugin_id: str,
    key: bytes,
    *,
    now: datetime,
    wait: float,
    signed_in: bool,
    fresh: bool,
) -> AccountMark | None:
    try:
        secret = strict_json(read_regular(directory / "secret.json", limit=SECRET_FILE_LIMIT))
    except KarnError:
        secret = None
    identity = _identity(plugin_id, secret)
    known, marked = read_mark(directory), (directory / ACCOUNT_FILE).exists()
    if identity is None:
        if known is None or not signed_in:
            # Only a sign-in changes a slot's account, so a run that left its login without
            # the ids has not.
            return known
        # Kept without its account, so the next one told still counts as a change.
        _write(directory, None, now.astimezone(UTC), True)
        return None
    # JSON keeps the parts apart, so no two identities share one message.
    message = json.dumps([plugin_id, *identity]).encode()
    account = hmac.new(key, message, hashlib.sha256).hexdigest()
    if known is not None and known.account == account:
        return known
    mark = AccountMark(account, now.astimezone(UTC), marked or fresh)
    _write(directory, mark.account, mark.since, mark.changed)
    if known is not None:
        # They rest on the account the slot has left.
        with contextlib.suppress(KarnError, OSError):
            remove_usage_limit_holds(directory, now=now, wait=wait)
    return mark


def mark_accounts(
    pool: Path,
    plugin_id: str,
    slots: list[str],
    *,
    now: datetime,
    wait: float = LOCK_WAIT,
    signed_in: bool = False,
    fresh: bool = False,
) -> dict[str, AccountMark]:
    """Bring the marks of a pool's ``slots`` up to date with their stored logins, and return
    those that have one. ``pool`` is ``<state-root>/logins/<plugin-id>``. ``signed_in`` slots
    have just been signed in, ``fresh`` ones for the first time: any record under their name
    is of a slot removed before."""
    if plugin_id not in LOGIN_PLUGINS or not slots:
        return {}
    root = Path(pool).parent
    marks = {}
    with _locked(root, wait):
        key = _key(root)
        for slot in slots:
            with contextlib.suppress(OSError):  # one slot removed meanwhile leaves the others
                mark = _mark(
                    Path(pool) / slot,
                    plugin_id,
                    key,
                    now=now,
                    wait=wait,
                    signed_in=signed_in,
                    fresh=fresh,
                )
                if mark is not None:
                    marks[slot] = mark
    return marks


def mark_quietly(directory: Path, plugin_id: str, **sign_in: bool) -> None:
    """Mark one slot around its sign-in, so a change of account counts from then. A failure
    leaves it to the next Usage Limit check; it never fails the sign-in."""
    directory = Path(directory)
    if directory.parent.name != plugin_id:
        return
    with contextlib.suppress(Exception):
        now = datetime.now(UTC)
        mark_accounts(directory.parent, plugin_id, [directory.name], now=now, **sign_in)
