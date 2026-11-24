"""GitHub REST API checkers."""

from __future__ import annotations

from ..claims import Claim
import re

from ..transport import Client, seg
from . import checker, unverifiable, verdict

REPO = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/[A-Za-z0-9_.-]{1,100}$")


def _repo(claim: Claim, client: Client):
    if claim.target.startswith("?/") or "/" not in claim.target:
        return None, unverifiable(claim, f'repository owner unknown for "{claim.target}" '
                                         "(set github_owner in aletheia.toml)")
    owner, _, name = claim.target.partition("/")
    if not REPO.match(claim.target) or name in (".", ".."):
        return None, unverifiable(claim, f'"{claim.target}" is not a valid owner/name; not looked up')
    r = client.get(f"/repos/{seg(owner)}/{seg(name)}")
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
