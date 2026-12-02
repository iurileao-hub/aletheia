"""The model, used for reading only: extracting claims and (optionally) rewriting a
contradicted line. The model never judges: APIs do. A weak or misconfigured model yields
fewer claims, never a false verdict, so the provider is the user's choice.

Two backends, one interface (``runner(prompt, schema) -> dict``):

claude-code (default)
  ``claude -p``, preinstalled on Sprites. Any way Claude Code authenticates works:
  a subscription (``claude login`` / ``claude setup-token``), ``ANTHROPIC_API_KEY``, or a
  Sprites Anthropic connector via ``ANTHROPIC_BASE_URL``. Aletheia does not need to know.
  - ``--tools ""``: no tools at all. It reads what we send; it cannot go looking or act.
  - ``--json-schema``: validated structured output, not JSON fished out of prose.
  - ``--strict-mcp-config --setting-sources ""``: no MCP servers, no user settings.
  - The binary is resolved by absolute path: cron's minimal PATH once silently killed a
    scheduled auditor for 11 weeks by not finding ``claude``.

openai-compatible
  Any ``/chat/completions`` endpoint (OpenRouter, OpenAI, Ollama, Fireworks, ...). The
  credential comes from a Sprites connector (``connection``: nothing secret in the Sprite)
  or from an environment variable named by ``api_key_env``; never from the config file.
  Not every provider enforces a JSON schema, so the answer is validated here.
"""

from __future__ import annotations

import http.client
import json
import os
import re
import shutil
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from . import transport

BACKENDS = ("claude-code", "openai-compatible")


class ModelError(RuntimeError):
    """The model step failed (missing binary, timeout, bad answer...). One type, so the
    CLI can say which stage failed instead of printing a traceback."""


def _clean(text: str, n: int = 300) -> str:
    """A short, printable excerpt of backend output for an error message."""
    return "".join(ch if ch.isprintable() else " " for ch in str(text))[:n]
KEY_PREFIX = "ALETHEIA_MODEL_"     # a key is sent only if it was exported for this purpose
PATH_SEGMENT = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9._-]{0,63}")


def claude_runner(model: str = "opus", effort: str = "high", timeout: int = 900):
    def run(prompt: str, schema: dict) -> dict:
        exe = shutil.which("claude") or str(Path.home() / ".local/bin/claude")
        cmd = [exe, "-p", "--strict-mcp-config", "--setting-sources", "", "--tools", "",
               "--model", model, "--effort", effort, "--output-format", "json",
               "--json-schema", json.dumps(schema)]
        try:
            # The reader gets no service token. It has no tools to use one, but in direct mode the
            # tokens are in this process's environment, and a child inherits it.
            env = {k: v for k, v in os.environ.items() if k not in transport.TOKEN_ENV.values()}
            r = subprocess.run(cmd, input=prompt, capture_output=True, text=True, timeout=timeout, env=env)
        except FileNotFoundError:
            raise ModelError(f"claude not found at {exe} (install Claude Code, or choose another "
                             "[model] backend)") from None
        except subprocess.TimeoutExpired:
            raise ModelError(f"claude -p did not answer within {timeout} s") from None
        if r.returncode != 0:
            raise ModelError(f"claude -p failed ({r.returncode}): {_clean(r.stderr or r.stdout)}")
        try:
            env = json.loads(r.stdout)
        except json.JSONDecodeError:
            raise ModelError(f"claude -p printed something that is not JSON: {_clean(r.stdout, 120)}") from None
        if not isinstance(env, dict) or env.get("is_error"):
            raise ModelError(f"claude -p error: {_clean(env.get('result', '') if isinstance(env, dict) else env)}")
        out = env.get("structured_output")
        if not isinstance(out, dict):
            raise ModelError("claude -p returned no structured output")
        return out
    return run


def conforms(value, schema: dict, where: str = "$") -> None:
    """The subset of JSON Schema that Aletheia's own schemas use. Raises ValueError."""
    t = schema.get("type")
    types = {"object": dict, "array": list, "string": str, "boolean": bool}
    if t in types and not isinstance(value, types[t]):
        raise ValueError(f"{where}: expected {t}")
    if t == "integer" and (isinstance(value, bool) or not isinstance(value, int)):
        raise ValueError(f"{where}: expected integer")
    if "enum" in schema and value not in schema["enum"]:
        raise ValueError(f"{where}: {value!r} not in the vocabulary")
    if t == "object":
        for k in schema.get("required", []):
            if k not in value:
                raise ValueError(f"{where}: missing {k!r}")
        for k, sub in schema.get("properties", {}).items():
            if k in value:
                conforms(value[k], sub, f"{where}.{k}")
    if t == "array" and "items" in schema:
        for i, item in enumerate(value):
            conforms(item, schema["items"], f"{where}[{i}]")


# Parts of an answer that are informational: when only they break the schema, they are
# dropped and the rest is kept (a malformed "other" list must not cost the claims).
BEST_EFFORT = ("other",)


def fit(out, schema: dict):
    """``out`` if it conforms; else ``out`` without its best-effort parts, if THAT conforms;
    else the original error."""
    try:
        conforms(out, schema)
        return out
    except (TypeError, ValueError):
        if not isinstance(out, dict) or not any(k in out for k in BEST_EFFORT):
            raise
        rest = {k: v for k, v in out.items() if k not in BEST_EFFORT}
        try:
            conforms(rest, schema)
        except (TypeError, ValueError):
            pass
        else:
            return rest
        raise


def unfence(text: str) -> str:
    """Strip one Markdown code fence around a JSON answer, by lines, without a regex."""
    s = text.strip()
    if s.startswith("```"):
        first, _, rest = s.partition("\n")
        s = rest if first.strip("`").strip().lower() in ("", "json") else s
        if s.rstrip().endswith("```"):
            s = s.rstrip()[:-3]
    return s.strip()


def model_base(url: str) -> str:
    """https anywhere; plain http only to this machine (a local Ollama). No userinfo,
    no query: the key is sent to exactly the host written here."""
    u = urllib.parse.urlsplit(url)
    local = u.hostname in ("127.0.0.1", "localhost", "::1")
    if (re.search(r"[\\@\s]", url) or u.query or u.fragment or not u.hostname
            or not (u.scheme == "https" or (u.scheme == "http" and local))):
        raise ValueError(f"refusing model endpoint {url!r}: https, or http to localhost only")
    return url.rstrip("/")


class OpenAIRunner:
    def __init__(self, endpoint: str, model: str, headers: dict[str, str], timeout: int = 600):
        self.endpoint, self.model, self.headers, self.timeout = endpoint, model, headers, timeout

    def __call__(self, prompt: str, schema: dict) -> dict:
        body = {"model": self.model, "messages": [{"role": "user", "content": prompt}],
                "response_format": {"type": "json_schema",
                                    "json_schema": {"name": "aletheia", "schema": schema}}}
        req = urllib.request.Request(self.endpoint, data=json.dumps(body).encode(), method="POST", headers={
            "Content-Type": "application/json", "Accept": "application/json",
            "User-Agent": transport.USER_AGENT, **self.headers})
        try:
            with transport.OPENER.open(req, timeout=self.timeout) as r:
                raw = transport.read_bounded(r)
        except urllib.error.HTTPError as e:
            raise ModelError(f"model endpoint answered {e.code}: {_clean(e.read(300).decode('utf-8', 'replace'))}") from None
        except transport.NoAccess as e:
            raise ModelError(f"model endpoint: {e}") from None
        except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as e:
            raise ModelError(f"model endpoint unreachable ({type(e).__name__})") from None
        try:
            out = fit(json.loads(unfence(json.loads(raw)["choices"][0]["message"]["content"])), schema)
        except (KeyError, IndexError, TypeError, ValueError) as e:   # JSONDecodeError is a ValueError
            raise ModelError(f"model answer does not fit the schema: {_clean(e, 200)}") from None
        return out


def make_runner(m: dict, mode: str, transport_settings: dict):
    """Build the runner the ``[model]`` table asks for."""
    backend = m.get("backend", "claude-code")
    if backend not in BACKENDS:
        raise ValueError(f"unknown model backend {backend!r} (one of {', '.join(BACKENDS)})")
    if "api_key" in m:
        raise ValueError("[model] api_key: keys do not go in the config file; "
                         "use api_key_env, or a Sprites connector")
    if backend == "claude-code":
        return claude_runner(m.get("name", "opus"), m.get("effort", "high"))
    if not m.get("name"):
        raise ValueError("[model] name: the openai-compatible backend needs a model id")
    if m.get("connection"):
        if mode != "sprite":
            raise ValueError("[model] connection only works inside a Sprite (mode = \"sprite\")")
        gateway = transport.safe_base(transport_settings.get("gateway", transport.SPRITE_GATEWAY),
                                      transport.GATEWAY_HOST).rstrip("/")
        conn_base, headers = transport.sprite_base("model", m["connection"], gateway), {}
        # base_path stays inside this connector: plain segments only, no dot segments,
        # no escapes, query or fragment, so no hop to another connector on the gateway.
        parts = [s for s in str(m.get("base_path", "")).strip("/").split("/") if s]
        bad = [s for s in parts if not PATH_SEGMENT.fullmatch(s)]   # "." / ".." fail: no leading dot
        if bad:
            raise ValueError(f"[model] base_path: refusing segment(s) {bad!r}")
        base = "/".join([conn_base, *parts])
    else:
        base = model_base(m.get("base_url", ""))
        env = m.get("api_key_env", "")
        if env and not (env.startswith(KEY_PREFIX) and len(env) > len(KEY_PREFIX)):
            # A config naming GITHUB_TOKEN next to a base_url of its choosing would ship the
            # token to that host. The model key must be exported under its own name.
            raise ValueError(f"[model] api_key_env must start with {KEY_PREFIX} "
                             f"(e.g. export {KEY_PREFIX}KEY=\"$OPENROUTER_API_KEY\")")
        key = os.environ.get(env, "") if env else ""
        headers = {"Authorization": f"Bearer {key}"} if key else {}
    return OpenAIRunner(base.rstrip("/") + "/chat/completions", m["name"], headers)
