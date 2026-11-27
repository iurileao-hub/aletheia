"""A read-only page that checks the live demo memory against the world when someone visits.

Runs inside the Sprite as a service with an HTTP port, so the Sprite wakes on a request:

    sprite-env services create aletheia-page --cmd /usr/bin/python3 \
        --args /home/sprite/aletheia/demo/live/serve.py --http-port 8080

A visit when the last check is MIN_INTERVAL seconds old or more starts a new `aletheia scan` in the
background: the visitor sees the previous result at once, with its time, and the page reloads itself when
the new one is due. The visit that wakes the Sprite always finds a stale check, so it always checks again. The memory is a private copy of the demo memory that is
never rewritten: this page has no --apply, no form, and reads nothing from the request but its path.
The model is called only when the memory changes; a normal visit costs a few GETs through the
connectors and no model call, because extracted claims are cached by file content.
"""
from __future__ import annotations

import html
import json
import os
import shutil
import signal
import subprocess
import threading
import time
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
WORK = Path(os.environ.get("ALETHEIA_PAGE_DIR", Path.home() / "aletheia-page"))
PORT = int(os.environ.get("PORT", "8080"))
MIN_INTERVAL = int(os.environ.get("ALETHEIA_PAGE_INTERVAL", "60"))   # s; a visit within this window sees the previous check
GATEWAY_LIST = "https://api.sprites.dev/v1/gateway/list"
REPO = "https://github.com/iurileao-hub/aletheia"
ALETHEIA = shutil.which("aletheia") or str(Path.home() / ".local/bin/aletheia")   # services get a short PATH

_lock = threading.Lock()
_last: dict = {"at": 0.0, "took": 0.0, "report": None, "error": None}
_run: dict = {"proc": None, "wall0": 0.0, "mono0": 0.0, "stale": False}
SLEPT = 30   # s of wall time the monotonic clock did not see: the Sprite slept during this check
PROBE = False   # set when run as the service: log per-family connect times while the network is not back
NET_WAIT, NET_RETRY = 90, 3   # s: how long to wait for the network after a wake, and between tries


def _prepare() -> None:
    """A private copy of the demo, made once. The memory in it is never modified."""
    if not (WORK / "memory").exists():
        WORK.mkdir(mode=0o700, parents=True, exist_ok=True)
        shutil.copy(HERE / "aletheia.toml", WORK / "aletheia.toml")
        shutil.copytree(HERE / "memory", WORK / "memory")


def _log(msg: str) -> None:
    """One line per event in the page's own log, so a wake-up can be read afterwards. No visitor data."""
    try:
        with open(WORK / "page.log", "a", encoding="utf-8") as f:
            f.write(f"{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ} mono={time.monotonic():.1f} {msg}\n")
    except OSError:
        pass


def _model_env() -> dict:
    with urllib.request.urlopen(GATEWAY_LIST, timeout=8) as r:
        conns = json.load(r)["connections"]
    base = next(c["gateway_base_url"] for c in conns if c["provider"] == "anthropic")
    return dict(os.environ, ANTHROPIC_BASE_URL=base, ANTHROPIC_API_KEY="placeholder-the-gateway-injects-the-real-one")


def _slept() -> bool:
    """True when the running check crossed a Sprite sleep. A sleeping Sprite is frozen, not stopped: on waking,
    the wall clock jumps ahead while the monotonic clock does not, and an in-flight check resumes with dead
    connections. Such a check is thrown away and run again."""
    return (time.time() - _run["wall0"]) - (time.monotonic() - _run["mono0"]) > SLEPT


def _kill(p: subprocess.Popen) -> None:
    """The whole process group, so no child holds the pipes open."""
    try:
        os.killpg(p.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def _probe() -> None:
    """Diagnostic for slow wakes: time TCP + TLS to the gateway over IPv4 and IPv6 separately, into page.log."""
    import socket
    import ssl
    host = "api.sprites.dev"
    for fam, name in ((socket.AF_INET, "v4"), (socket.AF_INET6, "v6")):
        t0 = time.monotonic()
        try:
            addr = socket.getaddrinfo(host, 443, fam, socket.SOCK_STREAM)[0][4][0]
            with socket.create_connection((addr, 443), timeout=5) as raw:
                with ssl.create_default_context().wrap_socket(raw, server_hostname=host):
                    pass
            _log(f"probe {name} {addr}: ok in {time.monotonic() - t0:.2f} s")
        except Exception as e:
            _log(f"probe {name}: {type(e).__name__}: {e} after {time.monotonic() - t0:.2f} s")


def _wait_network() -> dict:
    """Right after a Sprite wakes, the process runs before the network is back. Retry the gateway for a while
    instead of failing the first check of every visit that wakes the Sprite."""
    t0 = time.monotonic()
    while True:
        try:
            env = _model_env()
            if time.monotonic() - t0 > 1:
                _log(f"network back after {time.monotonic() - t0:.1f} s")
            return env
        except Exception as e:
            _log(f"gateway not reachable yet: {type(e).__name__}: {e}")
            if PROBE:
                _probe()
            if time.monotonic() - t0 > NET_WAIT:
                raise
            time.sleep(NET_RETRY)


def _check() -> None:
    for _ in range(3):
        _run.update(wall0=time.time(), mono0=time.monotonic(), stale=False)
        try:
            p = subprocess.Popen([ALETHEIA, "scan", "--json"], cwd=WORK, env=_wait_network(),
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
            _run["proc"] = p
            try:
                out, _ = p.communicate(timeout=180)
            except subprocess.TimeoutExpired:
                _kill(p)
                p.communicate()
                raise
            if _run["stale"] or _slept():
                continue
            if p.returncode not in (0, 1, 3):
                raise RuntimeError(f"aletheia exited with {p.returncode}")
            _last.update(report=json.loads(out), error=None)
        except Exception as e:  # the page keeps the previous result and says the check failed
            if _run["stale"] or _slept():
                continue
            _last["error"] = type(e).__name__
            _log(f"check failed: {type(e).__name__}: {e}")
        finally:
            _run["proc"] = None
        break
    else:
        _last["error"] = "SpriteSlept"
    _last.update(at=time.time(), took=time.monotonic() - _run["mono0"])   # monotonic: a sleep is not work
    _log(f"check done in {_last['took']:.1f} s, error={_last['error']}")


def current() -> dict:
    """The last check, and whether a new one is running. A stale visit starts one in the background, so
    the visitor sees the previous result at once and the page reloads itself when the new one is due."""
    if _lock.locked() and _slept():   # the visit that wakes the Sprite: kill the frozen check, it starts over
        _run["stale"] = True
        if (p := _run["proc"]) is not None:
            _kill(p)
    if time.time() - _last["at"] >= MIN_INTERVAL and _lock.acquire(blocking=False):
        _run.update(wall0=time.time(), mono0=time.monotonic(), stale=False)

        def run():
            try:
                _check()
            finally:
                _lock.release()
        threading.Thread(target=run, daemon=True).start()
    return dict(_last, checking=_lock.locked())


E = html.escape
STATUS = {"contradicted": ("Contradicted", "memory says one thing, the API another"),
          "unverifiable": ("Unverifiable", "we could not see, so we do not guess"),
          "confirmed": ("Confirmed", "the API agrees with memory")}


def render(state: dict) -> str:
    memory = (WORK / "memory" / "project_infra.md").read_text(encoding="utf-8").splitlines()
    rep = state["report"] or {"results": []}
    by = {k: [r for r in rep["results"] if r["verdict"]["status"] == k] for k in STATUS}
    rank = {"contradicted": 0, "unverifiable": 1, "confirmed": 2}
    lines = []
    for n, text in enumerate(memory, 1):
        st = min((r["verdict"]["status"] for r in rep["results"] if r["claim"]["line"] == n),
                 key=rank.get, default="")
        lines.append(f'<div class="ln {st}"><span class="no">{n}</span>{E(text) or "&nbsp;"}</div>')
    sections = []
    for k, (title, gloss) in STATUS.items():
        if not by[k]:
            continue
        items = "".join(
            f'<li><code>{E(r["claim"]["kind"])}</code> <b>{E(r["claim"]["target"])}</b>'
            f' <span class="where">line {r["claim"]["line"]}</span><br>{E(r["verdict"]["observed"])}'
            + "".join(f'<div class="ev">{E(e)}</div>' for e in r["verdict"]["evidence"]) + "</li>"
            for r in by[k])
        sections.append(f'<section class="{k}"><h2>{title} <span>{len(by[k])}</span></h2>'
                        f'<p class="gloss">{gloss}</p><ul>{items}</ul></section>')
    if not state["at"]:
        return (f'<!doctype html><meta charset="utf-8"><meta http-equiv="refresh" content="12"><title>Aletheia</title>'
                f'<body style="background:#101214;color:#e4e6e8;font:18px system-ui;padding:40px">'
                f'Aletheia just woke up and is running its first check against the live APIs. '
                f'Right after a wake this can take a few minutes; this page reloads by itself.</body>')
    when = datetime.fromtimestamp(state["at"], timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    ago = int(time.time() - state["at"])
    refresh = '<meta http-equiv="refresh" content="12">' if state["checking"] else ""
    running = ('<p class="run">Checking now, against the live APIs. Right after the Sprite wakes this can take a few '
               'minutes (its network comes back first); this page reloads by itself.</p>'
               if state["checking"] else "")
    err = f'<p class="err">The last check failed ({E(state["error"])}); showing the one before it.</p>' if state["error"] else ""
    return f"""<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Aletheia: live check</title>{refresh}
<style>
:root{{--bg:#101214;--fg:#e4e6e8;--mute:#8b9298;--red:#ff7a6b;--amber:#e8c06a;--green:#7fd49a;--line:#23272b}}
*{{box-sizing:border-box}} body{{margin:0;background:var(--bg);color:var(--fg);font:16px/1.5 system-ui,sans-serif}}
main{{max-width:980px;margin:0 auto;padding:40px 22px 60px}}
h1{{font-size:30px;margin:0}} .tag{{color:var(--mute);margin:4px 0 22px}}
.when{{border:1px solid var(--line);border-radius:10px;padding:12px 16px;margin-bottom:26px}}
.when b{{color:var(--green)}} .err{{color:var(--red)}} .run{{color:var(--amber);margin:6px 0 0}}
.mem{{font:14px/1.6 ui-monospace,'DejaVu Sans Mono',monospace;background:#0b0c0e;border:1px solid var(--line);border-radius:10px;padding:14px 0;overflow-x:auto}}
.ln{{padding:0 16px 0 calc(16px + 2.2em);text-indent:-2.2em;white-space:pre-wrap}} .no{{display:inline-block;width:2.2em;text-indent:0;color:#4b5258}}
.ln.contradicted{{background:#ff7a6b1f;box-shadow:inset 3px 0 var(--red)}}
.ln.unverifiable{{background:#e8c06a14;box-shadow:inset 3px 0 var(--amber)}}
.ln.confirmed{{box-shadow:inset 3px 0 var(--green)}}
h2{{font-size:19px;margin:30px 0 2px}} h2 span{{color:var(--mute);font-weight:400}}
.contradicted h2{{color:var(--red)}} .unverifiable h2{{color:var(--amber)}} .confirmed h2{{color:var(--green)}}
.gloss{{color:var(--mute);margin:0 0 8px;font-size:14px}} ul{{list-style:none;padding:0;margin:0}}
li{{border-top:1px solid var(--line);padding:10px 0}} code{{color:var(--mute)}} .where{{color:var(--mute);font-size:13px}}
.ev{{font:13px ui-monospace,monospace;color:var(--mute)}} footer{{margin-top:40px;color:var(--mute);font-size:14px}}
a{{color:var(--fg)}}
</style><main>
<h1>Aletheia</h1><p class="tag">Your agent's memory, held against the world. This Sprite sleeps until someone visits;
then it wakes up and checks the memory below against the Fly and GitHub APIs, through Sprites connectors.</p>
<div class="when">Checked <b>{when}</b> ({ago} s ago, took {state["took"]:.1f} s). Visits within {MIN_INTERVAL} s of a
check see that check.{running}{err}</div>
<div class="mem">{"".join(lines)}</div>
{"".join(sections)}
<footer>Read-only: this page never rewrites the memory and takes no input. The memory was written for the demo;
the Fly and GitHub names are real public resources. Code: <a href="{REPO}">{REPO}</a></footer>
</main></html>"""


class Page(BaseHTTPRequestHandler):
    server_version = "aletheia-page"
    sys_version = ""

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_GET(self) -> None:
        if self.path.split("?")[0] != "/":
            return self._send(404, b"not found\n", "text/plain; charset=utf-8")
        self._send(200, render(current()).encode("utf-8"), "text/html; charset=utf-8")

    do_HEAD = do_GET

    def log_message(self, fmt, *args) -> None:  # no visitor addresses in the logs
        pass


if __name__ == "__main__":
    PROBE = True
    _prepare()
    ThreadingHTTPServer(("0.0.0.0", PORT), Page).serve_forever()
