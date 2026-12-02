"""Claims: what memory asserts about the outside world, in a form an API can judge.

The model's only job is READING: it turns prose ("the API runs on Fly in gru, scaled to
zero") into typed claims. It never decides whether a claim is true; a checker does that
with an API call. Keeping the probabilistic step on the reading side and the
deterministic step on the judging side is the whole design.

A claim can also be PINNED (declared in ``claims.toml``). A pinned claim no longer needs
the model to be found: the same move as turning an auditor's finding into an invariant.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import re
import tomllib
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

from .memory import Snapshot, target_in
from .safefs import append_line, read_text, write_atomic

# The vocabulary. A claim the model reads must be one of these kinds (the schema
# enumerates them). What memory says about anything else (another service, another
# field) comes back apart, as "other": never checked, but listed in the report, so the
# reach of the tool is visible. A pinned claim of a kind no checker knows is kept and
# reported as unverifiable, so a typo in claims.toml shows up instead of vanishing.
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
    "vercel.project.exists":     "target = project name or prj_ id; expected = true|false",
    "vercel.project.git_repo":   'target = project name or prj_ id; expected = "owner/repo" it deploys from',
    "vercel.project.production_branch": "target = project name or prj_ id; expected = branch name",
    "vercel.alias.exists":       'target = host, e.g. "site.vercel.app" or a custom domain; expected = true|false',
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
            # default=str: a hand-written TOML date or time in `expected` must not crash the
            # scan (the checker then reports it as an expected value it cannot read)
            key = json.dumps([self.source, self.kind, self.target, self.expected], sort_keys=True, default=str)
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
- A site "at X.vercel.app" or "on Vercel at <domain>" means vercel.alias.exists with that host and
  true. A Vercel project is named only when the text names it.
- `line` is the line number shown at the start of the line; `quote` is that line's text, verbatim.

Separately, under "other", list each line that states the CURRENT state of an external service
or resource the vocabulary does not cover: another service (AWS, Cloudflare, a domain
registrar...) or another fact about a covered one (a Fly secret, a Supabase plan). Each has
source, line, quote (as above), service (one or two words, e.g. "Vercel") and about (a few
words). These are not checked; they show what this tool cannot see yet. Same present-state rule.

Return {{"claims": [...], "other": [...]}}; each claim has source (file name), line, quote, kind,
target, expected. Return empty lists when the files make no such claim.

FILES:
{files}"""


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
    }},
        "other": {"type": "array", "items": {
            "type": "object",
            "properties": {"source": {"type": "string"}, "line": {"type": "integer"},
                           "quote": {"type": "string"}, "service": {"type": "string"},
                           "about": {"type": "string"}},
        }}},          # no required fields here: a malformed "other" item is skipped, never fatal
    "required": ["claims"],     # "other" is asked for, not required: a reader that skips it loses no check
}

# A runner takes (prompt, JSON schema) and returns the parsed object.
Runner = Callable[[str, dict], dict]


class Extractor:
    """Model-backed extraction, ONE FILE PER CALL, cached by each file's content hash.

    The model's answer is a reading, not a fact, so nothing it says is kept as given:
    - the source is the file this call was about (assigned here, not by the model);
    - the quote must be a line of that file, and the stored quote and line number are
      the file's own (``Snapshot.ground``), never the model's;
    - the claim's target must be written on that line.
    A claim that fails any of these is DROPPED, and every drop is kept with its reason
    (``self.dropped``) so the report can say what was lost and why: a fact written across
    two lines (a heading and a bullet, a pronoun, a wrapped sentence) is read by the model
    and then refused here, and the person who wrote it has to be able to see that.
    A model can still MISREAD a line (take "private" for "public"); no deterministic
    check catches that, which is why every verdict carries its evidence and fixes are
    proposed by default.
    """

    CACHE_FORMAT = "3"   # an entry is {"claims": [...], "dropped": [...], "other": [...]}

    def __init__(self, runner: "Runner", cache_path: Path, model_id: str = ""):
        self.runner = runner
        self.cache_path = cache_path
        try:
            loaded = json.loads(read_text(cache_path) or "{}")
        except (OSError, ValueError):
            loaded = {}
        self.cache: dict[str, Any] = loaded if isinstance(loaded, dict) else {}
        self.dropped: list[dict] = []
        self.other: list[dict] = []
        # A new prompt, vocabulary, model or cache format reads differently: the cache must not outlive them.
        self.reader = hashlib.sha256((PROMPT + json.dumps(KINDS) + model_id + self.CACHE_FORMAT)
                                     .encode()).hexdigest()[:8]

    @property
    def ungrounded(self) -> int:
        return len(self.dropped)

    def _key(self, s: Snapshot) -> str:
        return f"{s.name}:{hashlib.sha256(s.data).hexdigest()[:16]}:{self.reader}"

    @staticmethod
    def _drop(s: Snapshot, c: dict, line: int, why: str) -> dict:
        """A drop as the report shows it. Everything here may come from the model: it is
        stored as data and printed through the report's escaping, never trusted."""
        kind, target = c.get("kind"), c.get("target")
        return {"source": s.name, "line": line if isinstance(line, int) and 1 <= line <= len(s.lines) else 0,
                "kind": kind if isinstance(kind, str) else "?", "target": target if isinstance(target, str) else "?",
                "why": why}

    def _read(self, s: Snapshot) -> dict:
        prompt = PROMPT.format(kinds="\n".join(f"- {k}: {v}" for k, v in KINDS.items()), files=s.numbered())
        answer = self.runner(prompt, CLAIMS_SCHEMA)
        got = answer.get("claims", [])
        out, dropped = [], []
        for c in got if isinstance(got, list) else []:
            if not isinstance(c, dict) or not isinstance(c.get("kind"), str) or not isinstance(c.get("target"), str):
                dropped.append(self._drop(s, c if isinstance(c, dict) else {}, 0, "malformed claim"))
                continue
            try:
                hint = int(c.get("line", 0))
            except (TypeError, ValueError):
                hint = 0
            line = s.ground(hint, str(c.get("quote", "")))
            if line is None:
                dropped.append(self._drop(s, c, hint, "the quoted text is not a line of this file"))
                continue
            if not target_in(s.lines[line - 1], c["kind"].split(".")[0], c["target"]):
                dropped.append(self._drop(s, c, line, "the line does not name the subject"))
                continue
            out.append({**c, "source": s.name, "line": line, "quote": s.lines[line - 1].strip()})
        other = []
        for o in answer.get("other") or []:
            if not isinstance(o, dict) or not isinstance(o.get("service"), str) or not o["service"].strip():
                continue
            try:
                hint = int(o.get("line", 0))
            except (TypeError, ValueError):
                hint = 0
            line = s.ground(hint, str(o.get("quote", "")))
            if line is not None:                # informational only: an unlocated one is just left out
                other.append(self._other(s, o, line))
        return {"claims": out, "dropped": dropped, "other": other}

    @staticmethod
    def _other(s: Snapshot, o: dict, line: int) -> dict:
        about = o.get("about")
        return {"source": s.name, "line": line, "service": " ".join(str(o.get("service", "?")).split())[:40],
                "about": " ".join(about.split())[:80] if isinstance(about, str) else ""}

    def extract(self, snapshots: list[Snapshot]) -> tuple[list[Claim], int]:
        """Returns (claims, files sent to the model)."""
        sent = 0
        self.dropped, self.other = [], []
        for s in snapshots:
            if self._key(s) not in self.cache:
                self.cache[self._key(s)] = self._read(s)   # a failed call raises: that file is not cached
                sent += 1
                # Saved after each file: a first read of a large memory takes long, and one failed
                # call near the end must not throw every answer away. The next run resumes.
                write_atomic(self.cache_path, json.dumps(self.cache, indent=1, ensure_ascii=False).encode())
        if sent:
            live = {self._key(s) for s in snapshots}      # forget files that changed or left
            self.cache = {k: v for k, v in self.cache.items() if k in live}
            write_atomic(self.cache_path, json.dumps(self.cache, indent=1, ensure_ascii=False).encode())
        claims = []
        for s in snapshots:
            entry = self.cache.get(self._key(s), {})
            if isinstance(entry, list):                    # an entry written as a bare list of claims
                entry = {"claims": entry}
            if not isinstance(entry, dict):
                entry = {}
            def listed(k):              # a cached field of the wrong type is read as empty
                v = entry.get(k)
                return v if isinstance(v, list) else []
            for o in listed("other"):
                if isinstance(o, dict) and isinstance(o.get("line"), int) and 1 <= o["line"] <= len(s.lines):
                    self.other.append(self._other(s, o, o["line"]))
            for d in listed("dropped"):
                if isinstance(d, dict):
                    self.dropped.append(self._drop(s, d, d.get("line", 0), str(d.get("why", "dropped"))))
            # One gate for fresh answers and cached ones alike (the cache is state on disk, not
            # authority): the quote is this line of this snapshot, and the subject is on it.
            for c in listed("claims"):
                line = c.get("line") if isinstance(c, dict) else None
                if (isinstance(line, int) and 1 <= line <= len(s.lines) and isinstance(c.get("target"), str)
                        and isinstance(c.get("kind"), str) and c.get("source") == s.name
                        and c.get("quote") == s.lines[line - 1].strip()
                        and target_in(s.lines[line - 1], c["kind"].split(".")[0], c["target"])):
                    claims += _from_json([c])
                else:
                    self.dropped.append(self._drop(s, c if isinstance(c, dict) else {}, line,
                                                   "a cached reading no longer matches the file"))
        return claims, sent


def load_pinned(path: Path) -> list[Claim]:
    text = read_text(path)
    if text is None:
        return []
    items = tomllib.loads(text).get("claim", [])
    items = [c for c in items if isinstance(c, dict)] if isinstance(items, list) else []
    for c in items:
        if isinstance(c.get("expected"), (datetime.date, datetime.time)):
            c["expected"] = c["expected"].isoformat()   # TOML dates are not JSON; no checker reads them
        c.setdefault("source", "claims.toml")
        c.setdefault("line", 0)
        c.setdefault("quote", "")
    return _from_json(items, origin="pinned")


def _tstr(s: str) -> str:
    """A TOML basic string that stays readable in any language ("público", not
    "p\\u00fablico"): only quote, backslash and characters that are not printable (control
    characters, DEL, bidi overrides and other format characters) are escaped."""
    out = []
    for ch in s:
        if ch in ('"', "\\"):
            out.append("\\" + ch)
        elif ch.isprintable():
            out.append(ch)
        elif ord(ch) <= 0xFFFF:
            out.append(f"\\u{ord(ch):04X}")
        else:
            out.append(f"\\U{ord(ch):08X}")
    return '"' + "".join(out) + '"'


def _toml(v: Any) -> str:
    """TOML for the values a claim can hold; keys are always quoted."""
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, str):
        return _tstr(v)
    if isinstance(v, dict) and all(isinstance(k, str) for k in v):
        return "{ " + ", ".join(f"{_tstr(k)} = {_toml(x)}" for k, x in v.items()) + " }"
    raise ValueError(f"cannot pin a value of type {type(v).__name__}")


def _block(claim: Claim) -> str:
    """One ``[[claim]]`` block. It is parsed back before anyone writes it: a pin that the
    next scan could not read must never reach the file."""
    if claim.expected is None:
        raise ValueError("cannot pin a claim without an expected value")
    if claim.kind not in KINDS:
        raise ValueError(f"cannot pin unknown kind {claim.kind!r}")
    fields = {"kind": claim.kind, "target": claim.target, "expected": claim.expected,
              "source": claim.source, "line": int(claim.line), "quote": claim.quote}
    block = "[[claim]]\n" + "".join(f"{k} = {_toml(v)}\n" for k, v in fields.items())
    back = tomllib.loads(block)["claim"][0]
    if back != fields:
        raise ValueError("the pinned claim does not survive a TOML round trip")
    return block


def pin(path: Path, claim: Claim) -> None:
    """Append a claim to claims.toml."""
    append_line(path, "\n" + _block(claim))


def _item_ids(item: Any, owner: str) -> set[str]:
    """The ids one parsed ``[[claim]]`` table answers to: its own, and, for a GitHub target
    written "?/name", the id it gets once [github] owner fills the owner in (the id the
    report prints)."""
    if not isinstance(item, dict):
        return set()
    out = set()
    for c in _from_json([{"source": "claims.toml", "line": 0, "quote": "", **item}], origin="pinned"):
        out.add(c.id)
        if owner and c.provider == "github" and c.target.startswith("?/"):
            out.add(Claim(c.source, c.line, c.quote, c.kind, f"{owner}/{c.target[2:]}", c.expected).id)
    return out


def _ids(block: str, owner: str) -> set[str]:
    try:
        items = tomllib.loads(block).get("claim", [])
    except tomllib.TOMLDecodeError:
        return set()
    return set().union(*(_item_ids(i, owner) for i in items)) if isinstance(items, list) else set()


CLAIM_HEADER = re.compile(r"\s*\[\[\s*claim\s*\]\]\s*(#.*)?")
TABLE_HEADER = re.compile(r"\s*\[")


def _blocks(text: str) -> tuple[str, list[tuple[bool, str, str]]]:
    """claims.toml as (head, [(is_claim, block, tail)]). A claim block runs from its
    ``[[claim]]`` line to its last key; any other table header starts a block that is never
    touched. The comments and blank lines after a block (``tail``) usually introduce the NEXT
    one, so they stay when a block is replaced or removed. This is a reading of the layout,
    not a TOML parser: ``repin`` checks the result by parsing it."""
    head: list[str] = []
    blocks: list[tuple[bool, list[str]]] = []
    for ln in text.splitlines(keepends=True):
        if CLAIM_HEADER.fullmatch(ln.rstrip("\r\n")):
            blocks.append((True, [ln]))
        elif TABLE_HEADER.match(ln) and not ln.lstrip().startswith("[[claim"):
            blocks.append((False, [ln]))
        elif blocks:
            blocks[-1][1].append(ln)
        else:
            head.append(ln)
    out = []
    for is_claim, b in blocks:
        n = len(b)
        while n > 1 and (not b[n - 1].strip() or b[n - 1].lstrip().startswith("#")):
            n -= 1
        out.append((is_claim, "".join(b[:n]), "".join(b[n:])))
    return "".join(head), out


def repin(path: Path, id_: str, new: Claim | None, owner: str = "") -> bool:
    """Replace the pinned claim ``id_`` with ``new`` (None: remove it); a duplicate of it
    goes too. Everything else in the file, comments included, is kept byte for byte.
    False if no block has that id. The result is parsed and must hold exactly the same
    tables and claims as before, minus this one (plus ``new``): a layout this reading does
    not understand is refused, and nothing is written."""
    text = read_text(path)
    if text is None:
        return False
    before = tomllib.loads(text)
    head, blocks = _blocks(text)
    out, found = [head], False
    new_block = _block(new) if new is not None else ""
    for is_claim, block, tail in blocks:
        if is_claim and id_ in _ids(block, owner):
            if not found and new is not None:
                out.append(new_block)
            found = True
        else:
            out.append(block)
        out.append(tail)
    if not found:
        if any(id_ in _item_ids(i, owner) for i in before.get("claim", [])):
            raise ValueError(f"{id_} is pinned in {path.name}, but in a layout this rewrite does not "
                             "understand; edit it by hand (nothing was written)")
        return False
    data = "".join(out)
    after = tomllib.loads(data)
    want, placed = [], False
    for item in before.get("claim", []):
        if id_ in _item_ids(item, owner):
            if not placed and new is not None:
                want.append(tomllib.loads(new_block)["claim"][0])
            placed = True
        else:
            want.append(item)
    rest = lambda d: {k: v for k, v in d.items() if k != "claim"}
    if after.get("claim", []) != want or rest(after) != rest(before):
        raise ValueError(f"{path.name} has a layout this rewrite does not understand; "
                         "edit it by hand (nothing was written)")
    write_atomic(path, data.encode(), path.stat().st_mode & 0o777)
    return True
