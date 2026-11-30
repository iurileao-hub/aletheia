"""Fly.io Machines API checkers (https://fly.io/docs/machines/api/)."""

from __future__ import annotations

import re

from ..claims import Claim
from ..transport import Client, seg
from . import BadEvidence, BadTarget, Context, checker, unverifiable, verdict

# Fly app names: lowercase letters, digits, hyphens. Anything else read from memory is
# not looked up (the target comes from text, and text can be planted).
APP_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" + ("" if n == 1 else "s")


def _listing(client: Client, org: str):
    """The org's complete app list, or BadEvidence. Complete means: every entry readable
    and as many entries as the API says the org has."""
    lst = client.get(f"/v1/apps?org_slug={seg(org)}")
    body = lst.body if isinstance(lst.body, dict) else {}
    apps, total = body.get("apps"), body.get("total_apps")
    if lst.status != 200 or not isinstance(apps, list):
        raise BadEvidence(f'could not list the apps of org "{org}" ({lst.evidence})')
    names = [a.get("name") for a in apps if isinstance(a, dict) and isinstance(a.get("name"), str)]
    if len(names) != len(apps) or (total is not None and (not isinstance(total, int) or total != len(apps))):
        raise BadEvidence(f'the app list of org "{org}" is incomplete or malformed '
                          f"({len(apps)} entries, total_apps {total!r}); absence not proven")
    return set(names), lst


def _app(claim: Claim, client: Client, ctx: Context):
    """(True | False | None, evidence, why). False only with positive evidence of absence:
    the complete app list of the declared organization, without the app in it."""
    if not APP_NAME.fullmatch(claim.target):
        raise BadTarget(f'"{claim.target}" is not a valid Fly app name; not looked up')
    r = client.get(f"/v1/apps/{seg(claim.target)}")
    if r.status == 200:
        if not isinstance(r.body, dict) or r.body.get("name") != claim.target:
            return None, [r.evidence], "Fly answered 200 without this app's record; not evidence"
        return True, [r.evidence], ""
    if r.status != 404:
        return None, [r.evidence], f"unexpected status {r.status} from Fly"
    if not ctx.fly_org:
        return None, [r.evidence], ("404, but a 404 may only mean this token cannot see the app; "
                                    "declare [fly] org in aletheia.toml to prove absence")
    try:
        names, lst = _listing(client, ctx.fly_org)
    except BadEvidence as e:
        return None, [r.evidence], str(e)
    if claim.target in names:
        return None, [r.evidence, lst.evidence], "the app is listed but answered 404; inconsistent"
    return False, [r.evidence, f"{lst.evidence} ({_plural(len(names), 'app')}, \"{claim.target}\" not among them)"], ""


def _gone(claim: Claim, ctx: Context) -> str:
    return f'Fly app "{claim.target}" is not in org "{ctx.fly_org}"'


@checker("fly.app.exists")
def app_exists(claim: Claim, client: Client, ctx: Context, expected: bool):
    exists, ev, why = _app(claim, client, ctx)
    if exists is None:
        return unverifiable(claim, why, ev)
    observed = f'Fly app "{claim.target}" exists' if exists else _gone(claim, ctx)
    return verdict(claim, exists == expected, observed, ev, actual=exists)


def _machines(claim: Claim, client: Client, ctx: Context):
    exists, ev, why = _app(claim, client, ctx)
    if exists is None:
        return None, unverifiable(claim, why, ev), ev
    if not exists:
        # The claim presupposes the app. An app that is gone contradicts it outright:
        # "0 machines" and "does not exist" are different facts with different fixes.
        return None, verdict(claim, False, _gone(claim, ctx), ev), ev
    m = client.get(f"/v1/apps/{seg(claim.target)}/machines")
    ev = ev + [m.evidence]
    if m.status != 200 or not isinstance(m.body, list) or not all(isinstance(x, dict) for x in m.body):
        return None, unverifiable(claim, "could not list machines", ev), ev
    return m.body, None, ev


@checker("fly.app.machines")
def app_machines(claim: Claim, client: Client, ctx: Context, expected: dict):
    machines, early, ev = _machines(claim, client, ctx)
    if early:
        return early
    seen = {"count": len(machines), "started": sum(1 for x in machines if x.get("state") == "started")}
    ok = all(seen[k] == v for k, v in expected.items())
    return verdict(claim, ok, f'Fly app "{claim.target}" has {_plural(seen["count"], "machine")}, '
                              f'{seen["started"]} started', ev, actual={k: seen[k] for k in expected})


@checker("fly.app.region")
def app_region(claim: Claim, client: Client, ctx: Context, expected: str):
    machines, early, ev = _machines(claim, client, ctx)
    if early:
        return early
    regions = sorted({str(x.get("region")).lower() for x in machines if x.get("region")})
    if not regions:
        return unverifiable(claim, f'Fly app "{claim.target}" has no machines to read a region from', ev)
    return verdict(claim, expected in regions, f'Fly app "{claim.target}" machines run in {", ".join(regions)}', ev,
                   actual=regions[0] if len(regions) == 1 else None)
