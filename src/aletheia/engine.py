"""One scan: read memory → claims → API verdicts → ledger → proposals → report."""

from __future__ import annotations

import json
import os
import tomllib
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path

from . import fix
from .checkers import CONFIRMED, CONTRADICTED, UNVERIFIABLE, Context, check
from .claims import Claim, Extractor, load_pinned
from .ledger import Ledger
from .transport import NoAccess, make_client

PROVIDERS = ("fly", "github", "supabase")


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


def load_config(path: str | Path | None = None) -> Config:
    """A missing config is an error, not an empty green run: "0 claims, all good" from a
    mistyped path is the kind of false confidence this tool exists to remove."""
    p = Path(path or os.environ.get("ALETHEIA_CONFIG") or "aletheia.toml").resolve()
    if not p.is_file():
        raise ConfigError(f"no config at {p} (create an aletheia.toml or pass --config)")
    raw = tomllib.loads(p.read_text(encoding="utf-8"))
    root = p.parent

    def rel(v, default):
        q = Path(os.path.expanduser(v or default))
        return q if q.is_absolute() else root / q

    transport = dict(raw.get("transport", {}))
    if "fixtures" in transport:
        transport["fixtures"] = str(rel(transport["fixtures"], ""))
    cfg = Config(
        root=root,
        memory=rel(raw.get("memory"), "memory"),
        state=rel(raw.get("state"), ".aletheia"),
        pinned=rel(raw.get("claims"), "claims.toml"),
        mode=os.environ.get("ALETHEIA_MODE") or raw.get("mode", "direct"),
        transport=transport,
        github_owner=raw.get("github", {}).get("owner", ""),
        context=Context(fly_org=raw.get("fly", {}).get("org", ""),
                        github_full_owners=list(raw.get("github", {}).get("full_owners", []))),
        model=raw.get("model", {}).get("name", "opus"),
        effort=raw.get("model", {}).get("effort", "high"),
        model_cfg=dict(raw.get("model", {})),
        auto_fix=bool(raw.get("fix", {}).get("auto", False)),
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
        except ValueError as e:          # e.g. a base URL that is not an official host
            out[prov] = NoAccess(f"{prov}: {e}")
    return out


def gather(cfg: Config, runner) -> tuple[list[Claim], int]:
    files = sorted(cfg.memory.glob("*.md"))
    extracted, sent = (Extractor(runner, cfg.state / "claims-cache.json",
                                         f"{cfg.model_cfg.get('backend', 'claude-code')}:{cfg.model}").extract(files)
                       if runner else ([], 0))
    claims: dict[str, Claim] = {}
    for c in extracted + load_pinned(cfg.pinned):   # pinned last: wins over the same extracted claim
        if c.provider == "github" and c.target.startswith("?/") and cfg.github_owner:
            # rebuild so the id is computed on the resolved target: the extracted claim and
            # a pinned copy of it must be the same claim
            c = replace(c, target=f"{cfg.github_owner}/{c.target[2:]}", id="")
        claims[c.id] = c
    return list(claims.values()), sent


def _still_said(cfg: Config, claim: dict) -> bool:
    """Deterministic check that memory still contains the line a claim was read from.
    A finding is "gone" only when the TEXT is gone, never because a model reading
    skipped it."""
    if claim.get("origin") == "pinned":
        return any(c.id == claim["id"] for c in load_pinned(cfg.pinned))
    f = cfg.memory / claim.get("source", "")
    if not f.is_file():
        return False
    quote = (claim.get("quote") or "").strip()
    return bool(quote) and quote in {ln.strip() for ln in f.read_text(encoding="utf-8").splitlines()}


def scan(cfg: Config, runner=None, apply_fixes: bool | None = None, rewrite: bool = True) -> dict:
    claims, sent = gather(cfg, runner)
    clients = _clients(cfg)
    results = [(c, check(c, clients, cfg.context)) for c in claims]

    ledger = Ledger(cfg.state / "ledger.jsonl")
    opened, closed = 0, 0
    current = {c.id: (c, v) for c, v in results}
    for c, v in results:
        if v.status == CONTRADICTED and ledger.open(c.to_dict(), v.to_dict()):
            opened += 1
    for i, f in ledger.state().items():
        if f["status"] != "open":
            continue
        if i in current:
            if current[i][1].status == CONFIRMED:
                ledger.close(i, "confirmed-on-recheck")
                closed += 1
            continue                      # still contradicted, or unverifiable this run: stays open
        if f["claim"].get("origin") != "pinned" and runner is None:
            continue                      # memory was not read this run: nothing to conclude
        if not _still_said(cfg, f["claim"]):
            ledger.close(i, "claim-gone")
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
    cfg.state.mkdir(parents=True, exist_ok=True)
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
