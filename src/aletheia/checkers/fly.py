"""Fly.io Machines API checkers (https://fly.io/docs/machines/api/)."""

from __future__ import annotations

from ..claims import Claim
import re

from ..transport import Client, seg
from . import checker, unverifiable, verdict

# Fly app names: lowercase letters, digits, hyphens. Anything else read from memory is
# not looked up (the target comes from text, and text can be planted).
APP_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")


class BadTarget(ValueError):
    pass


def _app(claim: Claim, client: Client):
    if not APP_NAME.match(claim.target):
        raise BadTarget(f'"{claim.target}" is not a valid Fly app name; not looked up')
    r = client.get(f"/v1/apps/{seg(claim.target)}")
    if r.status == 200:
        return True, r
    if r.status == 404:
        return False, r
    return None, r


def _missing(claim: Claim, r) -> str:
    # A Fly token only sees its own organization(s): say so in the observation.
    return f'Fly app "{claim.target}" does not exist in the organizations this token can see'


@checker("fly.app.exists")
def app_exists(claim: Claim, client: Client):
    exists, r = _app(claim, client)
    if exists is None:
        return unverifiable(claim, f"unexpected status from Fly", [r.evidence])
    observed = f'Fly app "{claim.target}" exists' if exists else _missing(claim, r)
    return verdict(claim, exists == bool(claim.expected), observed, [r.evidence])


def _machines(claim: Claim, client: Client):
    exists, r = _app(claim, client)
    if exists is None:
        return None, unverifiable(claim, "unexpected status from Fly", [r.evidence]), [r.evidence]
    if not exists:
        # The claim presupposes the app. An app that is gone contradicts it outright:
        # "0 machines" and "does not exist" are different facts with different fixes.
        return None, verdict(claim, False, _missing(claim, r), [r.evidence]), [r.evidence]
    m = client.get(f"/v1/apps/{seg(claim.target)}/machines")
    if m.status != 200 or not isinstance(m.body, list):
        return None, unverifiable(claim, "could not list machines", [r.evidence, m.evidence]), []
    return m.body, None, [r.evidence, m.evidence]


@checker("fly.app.machines")
def app_machines(claim: Claim, client: Client):
    machines, early, ev = _machines(claim, client)
    if early:
        return early
    total = len(machines)
    started = sum(1 for x in machines if x.get("state") == "started")
    exp = claim.expected if isinstance(claim.expected, dict) else {"count": claim.expected}
    ok = all((k != "count" or v == total) and (k != "started" or v == started) for k, v in exp.items())
    return verdict(claim, ok, f'Fly app "{claim.target}" has {total} machine(s), {started} started', ev)


@checker("fly.app.region")
def app_region(claim: Claim, client: Client):
    machines, early, ev = _machines(claim, client)
    if early:
        return early
    regions = sorted({x.get("region") for x in machines if x.get("region")})
    if not regions:
        return unverifiable(claim, f'Fly app "{claim.target}" has no machines to read a region from', ev)
    ok = str(claim.expected) in regions
    return verdict(claim, ok, f'Fly app "{claim.target}" machines run in {", ".join(regions)}', ev)
