"""One scan: read memory → claims → API verdicts → ledger → proposals → report."""

from __future__ import annotations

import json
import os
import tomllib
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from . import fix
from .checkers import CONFIRMED, CONTRADICTED, UNVERIFIABLE, check
from .claims import Claim, Extractor, load_pinned
from .ledger import Ledger
from .transport import NoAccess, make_client

PROVIDERS = ("fly", "github", "supabase")


@dataclass
class Config:
    root: Path
    memory: Path
    state: Path
    pinned: Path
    mode: str = "direct"
    transport: dict = field(default_factory=dict)
    github_owner: str = ""
    model: str = "opus"
    effort: str = "high"
    auto_fix: bool = False


def load_config(path: str | Path | None = None) -> Config:
    p = Path(path or os.environ.get("ALETHEIA_CONFIG") or "aletheia.toml").resolve()
    raw = tomllib.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    root = p.parent

    def rel(v, default):
        q = Path(os.path.expanduser(v or default))
        return q if q.is_absolute() else root / q

    transport = dict(raw.get("transport", {}))
    if "fixtures" in transport:
        transport["fixtures"] = str(rel(transport["fixtures"], ""))
    return Config(
        root=root,
        memory=rel(raw.get("memory"), "memory"),
        state=rel(raw.get("state"), ".aletheia"),
        pinned=rel(raw.get("claims"), "claims.toml"),
        mode=os.environ.get("ALETHEIA_MODE") or raw.get("mode", "direct"),
        transport=transport,
        github_owner=raw.get("github", {}).get("owner", ""),
        model=raw.get("model", {}).get("name", "opus"),
        effort=raw.get("model", {}).get("effort", "high"),
        auto_fix=bool(raw.get("fix", {}).get("auto", False)),
    )


def _clients(cfg: Config) -> dict:
    out = {}
    for prov in PROVIDERS:
        try:
            out[prov] = make_client(prov, cfg.mode, cfg.transport)
        except NoAccess as e:
            out[prov] = e
        except ValueError as e:          # e.g. a base URL that is not an official host
            out[prov] = NoAccess(f"{prov}: {e}")
    return out


def gather(cfg: Config, runner) -> tuple[list[Claim], int]:
    files = sorted(cfg.memory.glob("*.md"))
    extracted, sent = Extractor(runner, cfg.state / "claims-cache.json").extract(files) if runner else ([], 0)
    claims = {c.id: c for c in extracted}
    for c in load_pinned(cfg.pinned):   # a pinned claim wins over the same extracted one
        claims[c.id] = c
    for c in claims.values():
        if c.provider == "github" and c.target.startswith("?/") and cfg.github_owner:
            c.target = f"{cfg.github_owner}/{c.target[2:]}"
    return list(claims.values()), sent


def scan(cfg: Config, runner=None, apply_fixes: bool | None = None, rewrite: bool = True) -> dict:
    claims, sent = gather(cfg, runner)
    clients = _clients(cfg)
    results = [(c, check(c, clients)) for c in claims]

    ledger = Ledger(cfg.state / "ledger.jsonl")
    opened, closed = 0, 0
    current = {c.id: (c, v) for c, v in results}
    for c, v in results:
        if v.status == CONTRADICTED and ledger.open(c.to_dict(), v.to_dict()):
            opened += 1
    for i, f in ledger.state().items():
        if f["status"] != "open":
            continue
        if i not in current:
            ledger.close(i, "claim-gone")          # memory no longer says it
            closed += 1
        elif current[i][1].status == CONFIRMED:
            ledger.close(i, "confirmed-on-recheck")
            closed += 1

    contradicted = [(c.to_dict(), v.to_dict()) for c, v in results if v.status == CONTRADICTED]
    proposals = fix.propose(contradicted, runner if rewrite else None)
    fix.save(cfg.state / "proposals.json", proposals)

    applied, refused = [], []
    if apply_fixes if apply_fixes is not None else cfg.auto_fix:
        for p in proposals:
            try:
                fix.apply(cfg.memory, cfg.state / "history", p)
                for c, v in contradicted:
                    if c["source"] == p.source and c["line"] == p.line:
                        ledger.append({"event": "applied", "id": c["id"]})
                applied.append(p.id)
            except fix.Refused as e:
                refused.append(str(e))

    run = {
        "at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "mode": cfg.mode,
        "files": len(list(cfg.memory.glob("*.md"))),
        "sent_to_model": sent,
        "results": [{"claim": c.to_dict(), "verdict": v.to_dict()} for c, v in results],
        "opened": opened, "closed": closed,
        "proposals": [p.__dict__ for p in proposals],
        "applied": applied, "refused": refused,
    }
    (cfg.state / "last-run.json").write_text(json.dumps(run, indent=1, ensure_ascii=False))
    return run


def report(run: dict) -> str:
    res = run["results"]
    by = {s: [r for r in res if r["verdict"]["status"] == s] for s in (CONTRADICTED, UNVERIFIABLE, CONFIRMED)}
    out = [f"# Aletheia — memory held against the world",
           f"{run['at']} · mode {run['mode']} · {run['files']} memory file(s) · {len(res)} claim(s) · "
           f"{len(by[CONTRADICTED])} contradicted · {len(by[UNVERIFIABLE])} unverifiable · "
           f"{len(by[CONFIRMED])} confirmed", ""]
    if by[CONTRADICTED]:
        out.append("## Contradicted")
        props = {p["source"] + ":" + str(p["line"]): p for p in run["proposals"]}
        for r in by[CONTRADICTED]:
            c, v = r["claim"], r["verdict"]
            where = f"{c['source']}:{c['line']}" if c["line"] else c["source"]
            out += [f"- **{c['kind']}** `{c['target']}` — memory says `{json.dumps(c['expected'])}` ({where}, {c['origin']})",
                    f"  - observed: {v['observed']}", f"  - evidence: {', '.join(v['evidence'])}"]
            p = props.pop(f"{c['source']}:{c['line']}", None)
            if p:
                out += [f"  - proposed fix ({'APPLIED' if p['id'] in run['applied'] else 'not applied'}):",
                        f"    ```diff\n    - {p['old']}\n    + {p['new']}\n    ```"]
        out.append("")
    if by[UNVERIFIABLE]:
        out.append("## Unverifiable (not findings: we could not see)")
        out += [f"- {r['claim']['kind']} `{r['claim']['target']}` — {r['verdict']['observed']}" for r in by[UNVERIFIABLE]]
        out.append("")
    if by[CONFIRMED]:
        out.append("## Confirmed")
        out += [f"- {r['claim']['kind']} `{r['claim']['target']}` — {r['verdict']['observed']}" for r in by[CONFIRMED]]
        out.append("")
    if run["refused"]:
        out += ["## Fixes refused (file changed since the scan)"] + [f"- {x}" for x in run["refused"]] + [""]
    out.append(f"ledger: {run['opened']} opened · {run['closed']} closed this run")
    return "\n".join(out) + "\n"
