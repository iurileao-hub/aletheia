"""GitHub REST API checkers."""

from __future__ import annotations

from ..claims import Claim
from ..transport import Client
from . import checker, unverifiable, verdict


def _repo(claim: Claim, client: Client):
    if claim.target.startswith("?/") or "/" not in claim.target:
        return None, unverifiable(claim, f'repository owner unknown for "{claim.target}" '
                                         "(set github_owner in aletheia.toml)")
    r = client.get(f"/repos/{claim.target}")
    if r.status == 200:
        return r, None
    if r.status == 404 and not r.authenticated:
        # Without a token GitHub answers 404 for private repos too: not evidence of absence.
        return None, unverifiable(claim, "404 without credentials: the repository may be private", [r.evidence])
    if r.status == 404:
        return None, "missing"
    return None, unverifiable(claim, f"unexpected status from GitHub", [r.evidence])


@checker("github.repo.exists")
def repo_exists(claim: Claim, client: Client):
    r, early = _repo(claim, client)
    if early == "missing":
        ev = [f"GET /repos/{claim.target} → 404"]
        return verdict(claim, claim.expected is False,
                       f'GitHub repository "{claim.target}" does not exist or this token cannot see it', ev)
    if early:
        return early
    return verdict(claim, bool(claim.expected), f'GitHub repository "{claim.target}" exists', [r.evidence])


def _field(name: str, describe):
    def fn(claim: Claim, client: Client):
        r, early = _repo(claim, client)
        if early == "missing":
            return verdict(claim, False, f'GitHub repository "{claim.target}" does not exist or this token cannot see it',
                           [f"GET /repos/{claim.target} → 404"])
        if early:
            return early
        value = r.body.get(name)
        return verdict(claim, value == claim.expected, describe(claim.target, value), [r.evidence])
    return fn


checker("github.repo.visibility")(_field("visibility", lambda t, v: f'"{t}" is {v}'))
checker("github.repo.archived")(_field("archived", lambda t, v: f'"{t}" is {"archived" if v else "not archived"}'))
checker("github.repo.default_branch")(_field("default_branch", lambda t, v: f'"{t}" default branch is {v}'))
