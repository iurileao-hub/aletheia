"""Three fixes found by the first real run on a large memory (2026-11-30)."""

import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from aletheia import model, transport

for _k in ("ALETHEIA_ALLOW_CUSTOM_BASE", "ALETHEIA_MODE", "ALETHEIA_CONFIG"):
    os.environ.pop(_k, None)


class ReaderEnvTest(unittest.TestCase):
    def test_reader_does_not_inherit_service_tokens(self):
        with tempfile.TemporaryDirectory() as d:
            dump = Path(d) / "env.txt"
            fake = Path(d) / "claude"
            fake.write_text(f"#!/bin/sh\nenv > {dump}\ncat >/dev/null\n"
                            "echo '{\"structured_output\": {\"claims\": [], \"other\": []}}'\n")
            fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
            tokens = {v: "secret-" + v for v in transport.TOKEN_ENV.values()}
            with mock.patch.dict(os.environ, {**tokens, "PATH": f"{d}:{os.environ['PATH']}",
                                              "OTHER": "stays"}):
                out = model.claude_runner()("prompt", {})
            self.assertEqual(out, {"claims": [], "other": []})
            seen = dump.read_text()
            for name in tokens:
                self.assertNotIn(name + "=", seen, f"{name} reached the reader")
            self.assertIn("OTHER=stays", seen)


class CacheResumeTest(unittest.TestCase):
    def test_a_failed_call_keeps_what_was_already_read(self):
        from aletheia.claims import Extractor
        from aletheia.memory import read_dir
        from aletheia.model import ModelError
        with tempfile.TemporaryDirectory() as d:
            mem = Path(d) / "memory"; mem.mkdir()
            for n in ("a.md", "b.md", "c.md"):
                (mem / n).write_text(f"# {n}\nnothing external here\n")
            calls = []

            def runner(prompt, schema):
                calls.append(1)
                if len(calls) == 3:
                    raise ModelError("failed on the third file")
                return {"claims": [], "other": []}

            snaps = read_dir(mem).snapshots
            cache = Path(d) / "cache.json"
            with self.assertRaises(ModelError):
                Extractor(runner, cache).extract(snaps)
            self.assertTrue(cache.exists(), "the two good readings were lost")
            calls.clear()
            ok = lambda p, s: (calls.append(1), {"claims": [], "other": []})[1]
            _, sent = Extractor(ok, cache).extract(snaps)
            self.assertEqual(sent, 1, "the second run should read only the file that failed")


class InferredOwnerTest(unittest.TestCase):
    """A third-party repo named without an owner got [github] owner prepended; its 404 read as absence."""

    def _check(self, quote, status, body=None):
        from aletheia.checkers import Context, check
        from aletheia.claims import Claim
        from aletheia.transport import FixtureClient
        c = Claim("p.md", 1, quote, "github.repo.exists", "mara-bakes/oven-sim", True)
        hit = {"status": status, **({"body": body} if body else {})}
        cl = FixtureClient("github", {"github /repos/mara-bakes/oven-sim": hit})
        return check(c, {"github": cl}, Context(github_full_owners=["mara-bakes"]))

    def test_inferred_owner_404_is_not_absence(self):
        v = self._check("- oven-sim archived (2025-07); proofer.py archived", 404)
        self.assertEqual(v.status, "unverifiable")
        self.assertIn("not written", v.observed)

    def test_written_owner_404_still_proves_absence(self):
        v = self._check("the repo `mara-bakes/oven-sim` exists", 404)
        self.assertEqual(v.status, "contradicted")

    def test_inferred_owner_can_still_confirm(self):
        v = self._check("oven-sim exists", 200, {"full_name": "mara-bakes/oven-sim"})
        self.assertEqual(v.status, "confirmed")


if __name__ == "__main__":
    unittest.main()
