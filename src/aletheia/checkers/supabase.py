"""Supabase Management API checkers (https://supabase.com/docs/reference/api).

The project list returned for an access token covers every organization the token's
user belongs to, so a name absent from a successful listing is absent within that reach.
"""

from __future__ import annotations

import re

from ..claims import Claim
from ..transport import Client
from . import Context, checker, unverifiable, verdict

# Management API status → the words memory uses.
STATUS = {"ACTIVE_HEALTHY": "active", "INACTIVE": "paused", "PAUSING": "paused",
          "COMING_UP": "starting", "RESTORING": "starting", "GOING_DOWN": "stopping"}


def _slug(s: str) -> str:
    return re.sub(r"[\s_]+", "-", s.strip().lower())


def _project(claim: Claim, client: Client):
    r = client.get("/v1/projects")
    if r.status != 200 or not isinstance(r.body, list):
        return None, unverifiable(claim, "could not list Supabase projects", [r.evidence]), r
    t = _slug(claim.target)
    hits = [p for p in r.body if isinstance(p, dict)
            and (str(p.get("id", "")).lower() == t or _slug(str(p.get("name", ""))) == t)]
    if len(hits) > 1:
        return None, unverifiable(claim, f'"{claim.target}" matches {len(hits)} projects', [r.evidence]), r
    return (hits[0] if hits else None), None, r


def _absent(claim: Claim) -> str:
    return f'no Supabase project "{claim.target}" in the organizations this token can see'


@checker("supabase.project.exists")
def project_exists(claim: Claim, client: Client, ctx: Context, expected: bool):
    p, early, r = _project(claim, client)
    if early:
        return early
    observed = f'Supabase project "{claim.target}" exists ({p.get("id")})' if p else _absent(claim)
    return verdict(claim, (p is not None) == expected, observed, [r.evidence])


@checker("supabase.project.status")
def project_status(claim: Claim, client: Client, ctx: Context, expected: str):
    p, early, r = _project(claim, client)
    if early:
        return early
    if p is None:
        return verdict(claim, False, _absent(claim), [r.evidence])
    raw = str(p.get("status", "?"))
    word = STATUS.get(raw, raw.lower())
    return verdict(claim, word == expected, f'Supabase project "{claim.target}" is {word} ({raw})', [r.evidence])


@checker("supabase.project.region")
def project_region(claim: Claim, client: Client, ctx: Context, expected: str):
    p, early, r = _project(claim, client)
    if early:
        return early
    if p is None:
        return verdict(claim, False, _absent(claim), [r.evidence])
    region = str(p.get("region", "")).lower()
    return verdict(claim, region == expected, f'Supabase project "{claim.target}" is in {region}', [r.evidence])
