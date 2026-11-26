"""Append-only ledger of contradictions. State is derived by replay.

Unlike a model-based auditor, Aletheia's verdicts come from API calls, so a finding MAY
close itself: when a re-check confirms the claim (the world or the memory was fixed), or
when the claim's line is gone from memory. Re-execution is the proof. What can never close
a finding is the model changing its mind: the model only reads.

Each run in which an open claim is seen again records where it is now ("seen"), so the
"is the line gone?" test always looks for the line as it currently reads, not as it read
when the finding opened.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from .safefs import append_line, read_text


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Ledger:
    def __init__(self, path: Path):
        self.path = path
        self._state: dict[str, dict] | None = None

    def append(self, ev: dict) -> None:
        ev = {"ts": now_iso(), **ev}
        append_line(self.path, json.dumps(ev, ensure_ascii=False) + "\n")
        if self._state is not None:
            self._apply(self._state, ev)

    @staticmethod
    def _apply(out: dict[str, dict], ev: dict) -> None:
        if not isinstance(ev, dict) or not isinstance(ev.get("id"), str) or "ts" not in ev:
            return                # one malformed line must not take down the rest
        i, kind = ev["id"], ev.get("event")
        if kind == "opened" and isinstance(ev.get("claim"), dict) and (i not in out or out[i]["status"] == "closed"):
            out[i] = {**ev, "status": "open", "opened_at": ev["ts"]}
        elif kind == "closed" and i in out:
            out[i].update(status="closed", closed_at=ev["ts"], reason=ev.get("reason", ""))
        elif kind == "applied" and i in out:
            out[i]["applied_at"] = ev["ts"]
        elif kind == "seen" and i in out and isinstance(ev.get("claim"), dict):
            out[i]["claim"] = {**out[i]["claim"], **{k: ev["claim"][k] for k in ("line", "quote") if k in ev["claim"]}}

    def state(self) -> dict[str, dict]:
        if self._state is None:
            out: dict[str, dict] = {}
            for line in (read_text(self.path) or "").splitlines():
                try:
                    self._apply(out, json.loads(line))
                except json.JSONDecodeError:
                    continue
            self._state = out
        return self._state

    def open(self, claim: dict, verdict: dict) -> bool:
        st = self.state()
        if claim["id"] in st and st[claim["id"]]["status"] == "open":
            return False
        self.append({"event": "opened", "id": claim["id"], "claim": claim, "verdict": verdict})
        return True

    def seen(self, claim: dict) -> None:
        f = self.state().get(claim["id"])
        if f and f["status"] == "open" and (f["claim"].get("line"), f["claim"].get("quote")) != (claim["line"], claim["quote"]):
            self.append({"event": "seen", "id": claim["id"], "claim": {"line": claim["line"], "quote": claim["quote"]}})

    def close(self, id_: str, reason: str) -> None:
        self.append({"event": "closed", "id": id_, "reason": reason})
