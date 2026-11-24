"""GitHub REST API checkers."""

from __future__ import annotations

import re

from ..claims import Claim
from ..transport import Client, seg
from . import Context, checker, unverifiable, verdict

REPO = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/[A-Za-z0-9_.-]{1,100}")


def _repo(claim: Claim, client: Client, ctx: Context):
    """(body | None, evidence, why). body None + why "" = proven absent."""
    if claim.target.startswith("?/"):
        return None, [], f'repository owner unknown for "{claim.target}" (set [github] owner)'
    owner, _, name = claim.target.partition("/")
    if not REPO.fullmatch(claim.target) or name in (".", ".."):
        return None, [], f'"{claim.target}" is not a valid owner/name; not looked up'
    r = client.get(f"/repos/{seg(owner)}/{seg(name)}")
    if r.status == 200 and isinstance(r.body, dict):
        return r.body, [r.evidence], ""
    if r.status == 404:
        # GitHub answers 404 both for "no such repo" and "this token cannot see it".
        # Only an owner declared as fully visible turns a 404 into absence.
        if client.authenticated and owner.lower() in {o.lower() for o in ctx.github_full_owners}:
            return None, [r.evidence + f" (owner {owner} declared fully visible)"], ""
        return None, [r.evidence], ("404: the repository does not exist OR this token cannot see it "
                                    "(declare the owner in [github] full_owners to treat 404 as absence)")
    return None, [r.evidence], f"unexpected status {r.status} from GitHub"


def _absent(claim: Claim) -> str:
    return f'GitHub repository "{claim.target}" does not exist'


@checker("github.repo.exists")
def repo_exists(claim: Claim, client: Client, ctx: Context, expected: bool):
    body, ev, why = _repo(claim, client, ctx)
    if why:
        return unverifiable(claim, why, ev)
    exists = body is not None
    return verdict(claim, exists == expected,
                   f'GitHub repository "{claim.target}" exists' if exists else _absent(claim), ev)


def _field(name: str, describe, norm=lambda v: v):
    def fn(claim: Claim, client: Client, ctx: Context, expected):
        body, ev, why = _repo(claim, client, ctx)
        if why:
            return unverifiable(claim, why, ev)
        if body is None:
            return verdict(claim, False, _absent(claim), ev)
        value = body.get(name)
        return verdict(claim, norm(value) == expected, describe(claim.target, value), ev)
    return fn


checker("github.repo.visibility")(_field("visibility", lambda t, v: f'"{t}" is {v}',
                                         lambda v: str(v).lower()))
checker("github.repo.archived")(_field("archived", lambda t, v: f'"{t}" is {"archived" if v else "not archived"}'))
checker("github.repo.default_branch")(_field("default_branch", lambda t, v: f'"{t}" default branch is {v}'))
