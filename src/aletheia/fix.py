"""From a contradiction to a corrected memory line.

Default: PROPOSE. The report shows the line as it is, the evidence, and the line as it
should read. A human (or the agent's session) applies it.

Opt-in (``[fix] auto = true`` or ``--apply``): Aletheia rewrites the line itself and
MARKS it, so the correction is visible and attributable in the memory file:

    The API is not on Fly anymore. <!-- aletheia 2026-11-26: was "…"; GET /v1/apps/shop-api → 404 -->

Applying is compare-and-swap: the line must still be exactly what was read when the
proposal was made. If the file moved, the proposal is refused, never forced. Other
refusals: a path outside the memory directory, a line inside the frontmatter (a marker
there would break the YAML other tools parse), a rewrite that is not exactly one line, that
repeats the line, that no longer names the claim's subject, or that grows too much. The
model only proposes wording; these rules decide. The previous
file is kept byte-for-byte under .aletheia/history/ and the write is atomic.

Only the model's rewrite becomes a proposal. Without one there is nothing to propose:
appending "(contradicted)" to a false sentence would keep the sentence false and stack a
new marker on every run.
"""

from __future__ import annotations

import json
import os
import re
import stat
import tempfile
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path

from .memory import norm, target_in, visible
from .safefs import read_text, write_atomic

REWRITE_SCHEMA = {
    "type": "object",
    "properties": {"rewrites": {"type": "array", "items": {
        "type": "object",
        "properties": {"id": {"type": "string"}, "new_line": {"type": "string"}},
        "required": ["id", "new_line"]}}},
    "required": ["rewrites"],
}

REWRITE_PROMPT = """Each item below is one line from an agent's memory file that an API check showed to be
false, with what the API actually observed. Rewrite each line so it states the observed
reality. Keep the language, tone, Markdown and everything in the line that is still true;
change as little as possible. One line in, one line out. Do not add dates or commentary
(a marker is added separately).

{items}

Return {{"rewrites": [{{"id": ..., "new_line": ...}}]}}, one per item."""


MAX_GROWTH = 200          # a rewrite may add at most this many characters to the line


@dataclass
class Proposal:
    id: str              # = finding / claim id of the first claim on the line
    source: str
    line: int
    old: str             # the line as read (Aletheia's markers hidden, stripped)
    new: str             # the corrected line, without the marker
    evidence: str
    target: str = ""     # the subject the rewrite must still name

    def marked(self, day: str) -> str:
        old = _safe(self.old)
        if len(old) > 120:
            old = old[:117] + "…"
        return f'{self.new} <!-- aletheia {day}: was "{old}"; {_safe(self.evidence)} -->'


def _safe(t: str) -> str:
    """Text that can sit inside an HTML comment on one line: no "--", no ">", no
    line breaks or control characters (which would add lines the next read sees)."""
    t = "".join(ch if ch.isprintable() else " " for ch in t)
    return re.sub(r"-{2,}", "—", " ".join(t.split())).replace(">", "›")


def acceptable(old: str, new: object, target: str) -> str:
    """Why a rewrite is not usable, or "" if it is. Every rule is deterministic: the
    rewrite comes from a model, and the model only proposes wording."""
    if not isinstance(new, str) or not new.strip():
        return "empty rewrite"
    if len(new.splitlines()) != 1 or any(not ch.isprintable() for ch in new):
        return "rewrite is not exactly one printable line"
    if norm(new) == norm(old):
        return "rewrite repeats the line it should correct"
    if "<!--" in new or "-->" in new:
        return "rewrite contains an HTML comment"
    if len(new) > len(old) + MAX_GROWTH:
        return "rewrite is much longer than the line"
    if target and not target_in(new, "github" if "/" in target else "", target):
        return f'rewrite no longer names "{target}"'
    return ""


def propose(contradictions: list[tuple[dict, dict]], runner=None) -> tuple[list[Proposal], list[str]]:
    """contradictions = [(claim, verdict)] → one proposal per contradicted memory line,
    worded by the model, plus the reasons rewrites were dropped. No runner, or no usable
    rewrite → no proposal for that line."""
    by_line: dict[tuple[str, int], list[tuple[dict, dict]]] = {}
    for c, v in contradictions:
        if not c.get("quote") or not c.get("line"):
            continue   # e.g. a pinned claim with no memory line behind it
        by_line.setdefault((c["source"], c["line"]), []).append((c, v))
    if not runner or not by_line:
        return [], []
    items = "\n".join(
        json.dumps({"id": group[0][0]["id"], "line": group[0][0]["quote"],
                    "observed": [v["observed"] for _, v in group]}, ensure_ascii=False)
        for group in by_line.values())
    got = runner(REWRITE_PROMPT.format(items=items), REWRITE_SCHEMA).get("rewrites", [])
    rewrites = {r.get("id"): r.get("new_line") for r in got if isinstance(r, dict)}
    out, dropped = [], []
    for (source, line), group in by_line.items():
        c0 = group[0][0]
        new = rewrites.get(c0["id"])
        why = acceptable(c0["quote"], new, c0.get("target", ""))
        if why:
            if new is not None:
                dropped.append(f"{source}:{line}: {why}")
            continue
        evidence = ", ".join(dict.fromkeys(e for _, v in group for e in v["evidence"]))   # once each
        out.append(Proposal(c0["id"], source, line, c0["quote"], new.strip(), evidence, c0.get("target", "")))
    return out, dropped


class Refused(Exception):
    pass


def _frontmatter_lines(lines: list[str]) -> int:
    """Number of leading lines that belong to the frontmatter block (0 if none). A file
    that opens a frontmatter block and never closes it is protected whole: there is no
    safe place to write."""
    def fence(s: str) -> bool:
        return s.lstrip("\ufeff").strip() == "---"
    if not lines or not fence(lines[0]):
        return 0
    for k in range(1, len(lines)):
        if fence(lines[k]):
            return k + 1
    return len(lines)


def _read_nofollow(f: Path) -> bytes:
    fd = os.open(f, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise Refused(f"{f.name}: not a regular file")
        chunks = []
        while True:
            b = os.read(fd, 65536)
            if not b:
                return b"".join(chunks)
            chunks.append(b)
    finally:
        os.close(fd)


def apply(memory: Path, history: Path, p: Proposal, day: str | None = None) -> int:
    """Write the fix; returns the 1-based line it was written on (the line may have moved)."""
    day = day or datetime.now().strftime("%Y-%m-%d")
    mem = memory.resolve()
    f = (memory / str(p.source)).resolve()           # "../x.md", "/etc/x.md", "sub/x.md": parent check
    if f.parent != mem or f.suffix != ".md" or not f.is_file() or (memory / p.source).is_symlink():
        raise Refused(f"{p.source}: not a memory file in {memory}")
    why = acceptable(p.old, p.new, p.target)
    if why:
        raise Refused(f"{p.source}:{p.line} {why}")
    raw = _read_nofollow(f)
    lines = raw.decode("utf-8").splitlines(keepends=True)
    body = [ln.rstrip("\r\n") for ln in lines]
    shown = [visible(ln) for ln in body]
    i = p.line - 1
    if not (0 <= i < len(body)) or norm(shown[i]) != norm(p.old):
        hits = [k for k, ln in enumerate(shown) if norm(ln) == norm(p.old)]
        if len(hits) != 1:
            raise Refused(f"{p.source}:{p.line} no longer reads as proposed; re-run the scan")
        i = hits[0]
    if i < _frontmatter_lines(lines):
        raise Refused(f"{p.source}:{i + 1} is in the frontmatter; fix it by hand")
    lead = body[i][:len(body[i]) - len(body[i].lstrip())]
    ending = lines[i][len(body[i]):]          # keep this line's own ending (LF, CRLF or none)
    lines[i] = lead + p.marked(day) + ending
    history.mkdir(mode=0o700, parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    _write_new(history / f"{f.name}.{stamp}", raw, 0o600)
    # Temp file created exclusively with an unpredictable name: a symlink planted in the
    # memory dir cannot redirect the write. Mode set on the descriptor, not the path.
    fd, tmp = tempfile.mkstemp(dir=f.parent, prefix=f".{f.name}.", suffix=".aletheia-tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            os.fchmod(fh.fileno(), f.stat().st_mode & 0o777)
            fh.write("".join(lines).encode("utf-8"))
        # Compare-and-swap, as close to the swap as the filesystem allows: if anyone
        # wrote the file since it was read, their write wins and this one is refused.
        if _read_nofollow(f) != raw:
            raise Refused(f"{p.source}: changed while the fix was prepared; re-run the scan")
        os.replace(tmp, f)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return i + 1


def _write_new(path: Path, data: bytes, mode: int) -> None:
    """Create-only write that never follows a symlink and never overwrites."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), mode)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)


def save(path: Path, proposals: list[Proposal]) -> None:
    write_atomic(path, json.dumps([asdict(p) for p in proposals], indent=1, ensure_ascii=False).encode())


def load(path: Path) -> list[Proposal]:
    """Saved proposals are state on disk, not authority: each must be well formed, and
    `aletheia apply` re-checks the claim against the API before writing anything."""
    text = read_text(path)
    if text is None:
        return []
    raw = json.loads(text)
    fields = {"id": str, "source": str, "line": int, "old": str, "new": str, "evidence": str, "target": str}
    if not isinstance(raw, list):
        raise ValueError(f"{path}: not a list of proposals")
    out = []
    for d in raw:
        if (not isinstance(d, dict) or set(d) - set(fields)
                or any(not isinstance(d.get(k), t) or (t is int and isinstance(d.get(k), bool))
                       for k, t in fields.items() if k != "target")
                or not isinstance(d.get("target", ""), str)):
            raise ValueError(f"{path}: malformed proposal {str(d)[:80]!r}")
        out.append(Proposal(**d))
    return out
