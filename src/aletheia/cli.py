"""aletheia — hold an agent's memory against the world.

    aletheia scan [--apply] [--no-model] [--json]   read, check, report
    aletheia list                                   open contradictions
    aletheia apply [ID ...]                         apply saved proposals (with a marker)
    aletheia pin ID                                 declare a claim: checked without the model from now on
"""

from __future__ import annotations

import argparse
import json
import sys

from . import engine, fix
from .claims import Claim, pin
from .ledger import Ledger
from .model import claude_runner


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
        print(f"aletheia: {e}", file=sys.stderr)
        return 2

    if args.cmd == "scan":
        runner = None if args.no_model else claude_runner(cfg.model, cfg.effort)
        run = engine.scan(cfg, runner, apply_fixes=True if args.apply else None)
        sys.stdout.write(json.dumps(run, indent=1, ensure_ascii=False) + "\n" if args.json else engine.report(run))
        return 1 if any(r["verdict"]["status"] == "contradicted" for r in run["results"]) else 0

    if args.cmd == "list":
        st = [f for f in Ledger(cfg.state / "ledger.jsonl").state().values() if f["status"] == "open"]
        for f in st:
            c, v = f["claim"], f["verdict"]
            print(f"○ [{f['id']}] {c['kind']} {c['target']} ({c['source']}:{c['line']})\n    {v['observed']}")
        print(f"{len(st)} open contradiction(s)")
        return 0

    if args.cmd == "apply":
        props = [p for p in fix.load(cfg.state / "proposals.json") if not args.ids or p.id in args.ids]
        code = 0
        for p in props:
            try:
                fix.apply(cfg.memory, cfg.state / "history", p)
                Ledger(cfg.state / "ledger.jsonl").append({"event": "applied", "id": p.id})
                print(f"applied {p.id}: {p.source}:{p.line}")
            except fix.Refused as e:
                print(f"refused {p.id}: {e}", file=sys.stderr)
                code = 1
        return code

    if args.cmd == "pin":
        last = json.loads((cfg.state / "last-run.json").read_text())
        hit = [r["claim"] for r in last["results"] if r["claim"]["id"] == args.id]
        if not hit:
            print(f"no claim {args.id} in the last run", file=sys.stderr)
            return 1
        try:
            pin(cfg.pinned, Claim(**hit[0]))
        except ValueError as e:
            print(f"cannot pin {args.id}: {e}", file=sys.stderr)
            return 1
        print(f"pinned {args.id} into {cfg.pinned.name}")
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
