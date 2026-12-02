"""GitHub REST API checkers."""

from __future__ import annotations

import re

from ..claims import Claim
from ..transport import Client, seg
from . import BadEvidence, BadTarget, Context, checker, unverifiable, verdict

REPO = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/[A-Za-z0-9_.-]{1,100}")


def _scopes_hide_private(headers: dict) -> str:
    """A classic or OAuth token reports its scopes on every response. Without `repo`, it
    cannot see private repositories, so "owner fully visible" is false for this token
    whatever the config says. Fine-grained tokens send no such header: the declaration
    is then trusted as written."""
    raw = headers.get("x-oauth-scopes")
    if raw is None:
        return ""
    scopes = {s.strip() for s in raw.split(",") if s.strip()}
    return "" if "repo" in scopes else (raw.strip() or "none")


def _repo(claim: Claim, client: Client, ctx: Context):
    """(body | None, evidence, why). body None + why "" = proven absent."""
    if claim.target.startswith("?/"):
        return None, [], f'repository owner unknown for "{claim.target}" (set [github] owner)'
    owner, _, name = claim.target.partition("/")
    if not REPO.fullmatch(claim.target) or name in (".", ".."):
        raise BadTarget(f'"{claim.target}" is not a valid owner/name; not looked up')
    r = client.get(f"/repos/{seg(owner)}/{seg(name)}")
    if r.status == 200:
        full = r.body.get("full_name") if isinstance(r.body, dict) else None
        if not isinstance(full, str):
            return None, [r.evidence], "GitHub answered 200 without a repository record; not evidence"
        if full.lower() != claim.target.lower():
            return None, [r.evidence], f'GitHub answered for "{full}": renamed or transferred'
        return r.body, [r.evidence], ""
    if r.status in (301, 302, 307, 308):
        return None, [r.evidence], "GitHub redirects this name: the repository was renamed or transferred"
    if r.status == 404:
        # GitHub answers 404 both for "no such repo" and "this token cannot see it".
        # Only an owner declared as fully visible turns a 404 into absence, and only if the
        # token's own scopes do not say otherwise.
        # An owner filled in from [github] owner (the line names only the repo) is a guess, and a
        # guess is no basis for absence: a third-party project mentioned by name alone would get
        # your owner prepended, and its 404 would read as "does not exist".
        if not re.search(r"(?<![A-Za-z0-9-])" + re.escape(owner) + r"\s*/", claim.quote, re.I):
            return None, [r.evidence], (f'404 for "{claim.target}", but the owner "{owner}" is not written on the '
                                        "line (it was filled in from [github] owner); absence not proven")
        if client.authenticated and owner.lower() in {o.lower() for o in ctx.github_full_owners}:
            hidden = _scopes_hide_private(r.headers)
            if hidden:
                return None, [r.evidence], (f"404, and owner {owner} is declared fully visible, but this "
                                            f"token's scopes ({hidden}) cannot see private repositories; "
                                            "absence not proven")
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
                   f'GitHub repository "{claim.target}" exists' if exists else _absent(claim), ev, actual=exists)


def _field(name: str, kind: type, describe, norm=lambda v: v):
    def fn(claim: Claim, client: Client, ctx: Context, expected):
        body, ev, why = _repo(claim, client, ctx)
        if why:
            return unverifiable(claim, why, ev)
        if body is None:
            return verdict(claim, False, _absent(claim), ev)
        value = body.get(name)
        if not isinstance(value, kind) or (kind is int and isinstance(value, bool)):
            raise BadEvidence(f'GitHub did not report "{name}" for "{claim.target}"')
        return verdict(claim, norm(value) == expected, describe(claim.target, value), ev, actual=norm(value))
    return fn


checker("github.repo.visibility")(_field("visibility", str, lambda t, v: f'"{t}" is {v}',
                                         lambda v: v.lower()))
checker("github.repo.archived")(_field("archived", bool, lambda t, v: f'"{t}" is {"archived" if v else "not archived"}'))
checker("github.repo.default_branch")(_field("default_branch", str, lambda t, v: f'"{t}" default branch is {v}'))
