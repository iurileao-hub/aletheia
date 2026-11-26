"""Reading memory files: the one place Aletheia opens them, and the one line definition.

Memory is untrusted text. A file is read once, as a byte snapshot, and that snapshot is
used for everything that follows: the content hash, the numbered view the model reads,
and the grounding of what the model answers. So a file that changes mid-run cannot pair
one version's claims with another version's hash.

- Files are opened relative to the memory directory, never through a symlink, and only
  if they are regular files of bounded size: a planted ``notes.md -> ~/.ssh/id_rsa``
  is skipped and reported, never sent to a model.
- A "line" is what ``str.splitlines()`` says it is, here and in ``fix.py``.
- Aletheia's own markers (``<!-- aletheia ... -->``) are hidden from the model and from
  matching: a marker quotes the false sentence it replaced, and must not be read back
  as a claim.
"""

from __future__ import annotations

import errno
import os
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path

MAX_FILE_BYTES = 1_000_000
MARKER = re.compile(r"\s*<!-- aletheia \d{4}-\d{2}-\d{2}:.*?-->")


def visible(line: str) -> str:
    """A line as the model and the matcher see it: Aletheia's markers removed."""
    return MARKER.sub("", line).rstrip()


def norm(text: str) -> str:
    return " ".join(text.split())


@dataclass
class Snapshot:
    name: str
    data: bytes
    lines: list[str] = field(default_factory=list)     # visible() lines, 1-based via index + 1

    @classmethod
    def of(cls, name: str, data: bytes) -> "Snapshot":
        return cls(name, data, [visible(ln) for ln in data.decode("utf-8", "replace").splitlines()])

    def numbered(self) -> str:
        return f"===== {self.name} =====\n" + "\n".join(f"{i}: {ln}" for i, ln in enumerate(self.lines, 1))

    def ground(self, line: int, quote: str) -> int | None:
        """The 1-based line a quote really is, or None. The model's line number is a hint;
        the file is the authority. A quote that is a fragment of exactly one line (a model
        that dropped the leading "- ") grounds to that line."""
        q = norm(quote)
        if not q:
            return None
        if 1 <= line <= len(self.lines) and norm(self.lines[line - 1]) == q:
            return line
        exact = [i for i, ln in enumerate(self.lines, 1) if norm(ln) == q]
        if len(exact) == 1:
            return exact[0]
        # Several identical lines are ambiguous: the fragment search below finds them all
        # too, so it returns None for them.
        if len(q) >= 12:
            part = [i for i, ln in enumerate(self.lines, 1) if q in norm(ln)]
            if len(part) == 1:
                return part[0]
        return None


@dataclass
class Reading:
    snapshots: list[Snapshot]
    skipped: list[str]                                   # "name: why", shown in the report


def read_dir(memory: Path) -> Reading:
    snaps, skipped = [], []
    dfd = os.open(memory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for name in sorted(os.listdir(dfd)):
            if not name.endswith(".md") or name.startswith("."):
                continue
            try:
                fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dfd)
            except OSError as e:                         # ELOOP: a symlink; anything else: unreadable
                skipped.append(f"{name}: not read ({'symlink' if e.errno == errno.ELOOP else e.strerror})")
                continue
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode):
                    skipped.append(f"{name}: not a regular file")
                    continue
                if st.st_size > MAX_FILE_BYTES:
                    skipped.append(f"{name}: larger than {MAX_FILE_BYTES} bytes")
                    continue
                data = b""
                while len(data) <= MAX_FILE_BYTES:
                    chunk = os.read(fd, 65536)
                    if not chunk:
                        break
                    data += chunk
                if len(data) > MAX_FILE_BYTES:
                    skipped.append(f"{name}: grew past {MAX_FILE_BYTES} bytes while read")
                    continue
                snaps.append(Snapshot.of(name, data))
            finally:
                os.close(fd)
    finally:
        os.close(dfd)
    return Reading(snaps, skipped)


def _token(name: str) -> re.Pattern:
    """A name as a whole token: "crumb" is not found inside "crumb-prod" or "mycrumb"."""
    return re.compile(r"(?<![A-Za-z0-9_.-])" + re.escape(name) + r"(?![A-Za-z0-9_-])", re.I)


def target_in(line: str, provider: str, target: str) -> bool:
    """The claim's subject must be written on its line, as a whole name: the deterministic
    half of "did the model read this, or invent it?"."""
    if provider == "github":
        owner, _, name = target.partition("/")
        return bool(name) and bool(_token(name).search(line))
    return bool(target) and bool(_token(target).search(line) or _token(target.replace("-", " ")).search(line))
