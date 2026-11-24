"""Claims: what memory asserts about the outside world, in a form an API can judge.

The model's only job is READING: it turns prose ("the API runs on Fly in gru, scaled to
zero") into typed claims. It never decides whether a claim is true; a checker does that
with an API call. Keeping the probabilistic step on the reading side and the
deterministic step on the judging side is the whole design.

A claim can also be PINNED (declared in ``claims.toml``). A pinned claim no longer needs
the model to be found: the same move as turning an auditor's finding into an invariant.
"""

from __future__ import annotations

import hashlib
import json
import tomllib
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

# The vocabulary. A kind the checkers do not know is reported as unverifiable, never
# silently dropped: coverage has to be visible.
KINDS: dict[str, str] = {
    "fly.app.exists":            "target = app name; expected = true|false",
    "fly.app.machines":          'target = app name; expected = {"count": n} and/or {"started": n}',
    "fly.app.region":            "target = app name; expected = region code, e.g. \"gru\"",
    "github.repo.exists":        "target = owner/name; expected = true|false",
    "github.repo.visibility":    'target = owner/name; expected = "public"|"private"',
    "github.repo.archived":      "target = owner/name; expected = true|false",
    "github.repo.default_branch": 'target = owner/name; expected = branch name',
    "supabase.project.exists":   "target = project name or ref; expected = true|false",
    "supabase.project.status":   'target = project name or ref; expected = "active"|"paused"',
    "supabase.project.region":   'target = project name or ref; expected = region, e.g. "sa-east-1"',
}


@dataclass
class Claim:
    source: str              # memory file name
    line: int                # 1-based line of the quote in that file
    quote: str               # the exact line text the claim was read from
    kind: str
    target: str
    expected: Any
    origin: str = "model"    # "model" (extracted) | "pinned" (declared in claims.toml)
    id: str = field(default="")

    def __post_init__(self):
        if not self.id:
            key = json.dumps([self.source, self.kind, self.target, self.expected], sort_keys=True)
            self.id = "c-" + hashlib.sha1(key.encode()).hexdigest()[:10]

    @property
    def provider(self) -> str:
        return self.kind.split(".")[0]

    def to_dict(self) -> dict:
        return asdict(self)


PROMPT = """You read the memory files of a software agent and extract every claim they make about
the CURRENT state of external cloud services. You do not judge whether a claim is true.

Extract only claims that fit this vocabulary (kind: meaning):
{kinds}

Rules:
- Only claims about the PRESENT state ("X runs on Fly", "the repo is private", "the project is
  paused"). Skip plans, history with an explicit past date, and hypotheticals.
- A sentence can yield several claims (an app that exists AND has 0 machines).
- "scaled to zero" / "0 machines" means fly.app.machines with {{"count": 0}} or {{"started": 0}}
  as the text says, AND implies fly.app.exists true.
- "deleted", "destroyed", "shut down for good" means the matching *.exists with false.
- GitHub targets must be owner/name. If only the name is given and the owner is unknown,
  use "?/name".
- `line` is the line number shown at the start of the line; `quote` is that line's text, verbatim.

Return {{"claims": [...]}}; each claim has source (file name), line, quote, kind, target, expected.
Return an empty list when the files make no such claim.

FILES:
{files}"""


def numbered(path: Path) -> str:
    lines = path.read_text(encoding="utf-8").splitlines()
    return f"===== {path.name} =====\n" + "\n".join(f"{i}: {ln}" for i, ln in enumerate(lines, 1))


def _from_json(items: list[dict], origin: str = "model") -> list[Claim]:
    """Unknown kinds are KEPT: the checker reports them as unverifiable, so a typo in a
    pinned claim shows up instead of vanishing (coverage has to be visible)."""
    out = []
    for c in items:
        if not isinstance(c, dict) or not c.get("kind") or "target" not in c:
            continue
        try:
            line = int(c.get("line", 0))
        except (TypeError, ValueError):
            line = 0
        out.append(Claim(source=Path(str(c.get("source", ""))).name, line=line,
                         quote=str(c.get("quote", "")), kind=str(c["kind"]), target=str(c["target"]),
                         expected=c.get("expected"), origin=origin))
    return out


CLAIMS_SCHEMA = {
    "type": "object",
    "properties": {"claims": {"type": "array", "items": {
        "type": "object",
        "properties": {
            "source": {"type": "string"}, "line": {"type": "integer"}, "quote": {"type": "string"},
            "kind": {"type": "string", "enum": list(KINDS)}, "target": {"type": "string"},
            "expected": {},
        },
        "required": ["source", "line", "quote", "kind", "target", "expected"],
    }}},
    "required": ["claims"],
}

# A runner takes (prompt, JSON schema) and returns the parsed object.
Runner = Callable[[str, dict], dict]


class Extractor:
    """Model-backed extraction with a cache keyed by each file's content hash: an
    unchanged file is never sent to the model twice."""

    def __init__(self, runner: "Runner", cache_path: Path, model_id: str = ""):
        self.runner = runner
        self.cache_path = cache_path
        self.cache: dict[str, list[dict]] = (json.loads(cache_path.read_text())
                                             if cache_path.exists() else {})
        self.unmatched: list[dict] = []   # claims whose `source` named no file in the batch
        # A new prompt, vocabulary or model reads differently: the cache must not outlive them.
        self.reader = hashlib.sha256((PROMPT + json.dumps(KINDS) + model_id).encode()).hexdigest()[:8]

    def _key(self, path: Path) -> str:
        return f"{path.name}:{hashlib.sha256(path.read_bytes()).hexdigest()[:16]}:{self.reader}"

    def extract(self, files: list[Path]) -> tuple[list[Claim], int]:
        """Returns (claims, files sent to the model)."""
        todo = [p for p in files if self._key(p) not in self.cache]
        if todo:
            prompt = PROMPT.format(kinds="\n".join(f"- {k}: {v}" for k, v in KINDS.items()),
                                   files="\n\n".join(numbered(p) for p in todo))
            got = [c for c in self.runner(prompt, CLAIMS_SCHEMA).get("claims", []) if isinstance(c, dict)]
            names = {p.name for p in todo}
            for c in got:                      # the model may answer "memory/x.md" for "x.md"
                c["source"] = Path(str(c.get("source", ""))).name
            self.unmatched = [c for c in got if c["source"] not in names]
            for p in todo:
                mine = [c for c in got if c["source"] == p.name]
                if mine or not self.unmatched:
                    self.cache[self._key(p)] = mine
                # else: claims came back under names we cannot place; do not cache this
                # file as "no claims", or the misreading would be remembered forever
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            self.cache_path.write_text(json.dumps(self.cache, indent=1, ensure_ascii=False))
        claims = []
        for p in files:
            claims += _from_json(self.cache.get(self._key(p), []))
        return claims, len(todo)


def load_pinned(path: Path) -> list[Claim]:
    if not path.exists():
        return []
    items = tomllib.loads(path.read_text(encoding="utf-8")).get("claim", [])
    for c in items:
        c.setdefault("source", "claims.toml")
        c.setdefault("line", 0)
        c.setdefault("quote", "")
    return _from_json(items, origin="pinned")


def pin(path: Path, claim: Claim) -> None:
    """Append a claim to claims.toml (TOML written by hand: stdlib has no writer)."""
    if claim.expected is None:
        raise ValueError("cannot pin a claim without an expected value")
    def q(v: Any) -> str:
        return json.dumps(v, ensure_ascii=False) if not isinstance(v, dict) else \
            "{ " + ", ".join(f"{k} = {q(x)}" for k, x in v.items()) + " }"
    block = (f"\n[[claim]]\nkind = {q(claim.kind)}\ntarget = {q(claim.target)}\n"
             f"expected = {q(claim.expected)}\nsource = {q(claim.source)}\nline = {claim.line}\n"
             f"quote = {q(claim.quote)}\n")
    with path.open("a", encoding="utf-8") as f:
        f.write(block)
