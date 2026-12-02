"""Checkers: one function per claim kind, (Claim, Client, Context) → Verdict.

Every checker follows the same evidence discipline as the auditor it descends from:

  confirmed     the API answered and the answer matches the claim
  contradicted  the API answered and the answer is different
  unverifiable  we could not see: no credentials, a 404 that may only mean "no access",
                an unknown kind, an ambiguous target, an expected value we cannot read.
                NEVER reported as contradicted.

The third bucket is the important one. Absence observed without access is not absence
in the world. "Does not exist" is only reported with POSITIVE evidence of absence: a
complete listing of a scope the token is known to see (Fly: the apps of a declared
organization; GitHub: an owner declared as fully visible, when the token's scopes do not
contradict it; Supabase: the project list, when declared complete).
An answer that lacks what the verdict needs (a missing field, a short listing) is
unverifiable too: a malformed 200 is not evidence.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable

from ..claims import Claim
from ..transport import Client, NoAccess

CONFIRMED, CONTRADICTED, UNVERIFIABLE = "confirmed", "contradicted", "unverifiable"


@dataclass
class Verdict:
    claim_id: str
    status: str
    observed: str
    evidence: list[str] = field(default_factory=list)
    # What the API showed, in the claim's own shape (the value a corrected pin would
    # expect), or None when there is no single such value (the subject is gone, several
    # regions). It comes from the API answer, never from the model.
    actual: Any = None
    checked_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat(timespec="seconds"))

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class Context:
    """What the person running Aletheia declares about the reach of their access."""
    fly_org: str = ""                                          # complete app listing comes from here
    github_full_owners: list[str] = field(default_factory=list)  # token sees every repo of these owners
    supabase_full: bool = False      # the token's project list covers every project memory can name
    vercel_team: str = ""            # team_... the projects live in ("" = the token's personal scope)
    vercel_full: bool = False        # the token sees every project and alias of that scope


class BadTarget(ValueError):
    """A target read from memory that is not looked up (not a valid name for the service)."""


class BadEvidence(ValueError):
    """The API answered, but not with what a verdict needs (missing field, wrong type,
    incomplete listing). Never a verdict: unverifiable."""


Checker = Callable[[Claim, Client, Context, Any], Verdict]
REGISTRY: dict[str, Checker] = {}


def checker(kind: str):
    def deco(fn: Checker) -> Checker:
        REGISTRY[kind] = fn
        return fn
    return deco


def verdict(claim: Claim, ok: bool, observed: str, evidence: list[str], actual: Any = None) -> Verdict:
    return Verdict(claim.id, CONFIRMED if ok else CONTRADICTED, observed, evidence, actual=actual)


def unverifiable(claim: Claim, why: str, evidence: list[str] | None = None) -> Verdict:
    return Verdict(claim.id, UNVERIFIABLE, why, evidence or [])


# ─── expected values: one shape per kind ──────────────────────────────────

class BadExpected(ValueError):
    pass


def _bool(v: Any) -> bool:
    if isinstance(v, bool):
        return v
    if isinstance(v, str) and v.strip().lower() in ("true", "false"):
        return v.strip().lower() == "true"
    raise BadExpected(f"expected a boolean, got {v!r}")


def _int(v: Any) -> int:
    if isinstance(v, bool):
        raise BadExpected(f"expected a number, got {v!r}")
    try:
        return int(str(v).strip())
    except ValueError:
        raise BadExpected(f"expected a number, got {v!r}") from None


def _word(v: Any, allowed: tuple[str, ...] | None = None) -> str:
    if not isinstance(v, str) or not v.strip():
        raise BadExpected(f"expected a word, got {v!r}")
    w = v.strip().lower()
    if allowed and w not in allowed:
        raise BadExpected(f"expected one of {', '.join(allowed)}, got {v!r}")
    return w


def _machines(v: Any) -> dict[str, int]:
    if not isinstance(v, dict):
        return {"count": _int(v)}
    if not v or set(v) - {"count", "started"}:
        raise BadExpected(f"expected {{count, started}}, got {v!r}")
    return {k: _int(x) for k, x in v.items()}


def _slug(v: Any) -> str:
    """owner/repo, case-insensitive."""
    w = _word(v)
    owner, _, name = w.partition("/")
    if not owner or not name or "/" in name:
        raise BadExpected(f"expected owner/repo, got {v!r}")
    return w


SHAPE: dict[str, Callable[[Any], Any]] = {
    "fly.app.exists": _bool, "fly.app.machines": _machines, "fly.app.region": _word,
    "github.repo.exists": _bool, "github.repo.archived": _bool,
    "github.repo.visibility": lambda v: _word(v, ("public", "private", "internal")),
    "github.repo.default_branch": lambda v: v.strip() if isinstance(v, str) and v.strip() else _word(v),
    "supabase.project.exists": _bool, "supabase.project.region": _word,
    "supabase.project.status": lambda v: _word(v, ("active", "paused", "starting", "stopping")),
    "vercel.project.exists": _bool, "vercel.alias.exists": _bool,
    "vercel.project.git_repo": lambda v: _slug(v),
    "vercel.project.production_branch": lambda v: v.strip() if isinstance(v, str) and v.strip() else _word(v),
}


def check(claim: Claim, clients: dict[str, Client | NoAccess], ctx: Context | None = None) -> Verdict:
    ctx = ctx or Context()
    fn = REGISTRY.get(claim.kind)
    if fn is None:
        return unverifiable(claim, f"no checker for kind {claim.kind!r}")
    try:
        expected = SHAPE[claim.kind](claim.expected)
    except BadExpected as e:
        return unverifiable(claim, f"cannot read the expected value: {e}")
    client = clients.get(claim.provider)
    if client is None or isinstance(client, NoAccess):
        return unverifiable(claim, str(client) if client else f"{claim.provider}: not configured")
    try:
        return fn(claim, client, ctx, expected)
    except (NoAccess, BadTarget, BadEvidence) as e:
        return unverifiable(claim, str(e))
    except Exception as e:       # a checker bug must not take the scan down, nor print a value
        return unverifiable(claim, f"checker error ({type(e).__name__})")


from . import fly, github, supabase, vercel  # noqa: E402,F401  (register the checkers)
