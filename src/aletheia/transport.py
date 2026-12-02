"""How checkers reach the outside world.

Three modes, same interface (``client.get(path) -> Response``):

  sprite   Running inside a Fly.io Sprite: requests go to the Sprites connector gateway
           with NO credentials. The gateway identifies the Sprite and injects the
           provider's auth; the agent never holds the token of what it audits. An auditor
           that reads your infrastructure should not be able to leak the keys to it.
  direct   Local development: each provider's official API host, token from an
           environment variable.
  fixture  Recorded responses from a JSON file. Tests and the offline demo. A request
           with no recorded answer is "no access", never an invented 404.

Rules that keep a token where it belongs:
  - each credential goes to its own provider's host only (a Fly token never to GitHub);
    a different base needs ALETHEIA_ALLOW_CUSTOM_BASE=1, set on purpose by the user;
  - redirects are never followed (urllib would re-send Authorization to the new host);
  - a token with whitespace or control characters is refused before any request, and the
    error never repeats the value;
  - every path segment built from memory text is escaped;
  - in a Sprite, a connector is resolved from the gateway's own listing, must be the
    provider it is used for, and its URL must be exactly ``<gateway>/<provider>/<id>``.
A missing credential, a network error, a timeout or a truncated answer is not hidden: the
checker turns it into an UNVERIFIABLE verdict that says what was missing.
"""

from __future__ import annotations

import http.client
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import __version__

API_BASE = {
    "fly": "https://api.machines.dev",
    "github": "https://api.github.com",
    "supabase": "https://api.supabase.com",
    "vercel": "https://api.vercel.com",
}
TOKEN_ENV = {"fly": "FLY_API_TOKEN", "github": "GITHUB_TOKEN", "supabase": "SUPABASE_ACCESS_TOKEN",
             "vercel": "VERCEL_TOKEN"}
SPRITE_GATEWAY = "https://api.sprites.dev/v1/gateway"
USER_AGENT = f"aletheia/{__version__}"
GATEWAY_HOST = "api.sprites.dev"
ALLOW_ENV = "ALETHEIA_ALLOW_CUSTOM_BASE"
CONNECTION = re.compile(r"[A-Za-z0-9_-]{1,100}")
MAX_BODY = 5_000_000
# A connector serves a provider if it is that provider's native connector, or a Custom API
# connector pointed at that provider's official host.
NATIVE = {"fly": "fly", "github": "github", "supabase": None, "vercel": None}


class NoAccess(Exception):
    """The provider cannot be reached with what this run has (no token, no connection)."""


def _host(url: str) -> str | None:
    return urllib.parse.urlsplit(url).hostname


def safe_base(url: str, host: str) -> str:
    """Accept a base URL only on the one host this credential belongs to. Characters that
    parsers disagree on (backslash, userinfo, whitespace) are refused, not interpreted."""
    if os.environ.get(ALLOW_ENV) == "1":
        return url
    u = urllib.parse.urlsplit(url)
    if (not isinstance(url, str) or re.search(r"[\\@\s]", url) or u.scheme != "https" or u.hostname != host
            or u.port not in (None, 443) or u.query or u.fragment):
        raise ValueError(f"refusing base URL {url!r}: not {host} "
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
    headers: dict[str, str] = field(default_factory=dict)   # lower-cased names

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


OPENER = urllib.request.build_opener(_NoRedirect)


def read_bounded(fh, limit: int | None = None) -> bytes:
    """The body, or NoAccess: never more than the limit, never less than announced.
    (``read(n)`` returns a short body silently when the peer hangs up early.)"""
    limit = MAX_BODY if limit is None else limit
    data = fh.read(limit + 1)
    if len(data) > limit:
        raise NoAccess(f"response larger than {limit} bytes; not read")
    announced = getattr(fh, "headers", None) and fh.headers.get("Content-Length")
    if announced and announced.isdigit() and len(data) < int(announced):
        raise NoAccess(f"response truncated ({len(data)} of {announced} bytes)")
    return data


class HttpClient(Client):
    def __init__(self, provider: str, base: str, headers: dict[str, str], authenticated: bool):
        self.provider, self.base, self.headers, self.authenticated = provider, base.rstrip("/"), headers, authenticated

    def get(self, path: str) -> Response:
        req = urllib.request.Request(self.base + path, headers={
            "Accept": "application/json", "User-Agent": USER_AGENT, **self.headers})
        try:
            with OPENER.open(req, timeout=20) as r:
                status, hdrs, raw = r.status, dict(r.headers.items()), read_bounded(r)
        except urllib.error.HTTPError as e:
            status, hdrs = e.code, dict(e.headers.items()) if e.headers else {}
            raw = read_bounded(e) if e.fp else b""
        except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as e:
            # IncompleteRead, RemoteDisconnected, ...: a half answer is no answer
            raise NoAccess(f"{self.provider}: network error ({type(e).__name__})") from None
        try:
            body = json.loads(raw) if raw else None
        except (json.JSONDecodeError, UnicodeDecodeError):
            body = raw.decode("utf-8", "replace")[:500]
        return Response(status, body, "GET", path, {k.lower(): v for k, v in hdrs.items()})


class FixtureClient(Client):
    """Responses keyed by "<provider> <path>": {"status": 200, "body": {...}, "headers": {...}}."""

    def __init__(self, provider: str, data: dict, authenticated: bool = True):
        self.provider, self.data, self.authenticated = provider, data, authenticated

    def get(self, path: str) -> Response:
        hit = self.data.get(f"{self.provider} {path}")
        if hit is None:
            raise NoAccess(f"{self.provider}: the fixture has no recorded answer for GET {path}")
        return Response(hit.get("status", 200), hit.get("body"), "GET", path,
                        {k.lower(): v for k, v in (hit.get("headers") or {}).items()})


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


def _serves(c: dict, provider: str) -> bool:
    if provider not in API_BASE:          # the model: any connector the user chose, except one
        return not any(_serves(c, p) for p in API_BASE)   # that reaches audited infrastructure
    if c.get("provider") == NATIVE[provider]:
        return True
    info = c.get("provider_info") if isinstance(c.get("provider_info"), dict) else {}
    base = c.get("base_api_url") or info.get("base_api_url") or ""
    return c.get("provider") == "custom_api" and isinstance(base, str) and _host(base) == _host(API_BASE[provider])


def sprite_base(provider: str, conn: str, gateway: str) -> str:
    """Resolve a connector, by id or by name, to the base URL the gateway itself reports.

    Gateway URLs are discovered, never assembled: a Custom API connector for Fly lives under
    ``custom_api/<id>``, not ``fly/<id>``. The listing is network text, so the connector must
    serve this provider (a "fly" connection that resolves to a GitHub connector is refused),
    and its URL must be exactly ``<gateway>/<provider>/<id>``: no other connector, no dot
    segments, nothing after."""
    found = [c for c in gateway_listing(gateway).get("connections") or []
             if isinstance(c, dict) and conn in (c.get("id"), c.get("provider_account_name"))]
    if not found:
        raise NoAccess(f"{provider}: connector {conn!r} is not connected to this Sprite "
                       f"(see {gateway}/list)")
    if len(found) > 1:
        raise NoAccess(f"{provider}: {len(found)} connectors answer to {conn!r}; use the connection id")
    c = found[0]
    if not _serves(c, provider):
        raise NoAccess(f"{provider}: connector {conn!r} is a {c.get('provider')!r} connector, "
                       f"not one for {provider}")
    cid, cprov, base = c.get("id"), c.get("provider"), c.get("gateway_base_url")
    if not (isinstance(cid, str) and CONNECTION.fullmatch(cid) and isinstance(cprov, str)
            and CONNECTION.fullmatch(cprov) and isinstance(base, str)):
        raise NoAccess(f"{provider}: the gateway listing for {conn!r} is malformed")
    if base.rstrip("/") != f"{gateway}/{cprov}/{cid}":
        raise ValueError(f"{provider}: gateway reported {base!r}, not {gateway}/{cprov}/{cid}")
    return base.rstrip("/")


def _token(provider: str) -> str:
    token = os.environ.get(TOKEN_ENV[provider], "").strip()
    body = token[len("FlyV1 "):] if token.startswith("FlyV1 ") else token
    if token and (not body or any(ch.isspace() or not ch.isprintable() or ord(ch) > 126 for ch in body)):
        raise NoAccess(f"{provider}: {TOKEN_ENV[provider]} contains whitespace or control characters; "
                       "not sent (value not shown)")
    return token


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
        if not isinstance(conn, str) or not CONNECTION.fullmatch(conn):
            raise ValueError(f"{provider}: invalid connection name {conn!r}")
        gateway = safe_base(settings.get("gateway", SPRITE_GATEWAY), GATEWAY_HOST).rstrip("/")
        return HttpClient(provider, sprite_base(provider, conn, gateway), {}, authenticated=True)
    if mode == "direct":
        token = _token(provider)
        if not token and provider != "github":
            raise NoAccess(f"{provider}: no {TOKEN_ENV[provider]} in the environment")
        # Fly tokens carry their own scheme ("FlyV1 fm2_..."); everything else is a bearer token.
        scheme = "" if token.startswith("FlyV1 ") else "Bearer "
        headers = {"Authorization": f"{scheme}{token}"} if token else {}
        if provider == "github":
            headers["X-GitHub-Api-Version"] = "2022-11-28"
        base = safe_base(settings.get(f"{provider}_base", API_BASE[provider]), _host(API_BASE[provider]))
        return HttpClient(provider, base, headers, authenticated=bool(token))
    raise ValueError(f"unknown mode {mode!r}")
