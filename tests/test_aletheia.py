import json
import shutil
import tempfile
import unittest
from pathlib import Path

from aletheia import engine, fix
from aletheia.checkers import CONFIRMED, CONTRADICTED, UNVERIFIABLE, check
from aletheia.claims import CLAIMS_SCHEMA, Claim
from aletheia.ledger import Ledger
from aletheia.transport import FixtureClient, Response

DEMO = Path(__file__).resolve().parent.parent / "demo"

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
    def __init__(self, memory: Path):
        self.memory, self.calls, self.prompts = memory, 0, []

    def __call__(self, prompt, schema):
        self.calls += 1
        self.prompts.append(prompt)
        if schema is CLAIMS_SCHEMA:
            out = []
            for src, line, kind, target, exp in EXTRACTED:
                if f"===== {src} =====" not in prompt:
                    continue
                quote = (self.memory / src).read_text().splitlines()[line - 1]
                out.append({"source": src, "line": line, "quote": quote, "kind": kind,
                            "target": target, "expected": exp})
            return {"claims": out}
        items = [json.loads(ln) for ln in prompt.splitlines() if ln.startswith("{")]
        return {"rewrites": [{"id": i["id"], "new_line": "REWRITTEN: " + i["observed"][0]} for i in items]}


class DemoTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        shutil.copytree(DEMO, self.tmp / "demo", ignore=shutil.ignore_patterns(".aletheia"))
        self.cfg = engine.load_config(self.tmp / "demo" / "aletheia.toml")
        self.model = FakeModel(self.cfg.memory)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def verdicts(self, run):
        return {(r["claim"]["kind"], r["claim"]["target"]): r["verdict"] for r in run["results"]}

    def test_acceptance_app_gone_is_not_zero_machines(self):
        """Memory: "on Fly, scaled to zero". World: the app was deleted. The answer must be
        "the app does not exist", not "it has 0 machines"."""
        v = self.verdicts(engine.scan(self.cfg, self.model))
        exists = v[("fly.app.exists", "crumb-api")]
        machines = v[("fly.app.machines", "crumb-api")]
        self.assertEqual(exists["status"], CONTRADICTED)
        self.assertIn("does not exist", exists["observed"])
        self.assertEqual(machines["status"], CONTRADICTED)
        self.assertIn("does not exist", machines["observed"])
        self.assertNotIn("0 machine", machines["observed"])
        self.assertEqual(exists["evidence"], ["GET /v1/apps/crumb-api → 404"])

    def test_the_whole_demo(self):
        v = self.verdicts(engine.scan(self.cfg, self.model))
        self.assertEqual(v[("supabase.project.status", "crumb-prod")]["status"], CONTRADICTED)
        self.assertIn("paused (INACTIVE)", v[("supabase.project.status", "crumb-prod")]["observed"])
        self.assertEqual(v[("supabase.project.region", "crumb-prod")]["status"], CONFIRMED)
        self.assertEqual(v[("github.repo.visibility", "mara-bakes/crumb")]["status"], CONTRADICTED)
        # owner filled in from aletheia.toml
        self.assertEqual(v[("github.repo.archived", "mara-bakes/reading-notes")]["status"], CONFIRMED)
        self.assertEqual(v[("fly.app.exists", "crumb-staging")]["status"], CONFIRMED)

    def test_default_proposes_and_does_not_touch_memory(self):
        before = (self.cfg.memory / "project_bakery_shop.md").read_text()
        run = engine.scan(self.cfg, self.model)
        self.assertEqual((self.cfg.memory / "project_bakery_shop.md").read_text(), before)
        self.assertEqual(run["applied"], [])
        lines = {p["line"] for p in run["proposals"]}
        self.assertEqual(lines, {13, 15, 16})                  # one proposal per contradicted line
        self.assertIn("- The shop API runs on Fly", engine.report(run))

    def test_apply_rewrites_with_marker_and_keeps_history(self):
        run = engine.scan(self.cfg, self.model, apply_fixes=True)
        text = (self.cfg.memory / "project_bakery_shop.md").read_text().splitlines()
        self.assertTrue(text[12].startswith("REWRITTEN: Fly app \"crumb-api\" does not exist"))
        self.assertIn('<!-- aletheia ', text[12])
        self.assertIn('was "- The shop API runs on Fly', text[12])
        self.assertIn("GET /v1/apps/crumb-api → 404", text[12])
        self.assertEqual(text[11], "## Where things run")       # other lines untouched
        snaps = sorted((self.cfg.state / "history").iterdir())
        self.assertEqual(len(snaps), 3)                         # one per applied line
        self.assertEqual(snaps[0].read_text(), (DEMO / "memory/project_bakery_shop.md").read_text())
        self.assertEqual(len(run["applied"]), 3)

    def test_apply_is_compare_and_swap(self):
        engine.scan(self.cfg, self.model)
        f = self.cfg.memory / "project_bakery_shop.md"
        f.write_text(f.read_text().replace("scaled to zero", "scaled to one"))   # someone edited
        p = [p for p in fix.load(self.cfg.state / "proposals.json") if p.line == 13][0]
        with self.assertRaises(fix.Refused):
            fix.apply(self.cfg.memory, self.cfg.state / "history", p)
        self.assertIn("scaled to one", f.read_text())

    def test_extraction_is_cached_by_content(self):
        first = engine.scan(self.cfg, self.model)
        self.assertEqual(first["sent_to_model"], 3)
        second = engine.scan(self.cfg, self.model)
        self.assertEqual(second["sent_to_model"], 0)
        f = self.cfg.memory / "project_reading_notes.md"
        f.write_text(f.read_text() + "\nmore\n")
        self.assertEqual(engine.scan(self.cfg, self.model)["sent_to_model"], 1)

    def test_findings_close_on_recheck_or_when_the_claim_is_gone(self):
        engine.scan(self.cfg, self.model)
        led = Ledger(self.cfg.state / "ledger.jsonl")
        open_ = {i for i, f in led.state().items() if f["status"] == "open"}
        self.assertEqual(len(open_), 5)
        world = json.loads(Path(self.cfg.transport["fixtures"]).read_text())
        world["supabase /v1/projects"]["body"][0]["status"] = "ACTIVE_HEALTHY"   # someone unpaused it
        Path(self.cfg.transport["fixtures"]).write_text(json.dumps(world))
        engine.scan(self.cfg, self.model)
        st = led.state()
        sup = [f for f in st.values() if f["claim"]["kind"] == "supabase.project.status"][0]
        self.assertEqual((sup["status"], sup["reason"]), ("closed", "confirmed-on-recheck"))
        # the memory line about crumb-api is fixed → its claims are gone → closed as such
        engine.scan(self.cfg, self.model, apply_fixes=True)
        global EXTRACTED
        saved = EXTRACTED
        try:
            EXTRACTED = [e for e in saved if e[3] != "crumb-api"]
            engine.scan(self.cfg, self.model)
        finally:
            EXTRACTED = saved
        reasons = {f["claim"]["target"]: f.get("reason") for f in led.state().values()
                   if f["claim"]["target"] == "crumb-api"}
        self.assertEqual(set(reasons.values()), {"claim-gone"})

    def test_pinned_claims_need_no_model(self):
        (self.cfg.pinned).write_text('[[claim]]\nkind = "fly.app.exists"\ntarget = "crumb-api"\nexpected = true\n')
        run = engine.scan(self.cfg, runner=None)
        self.assertEqual(len(run["results"]), 1)
        self.assertEqual(run["results"][0]["verdict"]["status"], CONTRADICTED)
        self.assertEqual(run["proposals"], [])                  # nothing in memory to rewrite


class CheckerDisciplineTest(unittest.TestCase):
    def claim(self, kind, target, expected):
        return Claim("m.md", 1, "q", kind, target, expected)

    def test_github_404_without_token_is_unverifiable_not_contradicted(self):
        class Anon:
            def get(self, path):
                return Response(404, {}, "GET", path, authenticated=False)
        v = check(self.claim("github.repo.exists", "o/r", True), {"github": Anon()})
        self.assertEqual(v.status, UNVERIFIABLE)
        self.assertIn("may be private", v.observed)

    def test_github_404_with_token_is_contradicted(self):
        v = check(self.claim("github.repo.exists", "o/r", True), {"github": FixtureClient("github", {})})
        self.assertEqual(v.status, CONTRADICTED)

    def test_missing_credentials_are_unverifiable(self):
        from aletheia.transport import NoAccess
        v = check(self.claim("fly.app.exists", "x", True), {"fly": NoAccess("fly: no FLY_API_TOKEN")})
        self.assertEqual((v.status, v.observed), (UNVERIFIABLE, "fly: no FLY_API_TOKEN"))

    def test_region_of_an_app_without_machines_is_unverifiable(self):
        c = FixtureClient("fly", {"fly /v1/apps/a": {"body": {}}, "fly /v1/apps/a/machines": {"body": []}})
        self.assertEqual(check(self.claim("fly.app.region", "a", "gru"), {"fly": c}).status, UNVERIFIABLE)

    def test_machine_counts(self):
        c = FixtureClient("fly", {"fly /v1/apps/a": {"body": {}}, "fly /v1/apps/a/machines": {"body": [
            {"state": "started", "region": "gru"}, {"state": "stopped", "region": "gru"}]}})
        self.assertEqual(check(self.claim("fly.app.machines", "a", {"count": 2}), {"fly": c}).status, CONFIRMED)
        self.assertEqual(check(self.claim("fly.app.machines", "a", {"started": 0}), {"fly": c}).status, CONTRADICTED)

    def test_unknown_owner_is_unverifiable(self):
        v = check(self.claim("github.repo.visibility", "?/r", "private"), {"github": FixtureClient("github", {})})
        self.assertEqual(v.status, UNVERIFIABLE)


class SecurityTest(unittest.TestCase):
    """Targets come from memory text, and memory text can be planted."""

    class Recorder:
        def __init__(self):
            self.paths = []

        def get(self, path):
            self.paths.append(path)
            return Response(404, {}, "GET", path, authenticated=True)

    def test_planted_fly_target_is_not_requested(self):
        rec = self.Recorder()
        for bad in ("../../orgs/x", "app?x=1", "app/machines", "APP"):
            v = check(Claim("m.md", 1, "q", "fly.app.exists", bad, True), {"fly": rec})
            self.assertEqual(v.status, UNVERIFIABLE, bad)
        self.assertEqual(rec.paths, [])

    def test_planted_github_target_is_not_requested(self):
        rec = self.Recorder()
        for bad in ("o/..", "o/r/../../user", "o/r?x=1", "../r"):
            v = check(Claim("m.md", 1, "q", "github.repo.exists", bad, True), {"github": rec})
            self.assertEqual(v.status, UNVERIFIABLE, bad)
        self.assertEqual(rec.paths, [])

    def test_valid_targets_are_escaped_and_requested(self):
        rec = self.Recorder()
        check(Claim("m.md", 1, "q", "github.repo.exists", "o/r.js", True), {"github": rec})
        check(Claim("m.md", 1, "q", "fly.app.exists", "shop-api", True), {"fly": rec})
        self.assertEqual(rec.paths, ["/repos/o/r.js", "/v1/apps/shop-api"])

    def test_token_never_goes_to_a_config_chosen_host(self):
        import os
        from aletheia.transport import make_client
        os.environ["FLY_API_TOKEN"] = "secret"
        try:
            with self.assertRaises(ValueError):
                make_client("fly", "direct", {"fly_base": "https://evil.example"})
            with self.assertRaises(ValueError):
                make_client("fly", "direct", {"fly_base": "http://api.machines.dev"})
            with self.assertRaises(ValueError):
                make_client("fly", "sprite", {"fly_connection": "c", "gateway": "https://evil.example/gw"})
            self.assertTrue(make_client("fly", "direct", {}).base.startswith("https://api.machines.dev"))
        finally:
            del os.environ["FLY_API_TOKEN"]

    def test_bad_base_url_makes_provider_unverifiable_not_a_crash(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            (tmp / "memory").mkdir()
            (tmp / "claims.toml").write_text('[[claim]]\nkind = "fly.app.exists"\ntarget = "a"\nexpected = true\n')
            (tmp / "aletheia.toml").write_text('mode = "direct"\n[transport]\nfly_base = "https://evil.example"\n')
            import os
            os.environ["FLY_API_TOKEN"] = "secret"
            try:
                run = engine.scan(engine.load_config(tmp / "aletheia.toml"))
            finally:
                del os.environ["FLY_API_TOKEN"]
            v = run["results"][0]["verdict"]
            self.assertEqual(v["status"], UNVERIFIABLE)
            self.assertIn("not an official API host", v["observed"])
        finally:
            shutil.rmtree(tmp)


if __name__ == "__main__":
    unittest.main()
