"""One scan: read memory → claims → API verdicts → ledger → proposals → report."""

from __future__ import annotations

import json
import os
import re
import tomllib
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path

from . import fix
from .checkers import CONFIRMED, CONTRADICTED, UNVERIFIABLE, Context, check
from .claims import Claim, Extractor, load_pinned, repin
from .ledger import Ledger
from .memory import Snapshot, norm, read_dir
from .safefs import ensure_dir, write_atomic
from .transport import NoAccess, make_client

PROVIDERS = ("fly", "github", "supabase", "vercel")
MODES = ("direct", "sprite", "fixture")


class ConfigError(Exception):
    pass


@dataclass
class Config:
    root: Path
    memory: Path
    state: Path
    pinned: Path
    mode: str = "direct"
    transport: dict = field(default_factory=dict)
    github_owner: str = ""
    context: Context = field(default_factory=Context)
    model: str = "opus"
    effort: str = "high"
    model_cfg: dict = field(default_factory=dict)
    auto_fix: bool = False


def _typed(raw: dict, key: str, kind, default, where: str = ""):
    v = raw.get(key, default)
    if not isinstance(v, kind) or (kind is int and isinstance(v, bool)):
        raise ConfigError(f"{where}{key} must be a {kind.__name__}, got {v!r}")
    return v


def load_config(path: str | Path | None = None) -> Config:
    """A missing config is an error, not an empty green run: "0 claims, all good" from a
    mistyped path is the kind of false confidence this tool exists to remove.

    The config is trusted like a Makefile: it chooses where memory is read, which model
    receives it and with which key. Run a config you did not write only after reading it.
    Values are type-checked (``auto = "false"`` is an error, not "true")."""
    p = Path(path or os.environ.get("ALETHEIA_CONFIG") or "aletheia.toml").resolve()
    if not p.is_file():
        raise ConfigError(f"no config at {p} (create an aletheia.toml or pass --config)")
    try:
        raw = tomllib.loads(p.read_text(encoding="utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as e:
        raise ConfigError(f"{p.name}: not valid TOML ({e})") from None
    root = p.parent
    tables = {k: _typed(raw, k, dict, {}) for k in ("transport", "fly", "github", "supabase", "vercel", "model", "fix")}

    def rel(v, default):
        q = Path(os.path.expanduser(v or default))
        return q if q.is_absolute() else root / q

    transport = dict(tables["transport"])
    if "fixtures" in transport:
        transport["fixtures"] = str(rel(_typed(transport, "fixtures", str, ""), ""))
    owners = _typed(tables["github"], "full_owners", list, [], "[github] ")
    if not all(isinstance(o, str) for o in owners):
        raise ConfigError("[github] full_owners must be a list of strings")
    mode = os.environ.get("ALETHEIA_MODE") or _typed(raw, "mode", str, "direct")
    if mode not in MODES:
        raise ConfigError(f"mode must be one of {', '.join(MODES)}, got {mode!r}")
    m = tables["model"]
    cfg = Config(
        root=root,
        memory=rel(_typed(raw, "memory", str, "memory"), "memory"),
        state=rel(_typed(raw, "state", str, ".aletheia"), ".aletheia"),
        pinned=rel(_typed(raw, "claims", str, "claims.toml"), "claims.toml"),
        mode=mode,
        transport=transport,
        github_owner=_typed(tables["github"], "owner", str, "", "[github] "),
        context=Context(fly_org=_typed(tables["fly"], "org", str, "", "[fly] "),
                        github_full_owners=list(owners),
                        supabase_full=_typed(tables["supabase"], "full", bool, False, "[supabase] "),
                        vercel_team=_typed(tables["vercel"], "team", str, "", "[vercel] "),
                        vercel_full=_typed(tables["vercel"], "full", bool, False, "[vercel] ")),
        model=_typed(m, "name", str, "opus", "[model] "),
        effort=_typed(m, "effort", str, "high", "[model] "),
        model_cfg=dict(m),
        auto_fix=_typed(tables["fix"], "auto", bool, False, "[fix] "),
    )
    if not cfg.memory.is_dir():
        raise ConfigError(f"memory directory not found: {cfg.memory}")
    return cfg


def _clients(cfg: Config) -> dict:
    out = {}
    for prov in PROVIDERS:
        try:
            out[prov] = make_client(prov, cfg.mode, cfg.transport)
        except NoAccess as e:
            out[prov] = e
        except ValueError as e:          # e.g. a base URL that is not the provider's host
            out[prov] = NoAccess(f"{prov}: {e}")
    return out


def _model_id(cfg: Config) -> str:
    m = cfg.model_cfg
    return ":".join(str(m.get(k, d)) for k, d in (("backend", "claude-code"), ("name", cfg.model),
                                                   ("effort", cfg.effort), ("base_url", ""), ("connection", "")))


def gather(cfg: Config, runner, snaps: list[Snapshot]) -> tuple[list[Claim], int, list[dict], list[dict]]:
    """(claims, files sent to the model, readings dropped (where and why), lines about
    what the vocabulary does not cover)."""
    ex = Extractor(runner, cfg.state / "claims-cache.json", _model_id(cfg)) if runner else None
    extracted, sent = ex.extract(snaps) if ex else ([], 0)
    claims: dict[tuple[str, int], Claim] = {}
    by_name = {s.name: s for s in snaps}
    for c in extracted + load_pinned(cfg.pinned):   # pinned last: wins over the same extracted claim
        if c.origin == "pinned" and c.quote and c.source in by_name:
            # A pin stores the line it was read from, but memory moves: re-anchor it on its
            # quote. A pin whose quote is no longer in the file has no line to fix (line 0:
            # no proposal; the report calls it stale) and never borrows another claim's line.
            c = replace(c, line=by_name[c.source].ground(c.line, c.quote) or 0)
        if c.provider == "github" and c.target.startswith("?/") and cfg.github_owner:
            # rebuild so the id is computed on the resolved target: the extracted claim and
            # a pinned copy of it must be the same claim
            c = replace(c, target=f"{cfg.github_owner}/{c.target[2:]}", id="")
        # Keyed by id AND line: the same claim written on two lines is one finding, but
        # both lines get checked and get a proposal. A pinned claim replaces its extracted
        # copies wherever they were read.
        if c.origin == "pinned":
            claims = {k: v for k, v in claims.items() if k[0] != c.id}
        claims[(c.id, c.line if c.origin == "model" else 0)] = c
    return list(claims.values()), sent, ex.dropped if ex else [], ex.other if ex else []


def _still_said(cfg: Config, claim: dict, snaps: dict[str, Snapshot]) -> bool:
    """Deterministic check that memory still contains the line a claim was read from.
    A finding is "gone" only when the TEXT is gone, never because a model reading
    skipped it. A pinned claim is still said while it is pinned, or while its line is."""
    if claim.get("origin") == "pinned" and any(c.id == claim["id"] for c in load_pinned(cfg.pinned)):
        return True
    s = snaps.get(claim.get("source", ""))
    quote = norm(claim.get("quote") or "")
    return bool(s and quote) and quote in {norm(ln) for ln in s.lines}


def follow_pin(cfg: Config, claim: dict, verdict: dict, line: int, new_line: str) -> str:
    """After a fix rewrote the line a PINNED claim was read from, the pin must follow, or it
    keeps expecting the old value and contradicts the corrected memory on every run. The
    new expected value is the API's (``verdict.actual``), never the model's wording.
    Returns what happened, for the report; "" for a claim that is not pinned."""
    if claim.get("origin") != "pinned":
        return ""
    cid = claim.get("id", "?")
    actual = verdict.get("actual")
    if actual is None:
        return (f"pinned claim {cid} not updated: the API showed no single value to expect "
                f"({verdict.get('observed', '')}); edit claims.toml or run `aletheia unpin {cid}`")
    new = Claim(source=claim["source"], line=line, quote=new_line.strip(), kind=claim["kind"],
                target=claim["target"], expected=actual, origin="pinned")
    try:
        done = repin(cfg.pinned, cid, new, cfg.github_owner)
    except (ValueError, OSError) as e:
        return f"pinned claim {cid} not updated: {e}"
    if not done:
        return f"pinned claim {cid} is no longer in {cfg.pinned.name}; nothing to update"
    return (f"pinned claim {cid} follows the fix: now expects {json.dumps(actual, ensure_ascii=False)} "
            f"(was {json.dumps(claim.get('expected'), ensure_ascii=False)}), id {new.id}")


def stale_pins(cfg: Config, snaps: dict[str, Snapshot]) -> list[str]:
    """Pinned claims whose memory line no longer says what they were pinned from (edited by
    hand, or a fix the pin could not follow). They are still checked: a pin is a
    declaration. But the person should know the two have drifted apart."""
    out = []
    for c in load_pinned(cfg.pinned):
        if not c.quote or c.source == "claims.toml":
            continue                            # declared by hand, with no memory line behind it
        s = snaps.get(c.source)
        if s is None or norm(c.quote) not in {norm(ln) for ln in s.lines}:
            out.append(f"pinned claim {c.id} ({c.source}:{c.line}): memory no longer has the line it was "
                       f"pinned from; it is still checked as pinned. Pin the new line or `aletheia unpin {c.id}`")
    return out


def scan(cfg: Config, runner=None, apply_fixes: bool | None = None, rewrite: bool = True) -> dict:
    ensure_dir(cfg.state)
    reading = read_dir(cfg.memory)
    snaps = {s.name: s for s in reading.snapshots}
    claims, sent, dropped_readings, outside = gather(cfg, runner, reading.snapshots)
    clients = _clients(cfg)
    results = [(c, check(c, clients, cfg.context)) for c in claims]

    ledger = Ledger(cfg.state / "ledger.jsonl")
    opened, closed = 0, 0
    current: dict[str, tuple[Claim, object]] = {}
    for c, v in results:
        current.setdefault(c.id, (c, v))
        if v.status == CONTRADICTED and ledger.open(c.to_dict(), v.to_dict()):
            opened += 1
        elif c.origin == "model":
            ledger.seen(c.to_dict())
    for i, f in list(ledger.state().items()):
        if f["status"] != "open":
            continue
        if i in current:
            if current[i][1].status == CONFIRMED:
                ledger.close(i, "confirmed-on-recheck")
                closed += 1
            continue                      # still contradicted, or unverifiable this run: stays open
        if f["claim"].get("origin") != "pinned" and runner is None:
            continue                      # memory was not read this run: nothing to conclude
        if not _still_said(cfg, f["claim"], snaps):
            ledger.close(i, "claim-gone")
            closed += 1

    contradicted = [(c.to_dict(), v.to_dict()) for c, v in results if v.status == CONTRADICTED]
    rewrite_error = ""
    try:
        proposals, dropped = fix.propose(contradicted, runner if rewrite else None)
    except Exception as e:                # checks are done and recorded: report them anyway.
        # Any backend failure (ours raise ModelError; a third-party runner may raise anything)
        proposals, dropped, rewrite_error = [], [], f"{type(e).__name__}: {e}"
    fix.save(cfg.state / "proposals.json", proposals)

    stale = stale_pins(cfg, snaps)
    applied, refused, pins = [], [], []
    if apply_fixes if apply_fixes is not None else cfg.auto_fix:
        for p in proposals:
            try:
                written = fix.apply(cfg.memory, cfg.state / "history", p)
                for c, v in contradicted:
                    # the fix rewrote THIS claim's line: same place and the same text
                    if c["source"] == p.source and c["line"] == p.line and norm(c["quote"]) == norm(p.old):
                        ledger.append({"event": "applied", "id": c["id"]})
                        note = follow_pin(cfg, c, v, written, p.new)
                        if note:
                            pins.append(note)
                applied.append(p.id)
            except fix.Refused as e:
                refused.append(str(e))

    run = {
        "at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "mode": cfg.mode,
        "files": len(reading.snapshots),
        "skipped": reading.skipped,
        "sent_to_model": sent,
        "ungrounded": len(dropped_readings),
        "dropped_readings": dropped_readings,
        "outside_vocabulary": outside,
        "results": [{"claim": c.to_dict(), "verdict": v.to_dict()} for c, v in results],
        "opened": opened, "closed": closed,
        "proposals": [p.__dict__ for p in proposals],
        "dropped_rewrites": dropped, "rewrite_error": rewrite_error,
        "applied": applied, "refused": refused,
        "pins": pins, "stale_pins": stale,
    }
    write_atomic(cfg.state / "last-run.json", json.dumps(run, indent=1, ensure_ascii=False).encode())
    return run


def outcome(run: dict) -> int:
    """Exit status: 1 = memory contradicts the world; 3 = nothing was verified (no claim
    confirmed or contradicted, a file skipped, or the rewrite step failed), so silence
    is not a pass; 0 = every verifiable claim held."""
    st = [r["verdict"]["status"] for r in run["results"]]
    if CONTRADICTED in st:
        return 1
    if CONFIRMED not in st or run.get("skipped") or run.get("rewrite_error"):
        return 3
    return 0


# ─── report: everything below prints untrusted text (memory, API answers) ──

def shown(text: object) -> str:
    """One visible line: control characters (terminal escapes, newlines) are spelled out,
    never interpreted, so neither a file name nor an API field can forge the report."""
    return "".join(ch if ch.isprintable() else f"\\x{ord(ch):02x}" if ord(ch) < 256 else f"\\u{ord(ch):04x}"
                   for ch in str(text))


def _ticks(t: str) -> int:
    return max((len(m) for m in re.findall(r"`+", t)), default=0)


def code(text: object) -> str:
    """Inline code that its own content cannot close."""
    t = shown(text)
    ticks = "`" * (_ticks(t) + 1)
    pad = " " if t.startswith("`") or t.endswith("`") else ""
    return f"{ticks}{pad}{t}{pad}{ticks}"


def report(run: dict) -> str:
    res = run["results"]
    by = {s: [r for r in res if r["verdict"]["status"] == s] for s in (CONTRADICTED, UNVERIFIABLE, CONFIRMED)}
    out = [f"# Aletheia — memory held against the world",
           f"{run['at']} · mode {run['mode']} · {run['files']} memory file(s) · {len(res)} claim(s) · "
           f"{len(by[CONTRADICTED])} contradicted · {len(by[UNVERIFIABLE])} unverifiable · "
           f"{len(by[CONFIRMED])} confirmed", ""]

    def head(r):
        c = r["claim"]
        where = f"{c['source']}:{c['line']}" if c["line"] else c["source"]
        return f"[{c['id']}] **{shown(c['kind'])}** {code(c['target'])} ({shown(where)}, {c['origin']})"

    if by[CONTRADICTED]:
        out.append("## Contradicted")
        props = {f"{p['source']}:{p['line']}": p for p in run["proposals"]}
        for r in by[CONTRADICTED]:
            c, v = r["claim"], r["verdict"]
            out += [f"- {head(r)} — memory says {code(json.dumps(c['expected'], ensure_ascii=False))}",
                    f"  - observed: {shown(v['observed'])}", f"  - evidence: {shown(', '.join(v['evidence']))}"]
            p = props.pop(f"{c['source']}:{c['line']}", None)
            if p:
                fence = "`" * max(3, 1 + _ticks(shown(p["old"]) + " " + shown(p["new"])))
                out += [f"  - proposed fix ({'APPLIED' if p['id'] in run['applied'] else 'not applied'}):",
                        f"    {fence}diff\n    - {shown(p['old'])}\n    + {shown(p['new'])}\n    {fence}"]
        out.append("")
    for status, title in ((UNVERIFIABLE, "Unverifiable (not findings: we could not see)"), (CONFIRMED, "Confirmed")):
        if by[status]:
            out.append(f"## {title}")
            for r in by[status]:
                v = r["verdict"]
                ev = f" ({shown(', '.join(v['evidence']))})" if v["evidence"] else ""
                out.append(f"- {head(r)} — {shown(v['observed'])}{ev}")
            out.append("")
    drops = run.get("dropped_readings", [])
    if drops:
        out += ["## Dropped readings (read by the model, not kept: nothing below was checked)",
                "A claim is kept only when its quote is a line of the file and that line names its subject. "
                "A fact spread over two lines (a heading and the bullet under it, \"it\" for a repo named "
                "on the line before, a wrapped sentence) is dropped: write it on one line that names the "
                "subject and the next scan will check it."]
        for d in drops:
            where = f"{d['source']}:{d['line']}" if d.get("line") else d.get("source", "?")
            out.append(f"- **{shown(d.get('kind', '?'))}** {code(d.get('target', '?'))} ({shown(where)}) "
                       f"— {shown(d.get('why', ''))}")
        out.append("")
    outside = run.get("outside_vocabulary", [])
    if outside:
        by_service: dict[str, list[dict]] = {}
        for o in outside:
            by_service.setdefault(str(o.get("service", "?")).strip().lower(), []).append(o)
        out += [f"## Outside the vocabulary ({len(outside)} line(s) read, not checked: no checker for these yet)"]
        for _, items in sorted(by_service.items(), key=lambda kv: (-len(kv[1]), kv[0])):
            where = ", ".join(f"{o['source']}:{o['line']}" for o in items[:6]) + (" …" if len(items) > 6 else "")
            about = "; ".join(dict.fromkeys(o.get("about", "") for o in items if o.get("about")))
            if len(about) > 160:
                about = about[:159].rsplit(" ", 1)[0].rstrip(";,") + " …"
            out.append(f"- **{shown(items[0].get('service', '?'))}** ×{len(items)} ({shown(where)})"
                       + (f" — {shown(about)}" if about else ""))
        out.append("")
    notes = ([f"- skipped {shown(x)}" for x in run.get("skipped", [])]
             + [f"- rewrite dropped: {shown(x)}" for x in run.get("dropped_rewrites", [])]
             + ([f"- the rewrite step failed, no fixes proposed: {shown(run['rewrite_error'])}"]
                if run.get("rewrite_error") else []))
    if notes:
        out += ["## Coverage notes"] + notes + [""]
    pin_notes = run.get("pins", []) + run.get("stale_pins", [])
    if pin_notes:
        out += ["## Pinned claims"] + [f"- {shown(x)}" for x in pin_notes] + [""]
    if run["refused"]:
        out += ["## Fixes refused"] + [f"- {shown(x)}" for x in run["refused"]] + [""]
    out.append(f"ledger: {run['opened']} opened · {run['closed']} closed this run")
    return "\n".join(out) + "\n"
