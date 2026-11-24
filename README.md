# Aletheia

**Your agent's memory, held against the world.**

*ἀλήθεια: truth, literally "what has not fallen into forgetting".*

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
does the reading (with no tools at all, and schema-validated output), and every verdict
comes from an API call whose request and status code are printed as evidence.

**Three verdicts, not two.** `confirmed`, `contradicted`, or `unverifiable`. A 404 from
GitHub without a token may just mean "private"; a missing credential means "we could not
look". Those are *unverifiable*, never *contradicted*: absence observed without access is
not absence in the world.

**Propose by default, fix on request.** For each contradicted line, Aletheia proposes the
corrected line. With `--apply` (or `[fix] auto = true`) it rewrites the line itself and
leaves a marker with the old text and the evidence. Applying is compare-and-swap: if the
line changed since the scan, the fix is refused, not forced.

**From reading to declaring.** A claim that matters can be *pinned* (`aletheia pin <id>`):
it is then checked on every run without the model. This mirrors the auditor in
[daemon-kernel](https://github.com/iurileao-hub/daemon-kernel), where a finding confirmed
by the model becomes a deterministic invariant.

## Why it runs on a Sprite

Inside a Fly.io Sprite, Aletheia talks to Fly, GitHub and Supabase through Sprites
connectors. The gateway injects credentials; **the Sprite never holds a token**. An
auditor that can read your whole infrastructure is exactly the kind of process that
should not be able to leak the keys to it.

## Try it offline

```bash
uv venv && uv pip install -e .
cd demo && ../.venv/bin/aletheia scan        # needs the `claude` CLI for extraction
../.venv/bin/aletheia scan --no-model        # pinned claims only
```

The demo memory is fictional (a bakery's web shop) and the API answers are recorded in
`demo/fixtures/world.json`. Sample result:

```
- fly.app.exists `crumb-api` — memory says `true` (project_bakery_shop.md:13)
  - observed: Fly app "crumb-api" does not exist in the organizations this token can see
  - evidence: GET /v1/apps/crumb-api → 404
  - proposed fix:
    - - The shop API runs on Fly as `crumb-api` in `gru`, scaled to zero (0 machines started).
    + - The shop API is not on Fly as `crumb-api`: no app by that name exists ...
- github.repo.visibility `mara-bakes/crumb` — memory says `"private"`
  - observed: "mara-bakes/crumb" is public
    + - Code lives in `mara-bakes/crumb` (public, even though it has the supplier price list).
```

## What it checks today

| Provider | Claims |
|---|---|
| Fly.io (Machines API) | app exists · machine count / started · region |
| GitHub | repo exists · visibility · archived · default branch |
| Supabase (Management API) | project exists · status (active/paused) · region |

## Origin

Built during Fly.io Hacksgiving (November 2026). It was born from a real failure: a
long-running personal agent stated with confidence that an app was running on Fly. It
had been deleted months earlier; the memory only said "scaled to zero". The agent's own
auditor could not have caught it, because it only looks inside the machine. Aletheia is
the outward-looking half. The analogy that shaped it comes from medicine: *medication
reconciliation*, checking the chart against what the patient actually takes, at every
transition of care.

## License

MIT
