"""Orchestration entry point, run on the host by the herdr-bridge sidecar (SPEC §4.6).

  python3 orchestrate.py request        stdin: {"method", "path", "query", "body"}
                                        stdout: {"status": <http status>, "body": {...}}
  python3 orchestrate.py run-spawn ID   background part of POST /agents (started by `request`)
  python3 orchestrate.py run-remove ID  background part of stop with discard_changes (asks the user)

The environment is the sidecar's (host values only: the agent id, front end, state dir).
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(os.path.realpath(__file__)).parent))

from omac_herdr import core, orchestrate  # noqa: E402

from omac_herdr.core import extend_path  # noqa: E402
os.environ["PATH"] = extend_path()       # ~/.local/bin etc. (core.extend_path)


def main(argv) -> int:
    if argv[:1] == ["request"]:
        try:
            req = json.loads(sys.stdin.read(65536))
            if not isinstance(req, dict):
                raise ValueError("expected an object")
            body = req.get("body") if isinstance(req.get("body"), dict) else {}
            query = {k: v for k, v in (req.get("query") or {}).items() if isinstance(k, str) and isinstance(v, str)}
            status, out = orchestrate.handle(os.environ, str(req.get("method")), str(req.get("path")), query, body)
        except (ValueError, AttributeError) as exc:
            status, out = 400, {"error": f"bad request: {exc}"}
        print(json.dumps({"status": status, "body": out}))
        return 0
    if len(argv) == 2 and argv[0] in ("run-spawn", "run-remove") and core.valid_agent_id(argv[1]):
        run = orchestrate.run_spawn if argv[0] == "run-spawn" else orchestrate.run_remove
        try:
            return run(os.environ, argv[1])
        except orchestrate.Refused as exc:
            print(f"omac-herdr orchestrate: {exc}", file=sys.stderr)
            return 1
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
