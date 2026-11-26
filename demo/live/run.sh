#!/usr/bin/env bash
# Live demo of Aletheia, run inside a Fly Sprite. Starts from the pristine memory every time,
# so two runs in a row give the same verdicts (only the model's wording of a fix may vary).
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
WORK="${ALETHEIA_DEMO_DIR:-$HOME/aletheia-live}"
PAUSE="${PAUSE:-0}"
GW=https://api.sprites.dev/v1/gateway

say() { printf '\n\033[2m# %s\033[0m\n' "$*"; }
run() { printf '\033[1;32m$ %s\033[0m\n' "$*"; eval "$@"; sleep "$PAUSE"; return 0; }

rm -rf "$WORK" && mkdir -p "$WORK" && cp -r "$HERE/aletheia.toml" "$HERE/memory" "$HERE/connectors.py" "$WORK/"
cd "$WORK" || exit 2

say "The connectors this Sprite can use. Each one injects its credential at the gateway."
run "curl -s $GW/list | python3 connectors.py"

say "The model is reached through its connector too. The only key in this environment is a placeholder."
run "export ANTHROPIC_BASE_URL=\"\$(curl -s $GW/list | python3 connectors.py --url anthropic)\""
run "export ANTHROPIC_API_KEY=placeholder-the-gateway-injects-the-real-one"
run "env | grep -iE 'key|token|secret'"

say "A write attempt: ask Fly for a new machine. The token behind the connector is read-only."
run "FLY=\"\$(curl -s $GW/list | python3 connectors.py --url fly-readonly)\""
run "curl -s -X POST -d '{}' \"\$FLY/v1/apps/aeroped/machines\" -w '  -> HTTP %{http_code}\n'"

say "The agent's memory, as written."
run "cat memory/project_infra.md"

say "Scan: the model reads, the API judges."
run "aletheia scan"

say "Apply: rewrite each contradicted line, with a marker that keeps the old text and the evidence."
run "aletheia scan --apply"
run "cat memory/project_infra.md"

say "Scan again: the world is checked once more, and the findings close."
run "aletheia scan"
