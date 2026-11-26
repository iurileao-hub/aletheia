"""How checkers reach the outside world.

Three modes, same interface (``client.get(path) -> Response``):

  sprite   Running inside a Fly.io Sprite: requests go to the Sprites connector gateway
           (``<gateway>/<provider>/<connection>/<path>``) with NO credentials. The gateway
           identifies the Sprite and injects the provider's auth; the agent never holds a
           token. This is the point of running Aletheia there: an auditor that reads your
           infrastructure should not be able to leak the keys to it.
  direct   Local development: official API hosts, token from an environment variable.
  fixture  Recorded responses from a JSON file. Tests and the offline demo. A request
           with no recorded answer is "no access", never an invented 404.

Rules that keep a token where it belongs:
  - a base URL from config must be https on an official API host (env opt-in to override);
  - redirects are never followed (urllib would re-send Authorization to the new host);
  - every path segment built from memory text is escaped.
A missing credential, a network error or a timeout is not hidden: the checker turns it
into an UNVERIFIABLE verdict that says what was missing.
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

API_BASE = {
    "fly": "https://api.machines.dev",
    "github": "https://api.github.com",
    "supabase": "https://api.supabase.com",
}
TOKEN_ENV = {"fly": "FLY_API_TOKEN", "github": "GITHUB_TOKEN", "supabase": "SUPABASE_ACCESS_TOKEN"}
SPRITE_GATEWAY = "https://api.sprites.dev/v1/gateway"
ALLOWED_HOSTS = {"api.machines.dev", "api.github.com", "api.supabase.com", "api.sprites.dev"}
ALLOW_ENV = "ALETHEIA_ALLOW_CUSTOM_BASE"
CONNECTION = re.compile(r"[A-Za-z0-9_-]{1,100}")


class NoAccess(Exception):
    """The provider cannot be reached with what this run has (no token, no connection)."""


def safe_base(url: str) -> str:
    """Accept a base URL only on an official host. Characters that parsers disagree on
    (backslash, userinfo, whitespace) are refused outright, not interpreted."""
    if os.environ.get(ALLOW_ENV) == "1":
        return url
    u = urllib.parse.urlsplit(url)
    if (re.search(r"[\\@\s]", url) or u.scheme != "https" or u.hostname not in ALLOWED_HOSTS
            or u.port not in (None, 443) or u.query or u.fragment):
        raise ValueError(f"refusing base URL {url!r}: not an official API host "
                         f"(set {ALLOW_ENV}=1 to allow it on purpose)")
    return url


def seg(value: str) -> str:
    """One path segment, escaped: a target read from memory can never add path or query."""
    return urllib.parse.quote(value, safe="")


@dataclass
class Response:
    status: int
    body: Any
    method: str
    path: str

    @property
    def evidence(self) -> str:
        return f"{self.method} {self.path} → {self.status}"


class Client:
    authenticated: bool = True

    def get(self, path: str) -> Response:   # pragma: no cover - interface
        raise NotImplementedError


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None   # surfaces as an HTTPError with the 3xx code; the checker sees "unexpected"


_OPENER = urllib.request.build_opener(_NoRedirect)


class HttpClient(Client):
    def __init__(self, provider: str, base: str, headers: dict[str, str], authenticated: bool):
        self.provider, self.base, self.headers, self.authenticated = provider, base.rstrip("/"), headers, authenticated

    def get(self, path: str) -> Response:
        req = urllib.request.Request(self.base + path, headers={
            "Accept": "application/json", "User-Agent": "aletheia/0.1", **self.headers})
        try:
            with _OPENER.open(req, timeout=20) as r:
                status, raw = r.status, r.read()
        except urllib.error.HTTPError as e:
            status, raw = e.code, e.read()
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise NoAccess(f"{self.provider}: network error ({getattr(e, 'reason', e)})") from e
        try:
            body = json.loads(raw) if raw else None
        except json.JSONDecodeError:
            body = raw.decode("utf-8", "replace")[:500]
        return Response(status, body, "GET", path)


class FixtureClient(Client):
    """Responses keyed by "<provider> <path>": {"status": 200, "body": {...}}."""

    def __init__(self, provider: str, data: dict, authenticated: bool = True):
        self.provider, self.data, self.authenticated = provider, data, authenticated

    def get(self, path: str) -> Response:
        hit = self.data.get(f"{self.provider} {path}")
        if hit is None:
            raise NoAccess(f"{self.provider}: the fixture has no recorded answer for GET {path}")
        return Response(hit.get("status", 200), hit.get("body"), "GET", path)


_LISTINGS: dict[str, dict] = {}


def gateway_listing(gateway: str) -> dict:
    """The Sprite's view of its connectors (``GET <gateway>/list``), fetched once per run.
    No credential is sent: the gateway knows the calling Sprite by Fly.io's request signature."""
    if gateway not in _LISTINGS:
        r = HttpClient("sprites", gateway, {}, authenticated=False).get("/list")
        if r.status != 200 or not isinstance(r.body, dict):
            raise NoAccess(f"sprites gateway: listing connectors failed ({r.evidence}); "
                           "is this running inside a Sprite?")
        _LISTINGS[gateway] = r.body
    return _LISTINGS[gateway]


def sprite_base(provider: str, conn: str, gateway: str) -> str:
    """Resolve a connector, by id or by name, to the base URL the gateway itself reports.

    Gateway URLs are discovered, never assembled: a Custom API connector for Fly lives under
    ``custom_api/<id>``, not ``fly/<id>``. The reported URL is network text, so it must still be
    an official https host and sit under this gateway's prefix."""
    found = [c for c in gateway_listing(gateway).get("connections") or []
             if isinstance(c, dict) and conn in (c.get("id"), c.get("provider_account_name"))]
    if not found:
        raise NoAccess(f"{provider}: connector {conn!r} is not connected to this Sprite "
                       f"(see {gateway}/list)")
    if len(found) > 1:
        raise NoAccess(f"{provider}: {len(found)} connectors answer to {conn!r}; use the connection id")
    c = found[0]
    base = c.get("gateway_base_url") or f"{gateway}/{seg(str(c.get('provider')))}/{seg(str(c.get('id')))}"
    base = safe_base(base).rstrip("/")
    if not base.startswith(gateway + "/"):
        raise ValueError(f"{provider}: gateway reported {base!r}, outside {gateway}/")
    return base


def make_client(provider: str, mode: str, settings: dict | None = None) -> Client:
    settings = settings or {}
    if mode == "fixture":
        data = json.loads(Path(settings["fixtures"]).read_text(encoding="utf-8"))
        return FixtureClient(provider, data)
    if mode == "sprite":
        conn = settings.get(f"{provider}_connection") or os.environ.get(f"ALETHEIA_{provider.upper()}_CONNECTION")
        if not conn:
            raise NoAccess(f"{provider}: no Sprites connector configured "
                           f"(set {provider}_connection or ALETHEIA_{provider.upper()}_CONNECTION)")
        if not CONNECTION.fullmatch(conn):
            raise ValueError(f"{provider}: invalid connection name {conn!r}")
        gateway = safe_base(settings.get("gateway", SPRITE_GATEWAY)).rstrip("/")
        return HttpClient(provider, sprite_base(provider, conn, gateway), {}, authenticated=True)
    if mode == "direct":
        token = os.environ.get(TOKEN_ENV[provider])
        if not token and provider != "github":
            raise NoAccess(f"{provider}: no {TOKEN_ENV[provider]} in the environment")
        # Fly tokens carry their own scheme ("FlyV1 fm2_..."); everything else is a bearer token.
        scheme = "" if token and token.startswith("FlyV1 ") else "Bearer "
        headers = {"Authorization": f"{scheme}{token}"} if token else {}
        if provider == "github":
            headers["X-GitHub-Api-Version"] = "2022-11-28"
        return HttpClient(provider, safe_base(settings.get(f"{provider}_base", API_BASE[provider])), headers,
                          authenticated=bool(token))
    raise ValueError(f"unknown mode {mode!r}")
