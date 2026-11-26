"""State files (.aletheia/) written without following planted links.

Snapshots (cache, proposals, last run) are replaced atomically from a temp file created
exclusively in the same directory: a symlink planted at the target name is replaced,
never written through. Appends (the ledger, claims.toml) open with O_NOFOLLOW and must
land on a regular file. State is private to the user (dir 0700, files 0600): it holds
quotes from memory and infrastructure names.
"""

from __future__ import annotations

import os
import stat
import tempfile
from pathlib import Path

MAX_STATE_BYTES = 20_000_000


def ensure_dir(path: Path) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)


def write_atomic(path: Path, data: bytes, mode: int = 0o600) -> None:
    ensure_dir(path.parent)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            os.fchmod(fh.fileno(), mode)
            fh.write(data)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def append_line(path: Path, line: str, mode: int = 0o600) -> None:
    ensure_dir(path.parent)
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, mode)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"{path}: not a regular file")
        os.write(fd, line.encode("utf-8"))
    finally:
        os.close(fd)


def read_text(path: Path, limit: int = MAX_STATE_BYTES) -> str | None:
    """A state file's text, or None if absent. Never through a symlink; bounded."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"{path}: not a regular file")
        data = b""
        while len(data) <= limit:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            data += chunk
        if len(data) > limit:
            raise OSError(f"{path}: larger than {limit} bytes")
        return data.decode("utf-8")
    finally:
        os.close(fd)
