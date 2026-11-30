"""Supabase Management API checkers (https://supabase.com/docs/reference/api).

The project list returned for an access token covers the organizations the token's user
belongs to. Memory can name a project in an organization the user is NOT in, so absence
from the list is absence only when the person running Aletheia declares the list complete
(``[supabase] full = true``). Without it, "not listed" is unverifiable.
"""

from __future__ import annotations

import re

from ..claims import Claim
from ..transport import Client
from . import BadEvidence, BadTarget, Context, checker, unverifiable, verdict

# Management API status → the words memory uses. Anything else is not guessed.
STATUS = {"ACTIVE_HEALTHY": "active", "ACTIVE_UNHEALTHY": "active", "INACTIVE": "paused",
          "PAUSING": "paused", "COMING_UP": "starting", "RESTORING": "starting",
          "GOING_DOWN": "stopping"}
TARGET = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")


def _slug(s: str) -> str:
    return re.sub(r"[\s_]+", "-", s.strip().lower())


def _project(claim: Claim, client: Client, ctx: Context):
    t = _slug(claim.target)
    if not TARGET.fullmatch(t):
        raise BadTarget(f'"{claim.target}" is not a Supabase project name or ref; not looked up')
    r = client.get("/v1/projects")
    if r.status != 200 or not isinstance(r.body, list) or not all(isinstance(p, dict) for p in r.body):
        return None, unverifiable(claim, "could not list Supabase projects", [r.evidence]), r
    hits = [p for p in r.body if str(p.get("id", "")).lower() == t or _slug(str(p.get("name", ""))) == t]
    if len(hits) > 1:
        return None, unverifiable(claim, f'"{claim.target}" matches {len(hits)} projects', [r.evidence]), r
    if not hits and not ctx.supabase_full:
        return None, unverifiable(claim, f'"{claim.target}" is not in the project list this token sees, '
                                         "which may not be every project (declare [supabase] full = true "
                                         "to treat that as absence)", [r.evidence]), r
    return (hits[0] if hits else None), None, r


def _absent(claim: Claim) -> str:
    return f'no Supabase project "{claim.target}" in the organizations this token can see'


@checker("supabase.project.exists")
def project_exists(claim: Claim, client: Client, ctx: Context, expected: bool):
    p, early, r = _project(claim, client, ctx)
    if early:
        return early
    observed = f'Supabase project "{claim.target}" exists ({p.get("id")})' if p else _absent(claim)
    return verdict(claim, (p is not None) == expected, observed, [r.evidence], actual=p is not None)


@checker("supabase.project.status")
def project_status(claim: Claim, client: Client, ctx: Context, expected: str):
    p, early, r = _project(claim, client, ctx)
    if early:
        return early
    if p is None:
        return verdict(claim, False, _absent(claim), [r.evidence])
    raw = p.get("status")
    if raw not in STATUS:
        raise BadEvidence(f'Supabase project "{claim.target}" reports status {raw!r}, which has no '
                          "agreed meaning here")
    word = STATUS[raw]
    return verdict(claim, word == expected, f'Supabase project "{claim.target}" is {word} ({raw})', [r.evidence],
                   actual=word)


@checker("supabase.project.region")
def project_region(claim: Claim, client: Client, ctx: Context, expected: str):
    p, early, r = _project(claim, client, ctx)
    if early:
        return early
    if p is None:
        return verdict(claim, False, _absent(claim), [r.evidence])
    region = p.get("region")
    if not isinstance(region, str) or not region:
        raise BadEvidence(f'Supabase did not report a region for "{claim.target}"')
    return verdict(claim, region.lower() == expected, f'Supabase project "{claim.target}" is in {region.lower()}',
                   [r.evidence], actual=region.lower())
