"""Supabase Management API checkers (https://supabase.com/docs/reference/api)."""

from __future__ import annotations

from ..claims import Claim
from ..transport import Client
from . import checker, unverifiable, verdict

# Management API status → the words memory uses.
STATUS = {"ACTIVE_HEALTHY": "active", "INACTIVE": "paused", "PAUSING": "paused",
          "COMING_UP": "starting", "RESTORING": "starting", "GOING_DOWN": "stopping"}


def _project(claim: Claim, client: Client):
    r = client.get("/v1/projects")
    if r.status != 200 or not isinstance(r.body, list):
        return None, unverifiable(claim, "could not list Supabase projects", [r.evidence]), r
    t = claim.target.lower()
    hits = [p for p in r.body if p.get("id", "").lower() == t or p.get("name", "").lower() == t]
    if len(hits) > 1:
        return None, unverifiable(claim, f'"{claim.target}" matches {len(hits)} projects', [r.evidence]), r
    return (hits[0] if hits else None), None, r


@checker("supabase.project.exists")
def project_exists(claim: Claim, client: Client):
    p, early, r = _project(claim, client)
    if early:
        return early
    observed = (f'Supabase project "{claim.target}" exists ({p.get("id")})' if p else
                f'no Supabase project named "{claim.target}" in the organizations this token can see')
    return verdict(claim, (p is not None) == bool(claim.expected), observed, [r.evidence])


@checker("supabase.project.status")
def project_status(claim: Claim, client: Client):
    p, early, r = _project(claim, client)
    if early:
        return early
    if p is None:
        return verdict(claim, False, f'no Supabase project named "{claim.target}"', [r.evidence])
    raw = p.get("status", "?")
    word = STATUS.get(raw, raw.lower())
    return verdict(claim, word == str(claim.expected).lower(),
                   f'Supabase project "{claim.target}" is {word} ({raw})', [r.evidence])


@checker("supabase.project.region")
def project_region(claim: Claim, client: Client):
    p, early, r = _project(claim, client)
    if early:
        return early
    if p is None:
        return verdict(claim, False, f'no Supabase project named "{claim.target}"', [r.evidence])
    return verdict(claim, p.get("region") == claim.expected,
                   f'Supabase project "{claim.target}" is in {p.get("region")}', [r.evidence])
