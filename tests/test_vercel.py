"""Vercel checkers: vocabulary, evidence discipline, and target validation."""

import unittest

from aletheia.checkers import CONFIRMED, CONTRADICTED, UNVERIFIABLE, Context, check
from aletheia.claims import KINDS, Claim
from aletheia.transport import API_BASE, TOKEN_ENV, NoAccess, make_client

TEAM = "team_Bk4ExampleTeam0000000"
Q = f"?teamId={TEAM}"
PROJ = {"name": "crumb-web", "id": "prj_Ex4mpleProject000000000000",
        "link": {"type": "github", "org": "mara-bakes", "repo": "crumb-web", "productionBranch": "main"}}


class FakeClient:
    def __init__(self, world, authenticated=True):
        self.world, self.authenticated, self.paths = world, authenticated, []

    def get(self, path):
        from aletheia.transport import Response
        self.paths.append(path)
        hit = self.world.get(path)
        if hit is None:
            raise NoAccess(f"vercel: no recorded answer for GET {path}")
        return Response(hit.get("status", 200), hit.get("body"), "GET", path, {})


def claim(kind, target, expected):
    return Claim("project_x.md", 3, f"line naming {target}", kind, target, expected)


def run(c, world, **ctx):
    cl = FakeClient(world)
    return check(c, {"vercel": cl}, Context(vercel_team=TEAM, **ctx)), cl


class VercelTest(unittest.TestCase):
    def test_vocabulary_and_transport_know_vercel(self):
        for k in ("vercel.project.exists", "vercel.project.git_repo",
                  "vercel.project.production_branch", "vercel.alias.exists"):
            self.assertIn(k, KINDS)
        self.assertEqual(API_BASE["vercel"], "https://api.vercel.com")
        self.assertEqual(TOKEN_ENV["vercel"], "VERCEL_TOKEN")

    def test_project_exists_by_name_or_id_and_team_is_sent(self):
        w = {f"/v9/projects/crumb-web{Q}": {"body": PROJ},
             f"/v9/projects/{PROJ['id']}{Q}": {"body": PROJ}}
        v, cl = run(claim("vercel.project.exists", "crumb-web", True), w)
        self.assertEqual(v.status, CONFIRMED)
        self.assertTrue(cl.paths[0].endswith(Q))
        self.assertEqual(run(claim("vercel.project.exists", PROJ["id"], True), w)[0].status, CONFIRMED)

    def test_404_is_absence_only_when_scope_declared_complete(self):
        w = {f"/v9/projects/gone{Q}": {"status": 404}}
        self.assertEqual(run(claim("vercel.project.exists", "gone", True), w)[0].status, UNVERIFIABLE)
        v = run(claim("vercel.project.exists", "gone", True), w, vercel_full=True)[0]
        self.assertEqual(v.status, CONTRADICTED)
        self.assertIs(v.actual, False)
        self.assertEqual(run(claim("vercel.project.exists", "gone", False), w, vercel_full=True)[0].status,
                         CONFIRMED)

    def test_403_or_other_record_is_never_a_verdict(self):
        w = {f"/v9/projects/p{Q}": {"status": 403}}
        self.assertEqual(run(claim("vercel.project.exists", "p", True), w, vercel_full=True)[0].status,
                         UNVERIFIABLE)
        w = {f"/v9/projects/p{Q}": {"body": {"name": "other"}}}
        self.assertEqual(run(claim("vercel.project.exists", "p", True), w)[0].status, UNVERIFIABLE)

    def test_git_repo_and_branch(self):
        w = {f"/v9/projects/crumb-web{Q}": {"body": PROJ}}
        self.assertEqual(run(claim("vercel.project.git_repo", "crumb-web", "mara-bakes/crumb-web"),
                             w)[0].status, CONFIRMED)
        v = run(claim("vercel.project.git_repo", "crumb-web", "mara-bakes/other"), w)[0]
        self.assertEqual((v.status, v.actual), (CONTRADICTED, "mara-bakes/crumb-web"))
        self.assertEqual(run(claim("vercel.project.production_branch", "crumb-web", "main"), w)[0].status,
                         CONFIRMED)
        v = run(claim("vercel.project.production_branch", "crumb-web", "midnight-kitchen"), w)[0]
        self.assertEqual((v.status, v.actual), (CONTRADICTED, "main"))

    def test_unlinked_project_contradicts_a_repo_claim(self):
        w = {f"/v9/projects/p{Q}": {"body": {"name": "p", "id": "prj_aaaaaaaaaa"}}}
        self.assertEqual(run(claim("vercel.project.git_repo", "p", "o/r"), w)[0].status, CONTRADICTED)

    def test_malformed_link_is_unverifiable(self):
        w = {f"/v9/projects/p{Q}": {"body": {"name": "p", "link": {"type": "github"}}}}
        self.assertEqual(run(claim("vercel.project.git_repo", "p", "o/r"), w)[0].status, UNVERIFIABLE)
        self.assertEqual(run(claim("vercel.project.production_branch", "p", "main"), w)[0].status, UNVERIFIABLE)

    def test_bad_expected_repo_is_unverifiable(self):
        w = {f"/v9/projects/crumb-web{Q}": {"body": PROJ}}
        self.assertEqual(run(claim("vercel.project.git_repo", "crumb-web", "no-slash"), w)[0].status,
                         UNVERIFIABLE)

    def test_alias(self):
        w = {f"/v4/aliases/crumb-web.vercel.app{Q}": {"body": {"alias": "crumb-web.vercel.app", "projectId": "prj_x"}},
             f"/v4/aliases/gone.vercel.app{Q}": {"status": 404}}
        self.assertEqual(run(claim("vercel.alias.exists", "crumb-web.vercel.app", True), w)[0].status, CONFIRMED)
        self.assertEqual(run(claim("vercel.alias.exists", "gone.vercel.app", True), w)[0].status, UNVERIFIABLE)
        self.assertEqual(run(claim("vercel.alias.exists", "gone.vercel.app", True), w, vercel_full=True)[0].status,
                         CONTRADICTED)

    def test_targets_from_text_are_validated_before_any_request(self):
        for kind, target in (("vercel.project.exists", "../v2/user"), ("vercel.project.exists", "a b"),
                             ("vercel.alias.exists", "x.vercel.app/../../v2/user"), ("vercel.alias.exists", "localhost")):
            v, cl = run(claim(kind, target, True), {})
            self.assertEqual(v.status, UNVERIFIABLE)
            self.assertEqual(cl.paths, [], f"{target!r} must not be requested")

    def test_bad_team_id_is_not_sent(self):
        cl = FakeClient({})
        v = check(claim("vercel.project.exists", "p", True), {"vercel": cl}, Context(vercel_team="x&admin=1"))
        self.assertEqual(v.status, UNVERIFIABLE)
        self.assertEqual(cl.paths, [])

    def test_direct_mode_needs_a_token_and_only_reads(self):
        import os
        old = os.environ.pop("VERCEL_TOKEN", None)
        try:
            with self.assertRaises(NoAccess):
                make_client("vercel", "direct", {})
            os.environ["VERCEL_TOKEN"] = "abc123"
            c = make_client("vercel", "direct", {})
            self.assertEqual(c.base, "https://api.vercel.com")
            self.assertEqual(c.headers["Authorization"], "Bearer abc123")
        finally:
            os.environ.pop("VERCEL_TOKEN", None)
            if old is not None:
                os.environ["VERCEL_TOKEN"] = old


if __name__ == "__main__":
    unittest.main()
