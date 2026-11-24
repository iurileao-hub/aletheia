"""From a contradiction to a corrected memory line.

Default: PROPOSE. The report shows the line as it is, the evidence, and the line as it
should read. A human (or the agent's session) applies it.

Opt-in (``[fix] auto = true`` or ``--apply``): Aletheia rewrites the line itself and
MARKS it, so the correction is visible and attributable in the memory file:

    The API is not on Fly anymore. <!-- aletheia 2026-11-26: was "…"; GET /v1/apps/shop-api → 404 -->

Applying is compare-and-swap: the line must still be exactly what was read when the
proposal was made. If the file moved, the proposal is refused, never forced. Other
refusals: a path outside the memory directory, a line inside the frontmatter (a marker
there would break the YAML other tools parse), a rewrite that spans lines. The previous
file is kept byte-for-byte under .aletheia/history/ and the write is atomic.

Only the model's rewrite becomes a proposal. Without one there is nothing to propose:
appending "(contradicted)" to a false sentence would keep the sentence false and stack a
new marker on every run.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path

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


@dataclass
class Proposal:
    id: str              # = finding / claim id of the first claim on the line
    source: str
    line: int
    old: str
    new: str             # the corrected line, without the marker
    evidence: str

    def marked(self, day: str) -> str:
        def safe(t: str) -> str:
            return re.sub(r"-{2,}", "—", t.strip()).replace(">", "›")
        old = safe(self.old)
        if len(old) > 120:
            old = old[:117] + "…"
        return f'{self.new} <!-- aletheia {day}: was "{old}"; {safe(self.evidence)} -->'


def propose(contradictions: list[tuple[dict, dict]], runner=None) -> list[Proposal]:
    """contradictions = [(claim, verdict)] → one proposal per contradicted memory line,
    worded by the model. No runner, or no usable rewrite → no proposal for that line."""
    by_line: dict[tuple[str, int], list[tuple[dict, dict]]] = {}
    for c, v in contradictions:
        if not c.get("quote") or not c.get("line"):
            continue   # e.g. a pinned claim with no memory line behind it
        by_line.setdefault((c["source"], c["line"]), []).append((c, v))
    if not runner or not by_line:
        return []
    items = "\n".join(
        json.dumps({"id": group[0][0]["id"], "line": group[0][0]["quote"],
                    "observed": [v["observed"] for _, v in group]}, ensure_ascii=False)
        for group in by_line.values())
    got = runner(REWRITE_PROMPT.format(items=items), REWRITE_SCHEMA).get("rewrites", [])
    rewrites = {r.get("id"): r.get("new_line") for r in got if isinstance(r, dict)}
    out = []
    for (source, line), group in by_line.items():
        c0 = group[0][0]
        new = rewrites.get(c0["id"])
        if not isinstance(new, str) or not new.strip() or "\n" in new or "\r" in new:
            continue
        evidence = ", ".join(e for _, v in group for e in v["evidence"])
        out.append(Proposal(c0["id"], source, line, c0["quote"], new.rstrip(), evidence))
    return out


class Refused(Exception):
    pass


def _frontmatter_lines(lines: list[str]) -> int:
    """Number of leading lines that belong to the frontmatter block (0 if none)."""
    if not lines or lines[0].rstrip("\r\n") != "---":
        return 0
    for k in range(1, len(lines)):
        if lines[k].rstrip("\r\n") == "---":
            return k + 1
    return 0


def apply(memory: Path, history: Path, p: Proposal, day: str | None = None) -> None:
    day = day or datetime.now().strftime("%Y-%m-%d")
    mem = memory.resolve()
    f = (memory / p.source).resolve()
    if f.parent != mem or f.suffix != ".md" or not f.is_file():
        raise Refused(f"{p.source}: not a memory file in {memory}")
    if "\n" in p.new or "\r" in p.new:
        raise Refused(f"{p.source}:{p.line} rewrite spans several lines")
    raw = f.read_bytes()
    lines = raw.decode("utf-8").splitlines(keepends=True)
    body = [ln.rstrip("\r\n") for ln in lines]
    i = p.line - 1
    if not (0 <= i < len(body)) or body[i] != p.old:
        hits = [k for k, ln in enumerate(body) if ln == p.old]
        if len(hits) != 1:
            raise Refused(f"{p.source}:{p.line} no longer reads as proposed; re-run the scan")
        i = hits[0]
    if i < _frontmatter_lines(lines):
        raise Refused(f"{p.source}:{i + 1} is in the frontmatter; fix it by hand")
    ending = lines[i][len(body[i]):]          # keep this line's own ending (LF, CRLF or none)
    lines[i] = p.marked(day) + ending
    history.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    _write_new(history / f"{f.name}.{stamp}", raw, 0o600)
    # Temp file created exclusively with an unpredictable name: a symlink planted in the
    # memory dir cannot redirect the write. Mode set on the descriptor, not the path.
    fd, tmp = tempfile.mkstemp(dir=f.parent, prefix=f".{f.name}.", suffix=".aletheia-tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            os.fchmod(fh.fileno(), f.stat().st_mode & 0o777)
            fh.write("".join(lines).encode("utf-8"))
        os.replace(tmp, f)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _write_new(path: Path, data: bytes, mode: int) -> None:
    """Create-only write that never follows a symlink and never overwrites."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), mode)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)


def save(path: Path, proposals: list[Proposal]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps([asdict(p) for p in proposals], indent=1, ensure_ascii=False))


def load(path: Path) -> list[Proposal]:
    return [Proposal(**d) for d in json.loads(path.read_text())] if path.exists() else []
