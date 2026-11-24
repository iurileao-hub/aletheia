"""Append-only ledger of contradictions. State is derived by replay.

Unlike a model-based auditor, Aletheia's verdicts come from API calls, so a finding MAY
close itself: when a re-check confirms the claim (the world or the memory was fixed), or
when the claim is gone from memory. Re-execution is the proof. What can never close a
finding is the model changing its mind: the model only reads.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Ledger:
    def __init__(self, path: Path):
        self.path = path

    def append(self, ev: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": now_iso(), **ev}, ensure_ascii=False) + "\n")

    def state(self) -> dict[str, dict]:
        out: dict[str, dict] = {}
        if not self.path.exists():
            return out
        for line in self.path.read_text(encoding="utf-8").splitlines():
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(ev, dict) or not ev.get("id") or "ts" not in ev:
                continue          # one malformed line must not take down the rest
            i = ev.get("id")
            if ev.get("event") == "opened" and isinstance(ev.get("claim"), dict) and (i not in out or out[i]["status"] == "closed"):
                out[i] = {**ev, "status": "open", "opened_at": ev["ts"]}
            elif ev.get("event") == "closed" and i in out:
                out[i].update(status="closed", closed_at=ev["ts"], reason=ev.get("reason", ""))
            elif ev.get("event") == "applied" and i in out:
                out[i]["applied_at"] = ev["ts"]
        return out

    def open(self, claim: dict, verdict: dict) -> bool:
        st = self.state()
        if claim["id"] in st and st[claim["id"]]["status"] == "open":
            return False
        self.append({"event": "opened", "id": claim["id"], "claim": claim, "verdict": verdict})
        return True

    def close(self, id_: str, reason: str) -> None:
        self.append({"event": "closed", "id": id_, "reason": reason})
