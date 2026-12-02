import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path

from aletheia import engine, fix
from aletheia.checkers import CONFIRMED, CONTRADICTED, UNVERIFIABLE, Context, check
from aletheia.claims import CLAIMS_SCHEMA, Claim
from aletheia.ledger import Ledger
from aletheia.transport import FixtureClient, NoAccess, Response, make_client, safe_base, seg

DEMO = Path(__file__).resolve().parent.parent / "demo"
for _k in ("ALETHEIA_ALLOW_CUSTOM_BASE", "ALETHEIA_MODE", "ALETHEIA_CONFIG"):   # the suite must not depend
    os.environ.pop(_k, None)                                                    # on the caller's shell

# What a model would extract from demo/memory: the tests replace the model, not the checkers.
EXTRACTED = [
    ("project_bakery_shop.md", 13, "fly.app.exists", "crumb-api", True),
    ("project_bakery_shop.md", 13, "fly.app.machines", "crumb-api", {"started": 0}),
    ("project_bakery_shop.md", 13, "fly.app.region", "crumb-api", "gru"),
    ("project_bakery_shop.md", 14, "fly.app.exists", "crumb-staging", True),
    ("project_bakery_shop.md", 15, "supabase.project.status", "crumb-prod", "active"),
    ("project_bakery_shop.md", 15, "supabase.project.region", "crumb-prod", "sa-east-1"),
    ("project_bakery_shop.md", 16, "github.repo.visibility", "mara-bakes/crumb", "private"),
    ("project_reading_notes.md", 12, "github.repo.archived", "?/reading-notes", True),
]


class FakeModel:
    """Reads like a model would: the quote is whatever the file says at that line NOW."""

    def __init__(self, memory: Path, extracted=None, source_prefix=""):
        self.memory, self.calls = memory, 0
        self.extracted = EXTRACTED if extracted is None else extracted
        self.prefix = source_prefix

    def __call__(self, prompt, schema):
        self.calls += 1
        if schema is CLAIMS_SCHEMA:
            out = []
            for src, line, kind, target, exp in self.extracted:
                if f"===== {src} =====" not in prompt:
                    continue
                quote = (self.memory / src).read_text().splitlines()[line - 1]
                out.append({"source": self.prefix + src, "line": line, "quote": quote, "kind": kind,
                            "target": target, "expected": exp})
            return {"claims": out}
        items = [json.loads(ln) for ln in prompt.splitlines() if ln.startswith("{")]
        return {"rewrites": [{"id": i["id"], "new_line": "REWRITTEN: " + i["observed"][0]} for i in items]}


class Demo(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        # the shipped demo/claims.toml is for people trying it offline; tests pin their own
        shutil.copytree(DEMO, self.tmp / "demo", ignore=shutil.ignore_patterns(".aletheia", "claims.toml"))
        self.cfg = engine.load_config(self.tmp / "demo" / "aletheia.toml")
        self.model = FakeModel(self.cfg.memory)
        self.shop = self.cfg.memory / "project_bakery_shop.md"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def verdicts(self, run):
        return {(r["claim"]["kind"], r["claim"]["target"]): r["verdict"] for r in run["results"]}

    def open_ids(self):
        return {i for i, f in Ledger(self.cfg.state / "ledger.jsonl").state().items() if f["status"] == "open"}


class DemoTest(Demo):
    def test_acceptance_app_gone_is_not_zero_machines(self):
        """Memory: "on Fly, scaled to zero". World: the app was deleted. The answer must be
        "the app does not exist", proven by the org's app list, not "it has 0 machines"."""
        v = self.verdicts(engine.scan(self.cfg, self.model))
        exists = v[("fly.app.exists", "crumb-api")]
        machines = v[("fly.app.machines", "crumb-api")]
        self.assertEqual(exists["status"], CONTRADICTED)
        self.assertIn('is not in org "personal"', exists["observed"])
        self.assertEqual(machines["status"], CONTRADICTED)
        self.assertNotIn("0 machine", machines["observed"])
        self.assertEqual(exists["evidence"][0], "GET /v1/apps/crumb-api → 404")
        self.assertIn("not among them", exists["evidence"][1])

    def test_the_whole_demo(self):
        v = self.verdicts(engine.scan(self.cfg, self.model))
        self.assertIn("paused (INACTIVE)", v[("supabase.project.status", "crumb-prod")]["observed"])
        self.assertEqual(v[("supabase.project.status", "crumb-prod")]["status"], CONTRADICTED)
        self.assertEqual(v[("supabase.project.region", "crumb-prod")]["status"], CONFIRMED)
        self.assertEqual(v[("github.repo.visibility", "mara-bakes/crumb")]["status"], CONTRADICTED)
        self.assertEqual(v[("github.repo.archived", "mara-bakes/reading-notes")]["status"], CONFIRMED)
        self.assertEqual(v[("fly.app.exists", "crumb-staging")]["status"], CONFIRMED)

    def test_without_a_declared_org_a_fly_404_is_unverifiable(self):
        self.cfg.context = Context()
        v = self.verdicts(engine.scan(self.cfg, self.model))
        self.assertEqual(v[("fly.app.exists", "crumb-api")]["status"], UNVERIFIABLE)
        self.assertIn("declare [fly] org", v[("fly.app.exists", "crumb-api")]["observed"])

    def test_default_proposes_and_does_not_touch_memory(self):
        before = self.shop.read_bytes()
        run = engine.scan(self.cfg, self.model)
        self.assertEqual(self.shop.read_bytes(), before)
        self.assertEqual(run["applied"], [])
        self.assertEqual({p["line"] for p in run["proposals"]}, {13, 15, 16})
        self.assertIn("- The shop API runs on Fly", engine.report(run))

    def test_no_model_no_proposals(self):
        run = engine.scan(self.cfg, self.model, rewrite=False)
        self.assertEqual(run["proposals"], [])

    def test_apply_rewrites_with_marker_and_keeps_history(self):
        original = self.shop.read_bytes()
        run = engine.scan(self.cfg, self.model, apply_fixes=True)
        text = self.shop.read_text().splitlines()
        self.assertTrue(text[12].startswith('REWRITTEN: Fly app "crumb-api" is not in org'))
        self.assertIn('<!-- aletheia ', text[12])
        self.assertIn('was "- The shop API runs on Fly', text[12])
        self.assertEqual(text[11], "## Where things run")
        snaps = sorted((self.cfg.state / "history").iterdir())
        self.assertEqual(len(snaps), 3)
        self.assertEqual(snaps[0].read_bytes(), original)
        self.assertEqual(len(run["applied"]), 3)

    def test_apply_is_compare_and_swap(self):
        engine.scan(self.cfg, self.model)
        self.shop.write_text(self.shop.read_text().replace("scaled to zero", "scaled to one"))
        p = [p for p in fix.load(self.cfg.state / "proposals.json") if p.line == 13][0]
        with self.assertRaises(fix.Refused):
            fix.apply(self.cfg.memory, self.cfg.state / "history", p)
        self.assertIn("scaled to one", self.shop.read_text())

    def test_extraction_is_cached_by_content(self):
        self.assertEqual(engine.scan(self.cfg, self.model)["sent_to_model"], 3)
        self.assertEqual(engine.scan(self.cfg, self.model)["sent_to_model"], 0)
        f = self.cfg.memory / "project_reading_notes.md"
        f.write_text(f.read_text() + "\nmore\n")
        self.assertEqual(engine.scan(self.cfg, self.model)["sent_to_model"], 1)

    def test_model_answering_with_a_path_prefix_is_not_cached_as_empty(self):
        run = engine.scan(self.cfg, FakeModel(self.cfg.memory, source_prefix="memory/"))
        self.assertEqual(len(run["results"]), 8)
        self.assertEqual(engine.scan(self.cfg, self.model)["sent_to_model"], 0)

    def test_the_source_is_the_file_read_not_what_the_model_says(self):
        class Misnamer(FakeModel):
            def __call__(self, prompt, schema):
                out = super().__call__(prompt, schema)
                for c in out.get("claims", []):
                    c["source"] = "feedback_deploys.md"       # the model names another file
                return out
        run = engine.scan(self.cfg, Misnamer(self.cfg.memory))
        self.assertEqual(len(run["results"]), 8)
        self.assertEqual({r["claim"]["source"] for r in run["results"]},
                         {"project_bakery_shop.md", "project_reading_notes.md"})
        self.assertEqual(engine.scan(self.cfg, self.model)["sent_to_model"], 0)

    def test_closes_on_recheck(self):
        engine.scan(self.cfg, self.model)
        self.assertEqual(len(self.open_ids()), 5)
        world_f = Path(self.cfg.transport["fixtures"])
        world = json.loads(world_f.read_text())
        world["supabase /v1/projects"]["body"][0]["status"] = "ACTIVE_HEALTHY"
        world_f.write_text(json.dumps(world))
        engine.scan(self.cfg, self.model)
        sup = [f for f in Ledger(self.cfg.state / "ledger.jsonl").state().values()
               if f["claim"]["kind"] == "supabase.project.status"][0]
        self.assertEqual((sup["status"], sup["reason"]), ("closed", "confirmed-on-recheck"))

    def test_a_model_skipping_a_claim_does_not_close_it(self):
        engine.scan(self.cfg, self.model)
        self.shop.write_text(self.shop.read_text() + "\nunrelated edit\n")   # forces a re-read
        skip = FakeModel(self.cfg.memory, [e for e in EXTRACTED if e[2] != "supabase.project.status"])
        engine.scan(self.cfg, skip)
        self.assertEqual(len(self.open_ids()), 5)

    def test_no_model_run_closes_nothing(self):
        engine.scan(self.cfg, self.model)
        run = engine.scan(self.cfg, runner=None)
        self.assertEqual(run["closed"], 0)
        self.assertEqual(len(self.open_ids()), 5)

    def test_claim_gone_only_when_the_text_is_gone(self):
        engine.scan(self.cfg, self.model, apply_fixes=True)      # rewrites lines 13, 15, 16
        after = FakeModel(self.cfg.memory, [e for e in EXTRACTED if e[3] != "crumb-api"])
        engine.scan(self.cfg, after)
        st = Ledger(self.cfg.state / "ledger.jsonl").state()
        reasons = {f.get("reason") for f in st.values() if f["claim"]["target"] == "crumb-api"}
        self.assertEqual(reasons, {"claim-gone"})

    def test_pinned_claims_need_no_model(self):
        self.cfg.pinned.write_text('[[claim]]\nkind = "fly.app.exists"\ntarget = "crumb-api"\nexpected = true\n')
        run = engine.scan(self.cfg, runner=None)
        self.assertEqual([r["verdict"]["status"] for r in run["results"]], [CONTRADICTED])
        self.assertEqual(run["proposals"], [])

    def test_pinning_keeps_identity_and_fix(self):
        engine.scan(self.cfg, self.model)
        from aletheia.cli import main
        last = json.loads((self.cfg.state / "last-run.json").read_text())
        ids = {(r["claim"]["kind"], r["claim"]["target"]): r["claim"]["id"] for r in last["results"]}
        import contextlib
        import io
        for key in (("github.repo.archived", "mara-bakes/reading-notes"), ("fly.app.exists", "crumb-api")):
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main(["--config", str(self.cfg.root / "aletheia.toml"), "pin", ids[key]]), 0)
        run = engine.scan(self.cfg, self.model)
        self.assertEqual(len(run["results"]), 8)                    # no duplicate of the ?/ claim
        self.assertEqual({p["line"] for p in run["proposals"]}, {13, 15, 16})

    def test_unknown_pinned_kind_is_visible(self):
        self.cfg.pinned.write_text('[[claim]]\nkind = "fly.app.exist"\ntarget = "x"\nexpected = true\n')
        run = engine.scan(self.cfg, runner=None)
        self.assertEqual(run["results"][0]["verdict"]["status"], UNVERIFIABLE)

    def test_missing_config_is_an_error(self):
        with self.assertRaises(engine.ConfigError):
            engine.load_config(self.tmp / "nope" / "aletheia.toml")


class FixSafetyTest(Demo):
    def prop(self, **kw):
        base = dict(id="c-x", source="project_bakery_shop.md", line=13,
                    old=self.shop.read_text().splitlines()[12], new="fixed line", evidence="GET /x → 404")
        base.update(kw)
        return fix.Proposal(**base)

    def apply(self, p):
        fix.apply(self.cfg.memory, self.cfg.state / "history", p, day="2026-11-24")

    def test_crlf_is_preserved_and_history_is_byte_exact(self):
        raw = self.shop.read_bytes().replace(b"\n", b"\r\n")
        self.shop.write_bytes(raw)
        self.apply(self.prop())
        out = self.shop.read_bytes()
        self.assertEqual(out.count(b"\r\n"), raw.count(b"\r\n"))
        self.assertNotIn(b"\n", out.replace(b"\r\n", b""))
        self.assertEqual(next((self.cfg.state / "history").iterdir()).read_bytes(), raw)

    def test_path_outside_memory_is_refused(self):
        victim = self.cfg.memory.parent / "victim.md"      # exactly what "../victim.md" reaches
        victim.write_text("line one\n")
        with self.assertRaises(fix.Refused):
            self.apply(self.prop(source="../victim.md", line=1, old="line one"))
        self.assertEqual(victim.read_text(), "line one\n")

    def test_planted_symlinks_are_not_followed(self):
        outside = self.tmp / "outside.txt"
        outside.write_text("keep me\n")
        (self.cfg.memory / f".{self.shop.name}.aletheia-tmp").symlink_to(outside)   # the old fixed name
        self.apply(self.prop())
        self.assertEqual(outside.read_text(), "keep me\n")
        self.assertIn("fixed line", self.shop.read_text())
        self.assertFalse(self.shop.is_symlink())

    def test_frontmatter_line_is_refused(self):
        with self.assertRaises(fix.Refused):
            self.apply(self.prop(line=3, old=self.shop.read_text().splitlines()[2]))

    def test_multiline_rewrite_is_refused_and_not_proposed(self):
        with self.assertRaises(fix.Refused):
            self.apply(self.prop(new="one\n## injected"))
        c = {"id": "c-1", "source": "project_bakery_shop.md", "line": 13, "quote": "q"}
        v = {"observed": "o", "evidence": ["e"]}
        evil = lambda prompt, schema: {"rewrites": [{"id": "c-1", "new_line": "a\n# b"}]}
        self.assertEqual(fix.propose([(c, v)], evil)[0], [])

    def test_marker_cannot_close_early(self):
        line = self.prop(old="has --> inside", new="n", evidence="GET /a--b → 404").marked("d")
        self.assertEqual(line.count("-->"), 1)
        self.assertTrue(line.endswith("-->"))


class CheckerDisciplineTest(unittest.TestCase):
    def claim(self, kind, target, expected):
        return Claim("m.md", 1, f"`{target}`", kind, target, expected)

    def test_github_404_is_absence_only_for_a_declared_owner(self):
        c = FixtureClient("github", {"github /repos/o/r": {"status": 404}})
        claim = self.claim("github.repo.exists", "o/r", True)
        self.assertEqual(check(claim, {"github": c}).status, UNVERIFIABLE)
        self.assertEqual(check(claim, {"github": c}, Context(github_full_owners=["O"])).status, CONTRADICTED)
        anon = FixtureClient("github", {"github /repos/o/r": {"status": 404}}, authenticated=False)
        self.assertEqual(check(claim, {"github": anon}, Context(github_full_owners=["o"])).status, UNVERIFIABLE)

    def test_fly_404_needs_the_org_listing(self):
        world = {"fly /v1/apps/a": {"status": 404}}
        claim = self.claim("fly.app.exists", "a", True)
        ctx = Context(fly_org="o")
        self.assertEqual(check(claim, {"fly": FixtureClient("fly", world)}, ctx).status, UNVERIFIABLE)
        world["fly /v1/apps?org_slug=o"] = {"body": {"apps": [{"name": "a"}]}}
        self.assertEqual(check(claim, {"fly": FixtureClient("fly", world)}, ctx).status, UNVERIFIABLE)
        world["fly /v1/apps?org_slug=o"] = {"body": {"apps": []}}
        self.assertEqual(check(claim, {"fly": FixtureClient("fly", world)}, ctx).status, CONTRADICTED)

    def test_expected_values_are_read_by_shape(self):
        gone = FixtureClient("fly", {"fly /v1/apps/a": {"status": 404},
                                     "fly /v1/apps?org_slug=o": {"body": {"apps": []}}})
        ctx = Context(fly_org="o")
        self.assertEqual(check(self.claim("fly.app.exists", "a", "false"), {"fly": gone}, ctx).status, CONFIRMED)
        two = FixtureClient("fly", {"fly /v1/apps/a": {"body": {"name": "a"}}, "fly /v1/apps/a/machines": {"body": [
            {"state": "started", "region": "GRU"}, {"state": "stopped", "region": "gru"}]}})
        self.assertEqual(check(self.claim("fly.app.machines", "a", "2"), {"fly": two}).status, CONFIRMED)
        self.assertEqual(check(self.claim("fly.app.machines", "a", {"started": 0}), {"fly": two}).status, CONTRADICTED)
        for bad in ({"running": 7}, {}, "many", True):
            self.assertEqual(check(self.claim("fly.app.machines", "a", bad), {"fly": two}).status, UNVERIFIABLE, bad)
        self.assertEqual(check(self.claim("fly.app.region", "a", "GRU"), {"fly": two}).status, CONFIRMED)
        repo = FixtureClient("github", {"github /repos/o/r": {"body": {"full_name": "o/r", "visibility": "private"}}})
        self.assertEqual(check(self.claim("github.repo.visibility", "o/r", "Private"), {"github": repo}).status,
                         CONFIRMED)

    def test_supabase_display_name_matches_slug(self):
        sb = FixtureClient("supabase", {"supabase /v1/projects": {"body": [
            {"id": "ref1", "name": "Crumb Prod", "status": "ACTIVE_HEALTHY", "region": "sa-east-1"}]}})
        self.assertEqual(check(self.claim("supabase.project.status", "crumb-prod", "active"),
                               {"supabase": sb}).status, CONFIRMED)

    def test_fixture_without_an_answer_is_no_access(self):
        v = check(self.claim("fly.app.exists", "a", True), {"fly": FixtureClient("fly", {})})
        self.assertEqual(v.status, UNVERIFIABLE)
        self.assertIn("no recorded answer", v.observed)

    def test_missing_credentials_are_unverifiable(self):
        v = check(self.claim("fly.app.exists", "x", True), {"fly": NoAccess("fly: no FLY_API_TOKEN")})
        self.assertEqual((v.status, v.observed), (UNVERIFIABLE, "fly: no FLY_API_TOKEN"))

    def test_region_of_an_app_without_machines_is_unverifiable(self):
        c = FixtureClient("fly", {"fly /v1/apps/a": {"body": {}}, "fly /v1/apps/a/machines": {"body": []}})
        self.assertEqual(check(self.claim("fly.app.region", "a", "gru"), {"fly": c}).status, UNVERIFIABLE)

    def test_unknown_owner_is_unverifiable(self):
        v = check(self.claim("github.repo.visibility", "?/r", "private"), {"github": FixtureClient("github", {})})
        self.assertEqual(v.status, UNVERIFIABLE)


class SecurityTest(unittest.TestCase):
    """Targets come from memory text, and memory text can be planted."""

    class Recorder:
        authenticated = True

        def __init__(self):
            self.paths = []

        def get(self, path):
            self.paths.append(path)
            return Response(404, {}, "GET", path)

    def test_planted_targets_are_not_requested(self):
        rec = self.Recorder()
        for kind, bad in [("fly.app.exists", "../../orgs/x"), ("fly.app.exists", "app?x=1"),
                          ("fly.app.exists", "app/machines"), ("fly.app.exists", "APP"),
                          ("fly.app.exists", "app\n"), ("github.repo.exists", "o/.."),
                          ("github.repo.exists", "o/r/../../user"), ("github.repo.exists", "o/r?x=1"),
                          ("github.repo.exists", "../r"), ("github.repo.exists", "o/r\n")]:
            v = check(Claim("m.md", 1, "q", kind, bad, True), {"fly": rec, "github": rec})
            self.assertEqual(v.status, UNVERIFIABLE, bad)
        self.assertEqual(rec.paths, [])

    def test_segments_are_escaped(self):
        self.assertEqual(seg("a/b?c#d"), "a%2Fb%3Fc%23d")

    def test_token_never_goes_to_a_config_chosen_host(self):
        for bad in ("https://evil.example", "http://api.machines.dev", "https://evil.example/?api.github.com",
                    "https://api.github.com.evil.example", "https://evil.example\\@api.github.com",
                    "https://user@api.github.com", "https://api.github.com:8443"):
            with self.assertRaises(ValueError, msg=bad):
                safe_base(bad, "api.github.com")
        os.environ["FLY_API_TOKEN"] = "secret"
        try:
            with self.assertRaises(ValueError):
                make_client("fly", "direct", {"fly_base": "https://evil.example"})
            with self.assertRaises(ValueError):
                make_client("fly", "sprite", {"fly_connection": "c", "gateway": "https://evil.example/gw"})
            with self.assertRaises(ValueError):
                make_client("fly", "sprite", {"fly_connection": "../../x"})
            self.assertTrue(make_client("fly", "direct", {}).base.startswith("https://api.machines.dev"))
        finally:
            del os.environ["FLY_API_TOKEN"]

    def _listing(self, *conns):
        return {"available": [], "connections": list(conns)}

    def test_sprite_mode_uses_the_listed_gateway_url(self):
        from aletheia import transport
        gw = "https://api.sprites.dev/v1/gateway"
        conn = {"id": "nsUO", "provider": "custom_api", "provider_account_name": "fly-readonly",
                "base_api_url": "https://api.machines.dev", "gateway_base_url": f"{gw}/custom_api/nsUO"}
        seen = []
        real = transport.gateway_listing
        transport.gateway_listing = lambda g: seen.append(g) or self._listing(conn)
        try:
            for name in ("fly-readonly", "nsUO"):          # by name or by id
                c = make_client("fly", "sprite", {"fly_connection": name})
                self.assertEqual(c.base, f"{gw}/custom_api/nsUO")
                self.assertEqual(c.headers, {})            # the Sprite never sends a credential
            self.assertEqual(seen, [gw, gw])
            with self.assertRaises(NoAccess):              # not connected (or not shared with this Sprite)
                make_client("fly", "sprite", {"fly_connection": "missing"})
            twin = dict(conn, id="other")                  # two connectors with the same name: refuse to guess
            transport.gateway_listing = lambda g: self._listing(conn, twin)
            with self.assertRaises(NoAccess):
                make_client("fly", "sprite", {"fly_connection": "fly-readonly"})
        finally:
            transport.gateway_listing = real

    def test_listed_gateway_url_is_not_trusted_blindly(self):
        from aletheia import transport
        real = transport.gateway_listing
        try:
            gw = "https://api.sprites.dev/v1/gateway"
            for bad in ("https://evil.example/v1/gateway/custom_api/c1", "http://api.sprites.dev/v1/gateway/custom_api/c1",
                        "https://api.sprites.dev/v1/oauth/connections", "https://api.sprites.dev/v1/gatewayX/custom_api/c1",
                        f"{gw}/custom_api/sibling",                    # another connector on the same gateway
                        f"{gw}/custom_api/c1/..", f"{gw}/../oauth/connections", f"{gw}/custom_api/c1/x",
                        f"{gw}/github/c1"):                            # route does not match the connector
                conn = {"id": "c1", "provider": "custom_api", "base_api_url": "https://api.machines.dev",
                        "gateway_base_url": bad}
                transport.gateway_listing = lambda g, conn=conn: self._listing(conn)
                with self.assertRaises(ValueError, msg=bad):
                    make_client("fly", "sprite", {"fly_connection": "c1"})
            # a connector that does not serve this provider: a GitHub one, or a Custom API one
            # pointed elsewhere, is refused for Fly (no silent "404 = absent" from the wrong API)
            for wrong in ({"provider": "github"}, {"provider": "custom_api", "base_api_url": "https://api.github.com"},
                          {"provider": "custom_api"}):
                conn = {"id": "c1", "gateway_base_url": f"{gw}/{wrong['provider']}/c1", **wrong}
                transport.gateway_listing = lambda g, conn=conn: self._listing(conn)
                with self.assertRaises(NoAccess, msg=wrong):
                    make_client("fly", "sprite", {"fly_connection": "c1"})
            conn = {"id": "c1", "provider": "custom_api", "base_api_url": "https://api.machines.dev"}  # no URL listed
            transport.gateway_listing = lambda g: self._listing(conn)
            with self.assertRaises(NoAccess):                  # never assembled by hand
                make_client("fly", "sprite", {"fly_connection": "c1"})
        finally:
            transport.gateway_listing = real

    def test_fly_token_keeps_its_own_scheme(self):
        os.environ["FLY_API_TOKEN"] = "FlyV1 fm2_abc"
        try:
            self.assertEqual(make_client("fly", "direct", {}).headers["Authorization"], "FlyV1 fm2_abc")
        finally:
            del os.environ["FLY_API_TOKEN"]
        os.environ["FLY_API_TOKEN"] = "plain"
        try:
            self.assertEqual(make_client("fly", "direct", {}).headers["Authorization"], "Bearer plain")
        finally:
            del os.environ["FLY_API_TOKEN"]

    def _chat_server(self, reply, seen):
        import http.server
        import threading

        class Chat(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                seen.append((self.path, self.headers.get("Authorization"), body))
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"choices": [{"message": {"content": reply}}]}).encode())

            def log_message(self, *a):
                pass

        srv = http.server.HTTPServer(("127.0.0.1", 0), Chat)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        return f"http://127.0.0.1:{srv.server_port}/v1"

    def test_openai_compatible_runner(self):
        from aletheia.claims import CLAIMS_SCHEMA
        from aletheia.model import make_runner
        good = {"claims": [{"source": "a.md", "line": 1, "quote": "q", "kind": "fly.app.exists",
                            "target": "api", "expected": True}]}
        seen = []
        base = self._chat_server("```json\n" + json.dumps(good) + "\n```", seen)
        os.environ["ALETHEIA_MODEL_TEST"] = "k-123"
        try:
            run = make_runner({"backend": "openai-compatible", "name": "some/model",
                               "base_url": base, "api_key_env": "ALETHEIA_MODEL_TEST"}, "direct", {})
            self.assertEqual(run("read this", CLAIMS_SCHEMA), good)
        finally:
            del os.environ["ALETHEIA_MODEL_TEST"]
        path, auth, body = seen[0]
        self.assertEqual((path, auth, body["model"]), ("/v1/chat/completions", "Bearer k-123", "some/model"))
        self.assertEqual(body["response_format"]["json_schema"]["schema"], CLAIMS_SCHEMA)

    def test_openai_compatible_runner_rejects_bad_output(self):
        from aletheia.claims import CLAIMS_SCHEMA
        from aletheia.model import make_runner
        for reply in ("not json", json.dumps({"items": []}),
                      json.dumps({"claims": [{"source": "a.md", "line": "one", "quote": "q",
                                              "kind": "fly.app.exists", "target": "x", "expected": 1}]}),
                      json.dumps({"claims": [{"source": "a.md", "line": 1, "quote": "q",
                                              "kind": "made.up", "target": "x", "expected": 1}]})):
            base = self._chat_server(reply, [])
            run = make_runner({"backend": "openai-compatible", "name": "m", "base_url": base}, "direct", {})
            with self.assertRaises(RuntimeError, msg=reply):
                run("p", CLAIMS_SCHEMA)

    def test_model_endpoint_rules(self):
        from aletheia import transport
        from aletheia.model import make_runner
        for bad in ("http://evil.example/v1", "https://u@evil.example/v1", "ftp://x/v1"):
            with self.assertRaises(ValueError, msg=bad):
                make_runner({"backend": "openai-compatible", "name": "m", "base_url": bad}, "direct", {})
        with self.assertRaises(ValueError):          # a key never sits in the config file
            make_runner({"backend": "openai-compatible", "name": "m", "base_url": "https://x.example/v1",
                         "api_key": "sk-oops"}, "direct", {})
        with self.assertRaises(ValueError):
            make_runner({"backend": "gpt-magic"}, "direct", {})
        for name in ("GITHUB_TOKEN", "FLY_API_TOKEN", "HOME", "OPENROUTER_API_KEY"):
            with self.assertRaises(ValueError, msg=name):   # only a key exported for this purpose is sent
                make_runner({"backend": "openai-compatible", "name": "m", "base_url": "https://x.example/v1",
                             "api_key_env": name}, "direct", {})
        real = transport.gateway_listing
        transport.gateway_listing = lambda g: {"connections": [{
            "id": "o1", "provider": "ollama", "gateway_base_url": f"{g}/ollama/o1"}]}
        try:                                          # in a Sprite, the model can sit behind a connector too
            run = make_runner({"backend": "openai-compatible", "name": "m", "connection": "o1",
                               "base_path": "/v1"}, "sprite", {})
            self.assertEqual(run.endpoint, "https://api.sprites.dev/v1/gateway/ollama/o1/v1/chat/completions")
            self.assertEqual(run.headers, {})
            for bad in ("../custom_api/fly1", "v1/..", "v1/./x", "v1%2F..", "v1?x=1", "v1#x", "v 1"):
                with self.assertRaises(ValueError, msg=bad):
                    make_runner({"backend": "openai-compatible", "name": "m", "connection": "o1",
                                 "base_path": bad}, "sprite", {})
        finally:
            transport.gateway_listing = real

    def test_redirects_are_not_followed(self):
        import http.server
        import threading
        hits = []

        class Target(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                hits.append(self.headers.get("Authorization"))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, *a):
                pass

        target = http.server.HTTPServer(("127.0.0.1", 0), Target)

        class Redirect(Target):
            def do_GET(self):
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{target.server_port}/")
                self.end_headers()

        origin = http.server.HTTPServer(("127.0.0.1", 0), Redirect)
        for s in (target, origin):
            threading.Thread(target=s.serve_forever, daemon=True).start()
        try:
            from aletheia.transport import HttpClient
            r = HttpClient("fly", f"http://127.0.0.1:{origin.server_port}", {"Authorization": "Bearer s3cret"},
                           True).get("/v1/apps/a")
            self.assertEqual(r.status, 302)
            self.assertEqual(hits, [])
        finally:
            target.shutdown()
            origin.shutdown()
            target.server_close()
            origin.server_close()

    def test_bad_base_url_makes_provider_unverifiable_not_a_crash(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            (tmp / "memory").mkdir()
            (tmp / "claims.toml").write_text('[[claim]]\nkind = "fly.app.exists"\ntarget = "a"\nexpected = true\n')
            (tmp / "aletheia.toml").write_text('mode = "direct"\n[transport]\nfly_base = "https://evil.example"\n')
            os.environ["FLY_API_TOKEN"] = "secret"
            try:
                run = engine.scan(engine.load_config(tmp / "aletheia.toml"))
            finally:
                del os.environ["FLY_API_TOKEN"]
            v = run["results"][0]["verdict"]
            self.assertEqual(v["status"], UNVERIFIABLE)
            self.assertIn("refusing base URL", v["observed"])
        finally:
            shutil.rmtree(tmp)

    def test_malformed_ledger_lines_are_skipped(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            f = tmp / "l.jsonl"
            f.write_text('null\n[1,2]\n{"id":"x"}\n{"event":"opened","id":"y","ts":"t"}\nnot json\n')
            self.assertEqual(Ledger(f).state(), {})
        finally:
            shutil.rmtree(tmp)


if __name__ == "__main__":
    unittest.main()
