"""The live page: a check that crosses a Sprite sleep is thrown away and run again, and durations ignore sleep."""
import importlib.util
import json
import os
import stat
import tempfile
import time
import time as _t
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
REPORT = {"results": [], "summary": {}}


def load_serve():
    spec = importlib.util.spec_from_file_location("serve_under_test", HERE / "demo/live/serve.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Clock:
    """time, with a wall clock that can jump ahead the way it does when a frozen Sprite wakes."""
    def __init__(self):
        self.jump = 0.0

    def time(self):
        return time.time() + self.jump

    monotonic = staticmethod(_t.monotonic)
    sleep = staticmethod(_t.sleep)


class SleepingSprite(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.calls = self.tmp / "calls"
        fake = self.tmp / "aletheia"
        fake.write_text(f"""#!/bin/sh
echo x >> {self.calls}
[ "$(wc -l < {self.calls})" -eq 1 ] && sleep "${{FAKE_SLEEP:-0}}"   # only the first call hangs
echo '{json.dumps(REPORT)}'
exit 1
""")
        fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
        self.serve = load_serve()
        self.serve.ALETHEIA = str(fake)
        self.serve.WORK = self.tmp
        self.serve._model_env = lambda: dict(os.environ)
        self.clock = Clock()
        self.serve.time = self.clock

    def wait_done(self, limit=15):
        t = time.monotonic()
        while self.serve._lock.locked() and time.monotonic() - t < limit:
            time.sleep(0.05)
        self.assertFalse(self.serve._lock.locked(), "check never finished")

    def n_calls(self):
        return len(self.calls.read_text().split()) if self.calls.exists() else 0

    def test_normal_check(self):
        os.environ["FAKE_SLEEP"] = "0"
        self.serve.current()
        self.wait_done()
        self.assertEqual(self.serve._last["report"], REPORT)
        self.assertIsNone(self.serve._last["error"])
        self.assertLess(self.serve._last["took"], 5)
        self.assertEqual(self.n_calls(), 1)

    def test_check_that_slept_is_run_again(self):
        os.environ["FAKE_SLEEP"] = "60"       # dead connections: on its own it would hang past wait_done
        self.serve.current()                  # a check starts, then the Sprite freezes for 11 hours
        time.sleep(0.5)
        self.clock.jump = 11 * 3600
        state = self.serve.current()          # the visit that wakes it
        self.assertTrue(state["checking"])
        self.wait_done()
        self.assertEqual(self.n_calls(), 2, "the frozen check should be killed and run once more")
        self.assertIsNone(self.serve._last["error"])
        self.assertEqual(self.serve._last["report"], REPORT)
        self.assertLess(self.serve._last["took"], 10, "took must not count the time asleep")

    def test_sleep_noticed_without_a_visit(self):
        os.environ["FAKE_SLEEP"] = "1"
        self.serve.current()
        time.sleep(0.3)
        self.clock.jump = 3600                # no visit: the check finishes by itself after the jump
        self.wait_done()
        self.assertEqual(self.n_calls(), 2)
        self.assertLess(self.serve._last["took"], 10)

    def test_small_clock_step_is_not_counted(self):
        os.environ["FAKE_SLEEP"] = "1"
        self.serve.current()
        time.sleep(0.3)
        self.clock.jump = 20                  # an NTP step, below SLEPT: not a sleep, but not work either
        self.wait_done()
        self.assertEqual(self.n_calls(), 1)
        self.assertLess(self.serve._last["took"], 5)

    def test_waits_for_the_network_after_a_wake(self):
        os.environ["FAKE_SLEEP"] = "0"
        tries = []

        def flaky():
            tries.append(1)
            if len(tries) < 3:
                raise OSError("network is unreachable")
            return dict(os.environ)
        self.serve._model_env = flaky
        self.serve.NET_RETRY = 0.05
        self.serve.current()
        self.wait_done()
        self.assertEqual(len(tries), 3)
        self.assertIsNone(self.serve._last["error"])
        self.assertEqual(self.serve._last["report"], REPORT)

    def test_gives_up_when_the_network_never_comes(self):
        def down():
            raise OSError("network is unreachable")
        self.serve._model_env = down
        self.serve.NET_RETRY, self.serve.NET_WAIT = 0.05, 0.3
        self.serve.current()
        self.wait_done()
        self.assertEqual(self.serve._last["error"], "OSError")
        self.assertEqual(self.n_calls(), 0)

    def tearDown(self):
        os.environ.pop("FAKE_SLEEP", None)


if __name__ == "__main__":
    unittest.main()
