"""Checkers: one function per claim kind, Claim + Client → Verdict.

Every checker follows the same evidence discipline as the auditor it descends from:

  confirmed     the API answered and the answer matches the claim
  contradicted  the API answered and the answer is different
  unverifiable  we could not see: no credentials, a 404 that may only mean "no access",
                an unknown kind, an ambiguous target. NEVER reported as contradicted.

The third bucket is the important one. Absence observed without access is not absence
in the world; collapsing "I could not see it" into "it is not there" manufactures exactly
the false confidence this tool exists to remove.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Callable

from ..claims import Claim
from ..transport import Client, NoAccess

CONFIRMED, CONTRADICTED, UNVERIFIABLE = "confirmed", "contradicted", "unverifiable"


@dataclass
class Verdict:
    claim_id: str
    status: str
    observed: str
    evidence: list[str] = field(default_factory=list)
    checked_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat(timespec="seconds"))

    def to_dict(self) -> dict:
        return asdict(self)


Checker = Callable[[Claim, Client], Verdict]
REGISTRY: dict[str, Checker] = {}


def checker(kind: str):
    def deco(fn: Checker) -> Checker:
        REGISTRY[kind] = fn
        return fn
    return deco


def verdict(claim: Claim, ok: bool, observed: str, evidence: list[str]) -> Verdict:
    return Verdict(claim.id, CONFIRMED if ok else CONTRADICTED, observed, evidence)


def unverifiable(claim: Claim, why: str, evidence: list[str] | None = None) -> Verdict:
    return Verdict(claim.id, UNVERIFIABLE, why, evidence or [])


def check(claim: Claim, clients: dict[str, Client | NoAccess]) -> Verdict:
    fn = REGISTRY.get(claim.kind)
    if fn is None:
        return unverifiable(claim, f"no checker for kind {claim.kind!r}")
    client = clients.get(claim.provider)
    if client is None or isinstance(client, NoAccess):
        return unverifiable(claim, str(client) if client else f"{claim.provider}: not configured")
    try:
        return fn(claim, client)
    except NoAccess as e:
        return unverifiable(claim, str(e))
    except ValueError as e:      # includes fly.BadTarget
        return unverifiable(claim, str(e))


from . import fly, github, supabase  # noqa: E402,F401  (register the checkers)
