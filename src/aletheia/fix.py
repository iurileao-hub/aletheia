"""From a contradiction to a corrected memory line.

Default: PROPOSE. The report shows the line as it is, the evidence, and the line as it
should read. A human (or the agent's session) applies it.

Opt-in (``[fix] auto = true`` or ``--apply``): Aletheia rewrites the line itself and
MARKS it, so the correction is visible and attributable in the memory file:

    The API is on Fly (app `shop-api`)... <!-- aletheia 2026-11-26: was "…"; GET /v1/apps/shop-api → 404 -->

Applying is compare-and-swap: the line must still be exactly what was read when the
proposal was made. If the file moved, the proposal is refused, never forced. The
previous file is kept under .aletheia/history/.
"""

from __future__ import annotations

import json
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
change as little as possible. Do not add dates or commentary (a marker is added separately).

{items}

Return {{"rewrites": [{{"id": ..., "new_line": ...}}]}}, one per item."""


@dataclass
class Proposal:
    id: str              # = finding / claim id
    source: str
    line: int
    old: str
    new: str             # the corrected line, without the marker
    evidence: str

    def marked(self, day: str) -> str:
        old = self.old.strip().replace("--", "—")
        if len(old) > 120:
            old = old[:117] + "…"
        return f'{self.new} <!-- aletheia {day}: was "{old}"; {self.evidence} -->'


def propose(contradictions: list[tuple[dict, dict]], runner=None) -> list[Proposal]:
    """contradictions = [(claim, verdict)]. With a runner, the model rewrites the lines;
    without one, the proposal states the observation after the old line."""
    by_line: dict[tuple[str, int], list[tuple[dict, dict]]] = {}
    for c, v in contradictions:
        if c.get("origin") == "pinned" or not c.get("quote"):
            continue   # a pinned claim has no memory line to rewrite
        by_line.setdefault((c["source"], c["line"]), []).append((c, v))
    rewrites: dict[str, str] = {}
    if runner and by_line:
        items = "\n".join(
            json.dumps({"id": group[0][0]["id"], "line": group[0][0]["quote"],
                        "observed": [v["observed"] for _, v in group]}, ensure_ascii=False)
            for group in by_line.values())
        got = runner(REWRITE_PROMPT.format(items=items), REWRITE_SCHEMA).get("rewrites", [])
        rewrites = {r["id"]: r["new_line"] for r in got}
    out = []
    for (source, line), group in by_line.items():
        c0 = group[0][0]
        observed = "; ".join(v["observed"] for _, v in group)
        evidence = ", ".join(e for _, v in group for e in v["evidence"])
        new = rewrites.get(c0["id"]) or f"{c0['quote']} (contradicted: {observed})"
        out.append(Proposal(c0["id"], source, line, c0["quote"], new, evidence))
    return out


class Refused(Exception):
    pass


def apply(memory: Path, history: Path, p: Proposal, day: str | None = None) -> None:
    day = day or datetime.now().strftime("%Y-%m-%d")
    f = memory / p.source
    lines = f.read_text(encoding="utf-8").split("\n")
    i = p.line - 1
    if not (0 <= i < len(lines)) or lines[i] != p.old:
        hits = [k for k, ln in enumerate(lines) if ln == p.old]
        if len(hits) != 1:
            raise Refused(f"{p.source}:{p.line} no longer reads as proposed; re-run the scan")
        i = hits[0]
    history.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    (history / f"{p.source}.{stamp}").write_text("\n".join(lines), encoding="utf-8")
    lines[i] = p.marked(day)
    f.write_text("\n".join(lines), encoding="utf-8")


def save(path: Path, proposals: list[Proposal]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps([asdict(p) for p in proposals], indent=1, ensure_ascii=False))


def load(path: Path) -> list[Proposal]:
    return [Proposal(**d) for d in json.loads(path.read_text())] if path.exists() else []
