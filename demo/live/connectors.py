"""Read the Sprites gateway listing on stdin.

    curl -s https://api.sprites.dev/v1/gateway/list | python3 connectors.py          # table
    curl -s https://api.sprites.dev/v1/gateway/list | python3 connectors.py --url X  # base URL of connector X
"""
import json
import sys

conns = json.load(sys.stdin)["connections"]
if len(sys.argv) == 3 and sys.argv[1] == "--url":
    want = sys.argv[2]
    print(next(c["gateway_base_url"] for c in conns if want in (c["display_name"], c["provider"])))
else:
    for c in conns:
        paths = ", ".join((c.get("access_policy") or {}).get("allowed_endpoints") or ["(none)"])
        print(f"{c['provider']:<11} {c['display_name']:<14} allowed: {paths}")
