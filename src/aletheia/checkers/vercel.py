"""Vercel REST API checkers (https://vercel.com/docs/rest-api).

Same evidence discipline as the other checkers. A 404 from Vercel
means "not in the scope this token sees" (account or team), so it is absence only when
the scope is declared complete ([vercel] full = true).

Endpoints (Vercel OpenAPI, checked 2026-11-30):
  GET /v9/projects/{idOrName}   name, id, link {type, org, repo, productionBranch}
  GET /v4/aliases/{idOrAlias}   alias, projectId: a *.vercel.app host or a custom domain
Both take ?teamId= when the projects live in a team.
"""

from __future__ import annotations

import re

from ..claims import Claim
from ..transport import Client, seg
from . import BadEvidence, BadTarget, Context, checker, unverifiable, verdict

# Project names: lowercase letters, digits, '.', '_', '-' (up to 100); or a project id.
PROJECT = re.compile(r"(?:prj_[A-Za-z0-9]{8,64}|[a-z0-9][a-z0-9._-]{0,99})")
HOST = re.compile(r"(?=.{1,253}$)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+")
TEAM = re.compile(r"team_[A-Za-z0-9]{8,64}")


def _q(ctx: Context) -> str:
    if not ctx.vercel_team:
        return ""
    if not TEAM.fullmatch(ctx.vercel_team):
        raise BadTarget(f'[vercel] team "{ctx.vercel_team}" is not a team id (team_...); not used')
    return f"?teamId={seg(ctx.vercel_team)}"


def _absent_or_unknown(r, ctx: Context, what: str):
    if r.status == 404 and ctx.vercel_full:
        return False, [r.evidence + " (scope declared complete)"], ""
    if r.status == 404:
        return None, [r.evidence], (f"404: {what} does not exist OR is outside this token's scope "
                                    "(declare [vercel] full = true to treat 404 as absence)")
    return None, [r.evidence], f"unexpected status {r.status} from Vercel"


def _project(claim: Claim, client: Client, ctx: Context):
    """(body | None, evidence, why). body None + why "" = proven absent."""
    if not PROJECT.fullmatch(claim.target):
        raise BadTarget(f'"{claim.target}" is not a valid Vercel project name or id; not looked up')
    r = client.get(f"/v9/projects/{seg(claim.target)}{_q(ctx)}")
    if r.status == 200:
        b = r.body if isinstance(r.body, dict) else {}
        if claim.target not in (b.get("name"), b.get("id")):
            return None, [r.evidence], "Vercel answered 200 without this project's record; not evidence"
        return b, [r.evidence], ""
    found, ev, why = _absent_or_unknown(r, ctx, f'project "{claim.target}"')
    return None, ev, why


def _gone(claim: Claim) -> str:
    return f'Vercel project "{claim.target}" does not exist in this scope'


@checker("vercel.project.exists")
def project_exists(claim: Claim, client: Client, ctx: Context, expected: bool):
    body, ev, why = _project(claim, client, ctx)
    if why:
        return unverifiable(claim, why, ev)
    exists = body is not None
    return verdict(claim, exists == expected,
                   f'Vercel project "{claim.target}" exists' if exists else _gone(claim), ev, actual=exists)


def _link(body: dict) -> dict | None:
    link = body.get("link")
    if link is None:
        return None
    if not isinstance(link, dict):
        raise BadEvidence("Vercel reported a project link that is not an object")
    return link


@checker("vercel.project.git_repo")
def project_git_repo(claim: Claim, client: Client, ctx: Context, expected: str):
    body, ev, why = _project(claim, client, ctx)
    if why:
        return unverifiable(claim, why, ev)
    if body is None:
        return verdict(claim, False, _gone(claim), ev)
    link = _link(body)
    if link is None:
        return verdict(claim, False, f'"{claim.target}" is not linked to a Git repository', ev, actual=None)
    org, repo = link.get("org"), link.get("repo")
    if not (isinstance(org, str) and isinstance(repo, str) and org and repo):
        raise BadEvidence(f'Vercel did not report the linked repository of "{claim.target}"')
    actual = f"{org}/{repo}".lower()
    return verdict(claim, actual == expected, f'"{claim.target}" deploys from {org}/{repo}', ev, actual=actual)


@checker("vercel.project.production_branch")
def project_production_branch(claim: Claim, client: Client, ctx: Context, expected: str):
    body, ev, why = _project(claim, client, ctx)
    if why:
        return unverifiable(claim, why, ev)
    if body is None:
        return verdict(claim, False, _gone(claim), ev)
    link = _link(body)
    branch = (link or {}).get("productionBranch")
    if link is None:
        return verdict(claim, False, f'"{claim.target}" is not linked to a Git repository', ev, actual=None)
    if not isinstance(branch, str) or not branch:
        raise BadEvidence(f'Vercel did not report the production branch of "{claim.target}"')
    return verdict(claim, branch == expected, f'"{claim.target}" deploys production from {branch}', ev,
                   actual=branch)


@checker("vercel.alias.exists")
def alias_exists(claim: Claim, client: Client, ctx: Context, expected: bool):
    host = claim.target.lower()
    if not HOST.fullmatch(host):
        raise BadTarget(f'"{claim.target}" is not a valid host name; not looked up')
    r = client.get(f"/v4/aliases/{seg(host)}{_q(ctx)}")
    if r.status == 200:
        b = r.body if isinstance(r.body, dict) else {}
        if not isinstance(b.get("alias"), str) or b["alias"].lower() != host:
            return unverifiable(claim, "Vercel answered 200 without this alias's record; not evidence", [r.evidence])
        return verdict(claim, expected is True, f'"{host}" is a Vercel alias of this scope', [r.evidence], actual=True)
    found, ev, why = _absent_or_unknown(r, ctx, f'alias "{host}"')
    if why:
        return unverifiable(claim, why, ev)
    return verdict(claim, expected is False, f'"{host}" is not a Vercel alias in this scope', ev, actual=False)
