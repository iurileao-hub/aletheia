# Aletheia

**Your agent's memory, held against the world.**

*ἀλήθεια: truth, literally "what has not fallen into forgetting".*

**Demo video (2 min):** https://youtu.be/NSmnFb4kWgU. During Fly.io Hacksgiving (Nov 2026) a live
instance ran on a Sprite and checked the demo memory against Fly and GitHub on each visit; that Sprite
has since been retired. To run your own, see [Why it runs on a Sprite](#why-it-runs-on-a-sprite) and
[Use it on your own memory](#use-it-on-your-own-memory); to try it without any account,
[Try it offline](#try-it-offline).

A coding agent that works with you for months writes things down: "the API runs on Fly,
scaled to zero", "the database is the Supabase project `crumb-prod`", "the repo is
private". Then the world moves. The app gets deleted, the project gets paused, someone
flips the repo to public. The memory does not move. The next session reads it, trusts it,
and acts on it.

Aletheia reads the agent's memory, extracts every claim it makes about cloud services, and
checks each one against the service's API.

```
memory/*.md ──► model READS: typed claims ──► API JUDGES: verdict ──► report + proposed fix
               (fly.app.exists crumb-api)    (GET /v1/apps/crumb-api → 404)
```

## The idea

**The model reads; the API judges.** A model is good at turning prose into structured
claims and bad at being the source of truth about your infrastructure. So the model only
reads (no tools at all, schema-validated output, one file per call), and every verdict
comes from an API call whose request and status code are printed as evidence.

**Nothing the model says is taken as given.** Each claim must quote a line that is really
in the file, and the claim's subject must be written on that line; the stored quote and
line number come from the file, never from the model. A rewrite must be exactly one line
that still names the subject. A claim that fails these checks is dropped, and the report
lists each one with its line and the reason, so you can see what was read and not checked. One thing no deterministic check can catch is a model that misreads a value
(takes "private" for "public"). That is why every verdict carries its evidence and fixes
are proposed by default.

**Three verdicts, not two.** `confirmed`, `contradicted`, or `unverifiable`. A 404 may only
mean "this token cannot see it"; a missing credential means "we could not look"; a 200
without the field we need is not evidence. Those are *unverifiable*, never *contradicted*.
"Does not exist" needs positive evidence: the complete app list of a Fly organization you
declare, a GitHub owner you declare your token sees in full (and whose token scopes do not
say otherwise), or a Supabase project list or Vercel scope you declare complete.

**Propose by default, fix on request.** For each contradicted line, Aletheia proposes the
corrected line. With `--apply` (or `[fix] auto = true`) it rewrites the line itself and
leaves a marker with the old text and the evidence. Applying is compare-and-swap: if the
line changed since the scan, the fix is refused. `aletheia apply` re-checks the claim
against the API before writing a saved proposal, because the world may have changed back.

**From reading to declaring.** A claim that matters can be *pinned* (`aletheia pin <id>`;
ids are printed in the report): it is then checked on every run without the model. This
mirrors the auditor of the personal agent Aletheia grew out of (not public), where a finding confirmed by the model becomes a deterministic invariant.
A pin follows its line: when a fix rewrites that line, the pin is updated to the value the
API showed (never to the model's wording). If the line is edited by hand instead, the
report says the pin and the memory have drifted apart; `aletheia unpin <id>` removes one.

## Why it runs on a Sprite

Inside a Fly.io Sprite, every API call goes through the Sprites connector gateway, which
injects the credential. The Sprite holds no token for what it audits. An auditor that can
read your whole infrastructure is exactly the kind of process that should not be able to
leak the keys to it.

What we run and recommend:

| Service | Connector | Credential behind it | Path policy |
|---|---|---|---|
| Fly.io | Custom API → `api.machines.dev` | `fly tokens create readonly` (read-only org token) | `/v1/apps*` |
| GitHub | GitHub (OAuth), or Custom API → `api.github.com` | for private repos without write access: a fine-grained token with *Metadata: read* only | `/repos/*` |
| Claude (the reader) | Anthropic | your API key | `/v1/messages*` |

Connector policies filter paths, not HTTP methods, so the token itself must be read-only:
that is the difference between an auditor and something that can change what it audits.
Supabase is checked in `direct` mode only: its management token gives full access to the
account, and we would rather not put that behind an auditor. A Vercel token is scoped to an
account or a team, not to reading, so the same caution applies: prefer `direct` mode for it.

Claude Code reaches the model through the Anthropic connector with no key in the Sprite:

```bash
export ANTHROPIC_BASE_URL="$(curl -s https://api.sprites.dev/v1/gateway/list \
  | python3 -c 'import json,sys; print([c["gateway_base_url"] for c in json.load(sys.stdin)["connections"] if c["provider"] == "anthropic"][0])')"
export ANTHROPIC_API_KEY=placeholder-the-gateway-injects-the-real-one
aletheia scan
```

## Use it on your own memory

```bash
uv tool install git+https://github.com/iurileao-hub/aletheia   # or: pipx install git+...
cd your-project
aletheia init     # finds Claude Code's memory for this folder, writes a commented aletheia.toml
aletheia scan
```

`init` only looks: it finds the memory (a `./memory` folder, Claude Code's memory for this
folder or a parent, or, in a project that only has a `CLAUDE.md`, the top-level `.md` files of
the folder; `--memory <folder>` for anything else), reads your GitHub owner from
the git remote, and tells you which tokens are set and what each missing one costs. It
never prints a token, never overwrites a config, and never guesses the settings that
turn a 404 into "does not exist" (`[fly] org`, `[github] full_owners`, `[supabase] full`,
`[vercel] full`):
those stay commented out, with what each one claims about your access. With no token at
all, public GitHub repos are still checked; everything else comes back *unverifiable*,
which the report says plainly.

### Commands

| Command | What it does |
|---|---|
| `aletheia init [--memory <folder>]` | write a first, commented `aletheia.toml` for this folder |
| `aletheia scan` | read memory, check every claim, print the report; `--apply` writes the proposed fixes, `--no-model` checks pinned claims only, `--json` for machines |
| `aletheia list` | open contradictions from earlier scans |
| `aletheia apply [<id>...]` | write saved fixes, each re-checked against the API first |
| `aletheia pin <id>` / `unpin <id>` | check a claim on every run without the model / stop |

Exit status: `0` every verifiable claim held, `1` memory contradicts the world, `3` nothing
was verified (so silence is never a pass).

## Try it offline

```bash
uv venv && uv pip install -e .
cd demo && ../.venv/bin/aletheia scan --no-model   # the two pinned claims, no model, no account
../.venv/bin/aletheia scan                         # full read; needs the `claude` CLI
```

The demo memory is fictional (a bakery's web shop) and every API answer it uses is
recorded in `demo/fixtures/world.json`; a request with no recorded answer is reported as
"no access", never as a 404. An excerpt of a real run:

```
11 claim(s) · 6 contradicted · 0 unverifiable · 5 confirmed

## Contradicted
- [c-80b39fbca8] **supabase.project.status** `crumb-prod` (project_bakery_shop.md:15, model) — memory says `"active"`
  - observed: Supabase project "crumb-prod" is paused (INACTIVE)
  - evidence: GET /v1/projects → 200
  - proposed fix (not applied):
    - - Database: Supabase project `crumb-prod`, active, in sa-east-1.
    + - Database: Supabase project `crumb-prod`, paused (inactive), in sa-east-1.
- [c-39d2cbb2e7] **github.repo.visibility** `mara-bakes/crumb` (project_bakery_shop.md:16, pinned) — memory says `"private"`
  - observed: "mara-bakes/crumb" is public
  - evidence: GET /repos/mara-bakes/crumb → 200
  - proposed fix (not applied):
    - - Code lives in `mara-bakes/crumb` (private: it has the supplier price list).
    + - Code lives in `mara-bakes/crumb` (public, though it has the supplier price list).

## Confirmed
- [c-bd71f6d7e1] **github.repo.archived** `mara-bakes/reading-notes` (project_reading_notes.md:12, model) — "mara-bakes/reading-notes" is archived (GET /repos/mara-bakes/reading-notes → 200)
```

## Configuration

`aletheia init` writes this for you. Every key has a default; the ones below are the defaults or examples.

```toml
memory = "memory"            # the agent's memory files (*.md)
mode = "sprite"              # sprite | direct | fixture
claims = "claims.toml"       # pinned claims, checked without the model

[transport]                  # sprite mode: connectors by id or by name
fly_connection = "fly-readonly"
github_connection = "you"

[fly]
org = "personal"             # absence on Fly is proven against this org's app list

[github]
owner = "you"                # fills in "?/repo" when memory names a repo without its owner
full_owners = ["you"]        # your token sees every repo of these owners: a 404 there means absent

[supabase]
full = false                 # true: the token's project list is every project memory can name

[vercel]
team = "team_..."            # leave out for a personal account
full = false                 # true: the token sees every project and alias of that scope

[model]
backend = "claude-code"      # or "openai-compatible" (any /chat/completions provider)
name = "opus"
effort = "high"
# openai-compatible: base_url + api_key_env (an ALETHEIA_MODEL_* variable),
# or, in a Sprite, connection = "<model connector>" (+ base_path)

[fix]
auto = false                 # true = rewrite contradicted lines with a marker
```

In `direct` mode tokens come from `FLY_API_TOKEN`, `GITHUB_TOKEN`, `SUPABASE_ACCESS_TOKEN`
and `VERCEL_TOKEN`, and each goes only to its own provider's API host. The model that reads
memory never receives them: they are removed from its environment.

Exit status: `0` every verifiable claim held · `1` memory contradicts the world ·
`2` usage or configuration error · `3` nothing was verified (a skipped file, a failed
rewrite step, or no claim confirmed), so silence is never a pass.

## Trust boundaries

Memory files, model answers and API responses are untrusted: memory can carry a prompt
injection, a model can misattribute, an API can answer something unexpected. Aletheia
grounds every claim in the file, refuses symlinked or oversized memory files, validates
every answer before it becomes a verdict, never follows redirects, escapes everything it
prints, and keeps its state (`.aletheia/`, private to you) without following links.

The config file is trusted like a Makefile: it decides where memory is read and which
model receives it. Read an `aletheia.toml` you did not write before you run it.

## What it checks today

| Provider | Claims (kind, as `claims.toml` and the report name it) |
|---|---|
| Fly.io (Machines API) | app exists `fly.app.exists` · machine count / started `fly.app.machines` · region `fly.app.region` |
| GitHub | repo exists `github.repo.exists` · visibility `github.repo.visibility` · archived `github.repo.archived` · default branch `github.repo.default_branch` |
| Supabase (Management API) | project exists `supabase.project.exists` · status (active/paused) `supabase.project.status` · region `supabase.project.region` |
| Vercel | project exists `vercel.project.exists` · repo it deploys from `vercel.project.git_repo` · production branch `vercel.project.production_branch` · alias or domain exists `vercel.alias.exists` |

Anything else memory says about the present state of a service (AWS, a domain, a Fly
secret) is read too, but not checked: the report lists it under *Outside the vocabulary*,
so you can see what this tool does not cover yet.

## Writing memory it can read

You do not write claims; the model reads them out of ordinary prose (not only English). What
it needs is that **one line states the fact and names its subject**, because that line is
what is checked and, if the world disagrees, what gets rewritten.

| Read and checked | Dropped (listed in the report as *dropped readings*) |
|---|---|
| `- The API runs on Fly as crumb-api, scaled to zero.` | `## crumb-api` and, under it, `- Scaled to zero.` |
| `- mara-bakes/crumb is private.` | `- The repo is mara-bakes/crumb.` then `- It is private.` |
| `\| crumb-web \| Fly \| gru \| 2 machines \|` (a table row) | what a sentence says after it wraps onto the next line |
| `- Deploys to https://crumb-api.fly.dev` | |

A repo named without its owner (`the crumb repo`) is resolved with `[github] owner`. That
owner is a guess, so a 404 for it is never read as "does not exist": write the owner on the
line when you want absence proven.
Memory is read from the `*.md` files directly in the `memory` folder (not its subfolders);
symlinks are not followed.

## Origin

Built during Fly.io Hacksgiving (November 2026), from a real failure with a twist. A
long-running personal agent said an app was on Fly. Its human corrected it: the app had
been deleted months earlier, and the memory was updated to say so. When Aletheia made its
first live call through a Sprites connector, the Fly API answered that the app exists,
suspended, with no machines. The agent had been right; the correction was wrong, and the
memory held it as fact. Two confident sources, one wrong answer, caught by the first
question asked of the world itself.

The agent's own auditor could not have caught it, because it only looks inside the
machine. Aletheia is the outward-looking half. The analogy that shaped it comes from
medicine: *medication reconciliation*, checking the chart against what the patient
actually takes, at every transition of care.

## License

MIT
