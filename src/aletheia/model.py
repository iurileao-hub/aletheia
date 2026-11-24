"""The model, used for reading only: extracting claims and (optionally) rewriting a
contradicted line. Runs through `claude -p`, which is preinstalled on Sprites.

- `--tools ""`: the model gets no tools at all. It reads what we send; it cannot go
  looking, and it cannot act.
- `--json-schema`: the answer is validated structured output, not JSON fished out of prose.
- `--strict-mcp-config --setting-sources ""`: no MCP servers, no user settings. A run
  must not depend on, or disturb, whatever else is configured on the machine.
- The binary is resolved by absolute path: cron's minimal PATH once silently killed a
  scheduled auditor for 11 weeks by not finding `claude`.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path


def claude_runner(model: str = "opus", effort: str = "high", timeout: int = 900):
    def run(prompt: str, schema: dict) -> dict:
        exe = shutil.which("claude") or str(Path.home() / ".local/bin/claude")
        cmd = [exe, "-p", "--strict-mcp-config", "--setting-sources", "", "--tools", "",
               "--model", model, "--effort", effort, "--output-format", "json",
               "--json-schema", json.dumps(schema)]
        r = subprocess.run(cmd, input=prompt, capture_output=True, text=True, timeout=timeout)
        if r.returncode != 0:
            raise RuntimeError(f"claude -p failed ({r.returncode}): {(r.stderr or r.stdout)[:400]}")
        env = json.loads(r.stdout)
        if env.get("is_error"):
            raise RuntimeError(f"claude -p error: {env.get('result', '')[:400]}")
        out = env.get("structured_output")
        if out is None:
            raise RuntimeError("claude -p returned no structured output")
        return out
    return run
