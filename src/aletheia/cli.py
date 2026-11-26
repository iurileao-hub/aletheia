"""aletheia — hold an agent's memory against the world.

    aletheia scan [--apply] [--no-model] [--json]   read, check, report
    aletheia list                                   open contradictions
    aletheia apply [ID ...]                         re-check, then apply saved proposals (with a marker)
    aletheia pin ID                                 declare a claim: checked without the model from now on

Exit status: 0 every verifiable claim held · 1 memory contradicts the world ·
2 usage or configuration error · 3 nothing was verified (silence is not a pass).
"""

from __future__ import annotations

import argparse
import json
import sys

from . import engine, fix
from .checkers import CONTRADICTED, SHAPE, BadExpected, check
from .claims import KINDS, Claim, pin
from .engine import shown
from .ledger import Ledger
from .model import ModelError, make_runner
from .safefs import read_text
from .transport import NoAccess


def _err(msg: str) -> int:
    print(f"aletheia: {shown(msg)}", file=sys.stderr)
    return 2


def _claim(d: object) -> Claim:
    """A claim record from state on disk, validated before it is trusted with anything."""
    fields = {"source": str, "line": int, "quote": str, "kind": str, "target": str, "origin": str, "id": str}
    if (not isinstance(d, dict) or "expected" not in d
            or any(not isinstance(d.get(k), t) or (t is int and isinstance(d.get(k), bool)) for k, t in fields.items())):
        raise ValueError("malformed claim record")
    return Claim(**{k: d[k] for k in (*fields, "expected")})


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="aletheia", description="Your agent's memory, held against the world.")
    ap.add_argument("--config", help="aletheia.toml (default: ./aletheia.toml or $ALETHEIA_CONFIG)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("scan")
    s.add_argument("--apply", action="store_true", help="rewrite contradicted lines, with a marker")
    s.add_argument("--no-model", action="store_true", help="check pinned claims only")
    s.add_argument("--json", action="store_true")
    sub.add_parser("list")
    a = sub.add_parser("apply"); a.add_argument("ids", nargs="*")
    p = sub.add_parser("pin"); p.add_argument("id")
    args = ap.parse_args(argv)
    try:
        cfg = engine.load_config(args.config)
    except engine.ConfigError as e:
        return _err(str(e))

    if args.cmd == "scan":
        try:
            runner = None if args.no_model else make_runner(cfg.model_cfg, cfg.mode, cfg.transport)
        except (ValueError, NoAccess) as e:
            return _err(str(e))
        try:
            run = engine.scan(cfg, runner, apply_fixes=True if args.apply else None)
        except RuntimeError as e:   # ModelError, or a third-party runner's failure.
            # Extraction comes first: a failed reading checks nothing.
            return _err(f"reading memory with the model failed, nothing was checked: {e}")
        sys.stdout.write(json.dumps(run, indent=1, ensure_ascii=False) + "\n" if args.json else engine.report(run))
        return engine.outcome(run)

    if args.cmd == "list":
        st = [f for f in Ledger(cfg.state / "ledger.jsonl").state().values() if f["status"] == "open"]
        for f in st:
            c, v = f["claim"], f["verdict"]
            print(f"○ [{shown(f['id'])}] {shown(c.get('kind'))} {shown(c.get('target'))} "
                  f"({shown(c.get('source'))}:{shown(c.get('line'))})\n    {shown(v.get('observed'))}")
        print(f"{len(st)} open contradiction(s)")
        return 0

    if args.cmd == "apply":
        # A saved proposal is not authority to write: the claim must be an open finding,
        # and the API must STILL contradict it now. The world may have changed back.
        try:
            props = [p for p in fix.load(cfg.state / "proposals.json") if not args.ids or p.id in args.ids]
        except (ValueError, OSError) as e:
            return _err(str(e))
        ledger = Ledger(cfg.state / "ledger.jsonl")
        clients = engine._clients(cfg)
        code = 0
        for p in props:
            f = ledger.state().get(p.id)
            try:
                claim = _claim(f["claim"]) if f and f["status"] == "open" else None
            except ValueError:
                claim = None
            if claim is None:
                print(f"refused {shown(p.id)}: not an open finding", file=sys.stderr)
                code = 1
                continue
            v = check(claim, clients, cfg.context)
            if v.status != CONTRADICTED:
                print(f"refused {shown(p.id)}: the API no longer contradicts it ({shown(v.observed)}); "
                      "re-run the scan", file=sys.stderr)
                code = 1
                continue
            try:
                fix.apply(cfg.memory, cfg.state / "history", p)
                ledger.append({"event": "applied", "id": p.id})
                print(f"applied {shown(p.id)}: {shown(p.source)}:{p.line}")
            except fix.Refused as e:
                print(f"refused {shown(p.id)}: {shown(e)}", file=sys.stderr)
                code = 1
        return code

    if args.cmd == "pin":
        try:
            last = json.loads(read_text(cfg.state / "last-run.json") or "{}")
            hit = [r["claim"] for r in last.get("results", []) if isinstance(r, dict)
                   and isinstance(r.get("claim"), dict) and r["claim"].get("id") == args.id]
            if not hit:
                print(f"no claim {shown(args.id)} in the last run", file=sys.stderr)
                return 1
            claim = _claim(hit[0])
            if claim.kind not in KINDS:
                raise ValueError(f"unknown kind {claim.kind!r}")
            SHAPE[claim.kind](claim.expected)       # only a claim a checker can read is pinned
            pin(cfg.pinned, claim)
        except (ValueError, BadExpected, OSError) as e:
            print(f"cannot pin {shown(args.id)}: {shown(e)}", file=sys.stderr)
            return 1
        print(f"pinned {shown(args.id)} into {cfg.pinned.name}")
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
