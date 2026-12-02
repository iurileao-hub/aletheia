"""`aletheia init`: a first aletheia.toml for someone who has never run Aletheia.

It only LOOKS. No network call, no token value printed or written, and the one file it
writes is the config, created exclusively: an existing aletheia.toml is trusted like a
Makefile, and replacing it quietly would be the worst kind of help.

What it looks for, in order:
  memory   --memory if given; else a ./memory folder with .md files; else Claude Code's
           memory for this folder (or the nearest parent that has one); else, if this
           folder has a CLAUDE.md, this folder (its top-level .md files); else it lists the
           Claude Code memories it can see and asks for --memory.
  github   the owner of this folder's `origin` remote, to fill in "?/repo".
  reader   the `claude` CLI.
  tokens   whether FLY_API_TOKEN / GITHUB_TOKEN / SUPABASE_ACCESS_TOKEN / VERCEL_TOKEN are set
           (never their value).
What it never guesses: [fly] org, [github] full_owners, [supabase] full, [vercel] full. Each turns a
404 or a missing entry into "does not exist", so a wrong guess would report live things as
gone. They are written commented out, with what each one claims about your access.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tomllib
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from .transport import TOKEN_ENV

TABLES = ("github", "fly", "supabase", "vercel", "model", "fix")


def claude_code_memory(folder: Path, home: Path, env: dict) -> Path:
    """Where Claude Code keeps the auto memory of a project opened in ``folder``: every
    character of the path that is not a letter or digit becomes "-"."""
    base = Path(env.get("CLAUDE_CONFIG_DIR") or home / ".claude") / "projects"
    return base / re.sub(r"[^A-Za-z0-9]", "-", str(folder)) / "memory"


def _md_count(d: Path) -> int:
    try:
        return sum(1 for p in d.iterdir() if p.suffix == ".md" and not p.name.startswith(".") and p.is_file())
    except OSError:
        return 0


@dataclass
class Found:
    memory: Path | None
    why: str
    candidates: list[Path] = field(default_factory=list)


def find_memory(cwd: Path, home: Path, env: dict, given: str | None = None) -> Found:
    if given:
        p = Path(os.path.expanduser(given))
        p = (p if p.is_absolute() else cwd / p).resolve()
        return Found(p, "given with --memory") if p.is_dir() else Found(None, f"{given}: not a folder")
    local = cwd / "memory"
    if local.is_dir() and _md_count(local):
        return Found(local.resolve(), "the memory/ folder here")
    for d in [cwd, *cwd.parents]:
        cc = claude_code_memory(d, home, env)
        if cc.is_dir() and _md_count(cc):
            return Found(cc, "Claude Code's memory for this folder" if d == cwd
                         else f"Claude Code's memory for {d}")
        if d == home:
            break
    if (cwd / "CLAUDE.md").is_file():
        return Found(cwd.resolve(), "CLAUDE.md and the other top-level .md files of this folder")
    base = claude_code_memory(cwd, home, env).parent.parent
    try:
        cands = [p for p in base.glob("*/memory") if p.is_dir() and _md_count(p)]
    except OSError:
        cands = []
    cands.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return Found(None, "no memory found for this folder", cands[:6])


def github_owner(cwd: Path) -> str:
    """The owner of this folder's `origin` on GitHub, read from git's own config (no network)."""
    try:
        r = subprocess.run(["git", "-C", str(cwd), "remote", "get-url", "origin"],
                           capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    m = re.search(r"github\.com[:/]([A-Za-z0-9](?:[A-Za-z0-9-]{0,38}))/", r.stdout.strip()) if r.returncode == 0 else None
    return m.group(1) if m else ""


def _unignored_state(cwd: Path) -> bool:
    """True when this folder is in a git repo that would commit .aletheia/ (which holds
    lines of your memory)."""
    try:
        inside = subprocess.run(["git", "-C", str(cwd), "rev-parse", "--is-inside-work-tree"],
                                capture_output=True, text=True, timeout=5)
        if inside.returncode != 0:
            return False
        ignored = subprocess.run(["git", "-C", str(cwd), "check-ignore", "-q", ".aletheia/"],
                                 capture_output=True, timeout=5)
        return ignored.returncode != 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _tilde(p: Path, home: Path) -> str:
    try:
        return "~/" + str(p.relative_to(home))
    except ValueError:
        return str(p)


def _comment(text: str) -> str:
    """Text that stays inside one TOML comment: no line break or other control character
    (a folder named "x\\nstate = ..." must not add a key to the config)."""
    return "".join(ch if ch.isprintable() else "?" for ch in text)


def render(memory: str, why: str, owner: str, claude: bool, today: str) -> str:
    q = json.dumps                                  # a JSON string is a valid TOML basic string
    why = _comment(why)
    owner_line = (f'owner = {q(owner)}             # from this folder\'s git remote; fills in "?/repo"'
                  if owner else 'owner = ""                    # your GitHub user or org: fills in "?/repo" '
                                "when memory names a repo without its owner")
    return f'''# aletheia.toml, written by `aletheia init` on {today}.
# Read it before you run it: it decides which files are read and which model reads them.

memory = {q(memory)}   # {why}
mode = "direct"        # direct: official APIs, tokens from the environment (never from this file)
                       # sprite: inside a Fly.io Sprite, through its connectors (see the README)

[github]
{owner_line}
# full_owners = [{q(owner or "you")}]   # uncomment ONLY if your GITHUB_TOKEN sees every repo of this
#                                owner: a 404 there then means "does not exist", not "could not see"

[fly]
# org = "personal"     # uncomment with the org your FLY_API_TOKEN reads: "this app is gone" is proven
#                        against that org's complete app list, so a wrong org reports live apps as gone

[supabase]
full = false           # true only if your token's project list is every project memory can name

[vercel]
# team = "team_..."    # the team your projects live in; leave out for your personal account
full = false           # true only if your VERCEL_TOKEN sees every project and alias of that scope

[model]
backend = "claude-code"   # the `claude` CLI reads memory: no tools, schema-checked output, one file per call
name = "opus"
effort = "high"{"" if claude else '''
# `claude` was not found on PATH. Install Claude Code, or use any /chat/completions provider:
# backend = "openai-compatible"
# name = "<model id>"
# base_url = "https://.../v1"
# api_key_env = "ALETHEIA_MODEL_KEY"   # export ALETHEIA_MODEL_KEY=... (the key never goes in this file)'''}

[fix]
auto = false           # propose fixes only; `aletheia scan --apply` writes them, each with a marker
'''


def run(config: Path, cwd: Path, given: str | None, home: Path | None = None, env: dict | None = None,
        out=print) -> int:
    home = home or Path.home()
    env = dict(os.environ) if env is None else env
    if config.exists() or config.is_symlink():
        out(f"{config.name} already exists here and is never overwritten (move it away to start over)")
        return 1
    found = find_memory(cwd, home, env, given)
    if found.memory is None:
        out(f"aletheia init: {found.why}.")
        if found.candidates:
            out("Claude Code memories on this machine (most recent first):")
            for c in found.candidates:
                out(f"  aletheia init --memory {_tilde(c, home)}    ({_md_count(c)} file(s))")
        else:
            out("Point it at the folder of .md files your agent writes: aletheia init --memory <folder>")
        return 1
    try:
        str(found.memory).encode("utf-8")
    except UnicodeEncodeError:
        out(f"aletheia init: the memory folder's path is not valid UTF-8; rename it or pass --memory")
        return 1
    owner = github_owner(cwd)
    claude = bool(shutil.which("claude", path=env.get("PATH")) or (home / ".local/bin/claude").exists())
    text = render(_tilde(found.memory, home), found.why, owner, claude, date.today().isoformat())
    try:                                            # what is written must read back as meant
        back = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        out(f"aletheia init: could not write a valid config ({e}); nothing written")
        return 1
    if (back.get("memory") != _tilde(found.memory, home) or set(back) != {"memory", "mode", *TABLES}
            or back["fly"] or back["github"].get("full_owners") or back["supabase"].get("full")
            or back["vercel"].get("full")):
        out("aletheia init: the config did not read back as written; nothing written")
        return 1
    fd = os.open(config, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o644)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)

    n = _md_count(found.memory)
    token = {p: bool(env.get(v, "").strip()) for p, v in TOKEN_ENV.items()}
    lines = [f"wrote {config.name}", "",
             f"  memory    {_tilde(found.memory, home)} · {n} file(s) · {found.why}"]
    if found.memory != cwd.resolve() and (cwd / "CLAUDE.md").is_file():
        lines.append("            this folder also has a CLAUDE.md; to read it instead: aletheia init --memory .")
    lines += [
             "  reader    " + ("claude CLI found · backend claude-code (opus, high)" if claude else
                              "claude CLI NOT found · install Claude Code, or set an openai-compatible "
                              "[model] (see the comments in the file); `scan --no-model` works meanwhile"),
             "  github    " + ("GITHUB_TOKEN set" if token["github"] else
                              "GITHUB_TOKEN not set · public repos only (60 requests/hour); for private "
                              "ones, a fine-grained token with Metadata: read only")
             + (f" · owner {owner} (from git remote)" if owner else ""),
             "  fly       " + ("FLY_API_TOKEN set · uncomment [fly] org to prove absences" if token["fly"] else
                              'FLY_API_TOKEN not set · Fly claims will be unverifiable; a read-only one: '
                              'export FLY_API_TOKEN="$(fly tokens create readonly -o <org> -x 720h)"'),
             "  supabase  " + ("SUPABASE_ACCESS_TOKEN set (it has full account access: consider leaving "
                              "it unset)" if token["supabase"] else
                              "SUPABASE_ACCESS_TOKEN not set · Supabase claims will be unverifiable"),
             "  vercel    " + ("VERCEL_TOKEN set · set [vercel] team if your projects live in a team" if token["vercel"]
                              else "VERCEL_TOKEN not set · Vercel claims will be unverifiable")]
    if _unignored_state(cwd):
        lines += ["", "  warning   this folder is a git repository and .aletheia/ (cache, ledger: it holds "
                      "lines of your memory) is not ignored:  echo .aletheia/ >> .gitignore"]
    lines += ["", "next: aletheia scan     (memory is sent to the reader; checks are read-only GETs)"]
    for ln in lines:
        out(ln)
    return 0
