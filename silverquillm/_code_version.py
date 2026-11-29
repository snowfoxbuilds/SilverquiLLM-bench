"""A digest of the code this process runs, taken before any of it is imported.

The Monitor Cache stamps what it derived with this digest (RUN-MONITORING.md, Monitor Cache).
It is taken first thing when the package is imported, so a checkout update while this
process imports its modules can never stamp results derived by the old code with the new
code's digest.
"""

from __future__ import annotations

import hashlib
import os
import stat
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parent


def package_digest(root: Path = PACKAGE_ROOT) -> str:
    """Every file of the package: sources, schemas and package data. A file that cannot be
    read counts by its path and the error, so the digest is always defined."""
    digest = hashlib.sha256()
    for directory, subdirectories, names in os.walk(root, followlinks=False):
        subdirectories[:] = sorted(d for d in subdirectories if d != "__pycache__")
        for name in sorted(names):
            if name.endswith((".pyc", ".pyo")):
                continue
            path = Path(directory) / name
            digest.update(str(path.relative_to(root)).encode() + b"\0")
            try:
                info = os.lstat(path)
                if stat.S_ISLNK(info.st_mode):
                    content = b"link:" + os.readlink(path).encode()
                elif stat.S_ISREG(info.st_mode):
                    content = path.read_bytes()
                else:
                    content = b"special"
            except OSError as error:
                content = b"unreadable:" + type(error).__name__.encode()
            digest.update(hashlib.sha256(content).digest())
    return digest.hexdigest()


AT_IMPORT = package_digest()
