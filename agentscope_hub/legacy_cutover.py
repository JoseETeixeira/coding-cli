"""Cut a running workflow over from the earlier agent board to AgentScope.

    python3 -m agentscope_hub.legacy_cutover RUN_ID --supervisor URL --lanes ID,ID [--max-minutes 115]

It waits until the named worker lanes are no longer running (it never stops
a worker in the middle of its task), then stops the workflow on the earlier
board at once. That stop can only cut a task or manager round that has just
started. When nothing runs there, ``legacy_import --send`` moves the
workflow into an AgentScope manager session.

Exit codes: 0 moved, 3 still waiting at --max-minutes, 1 error.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.request
import uuid

PANEL = "http://localhost:3000/apps/agents-legacy"


def get(url: str) -> dict:
    with urllib.request.urlopen(url, timeout=30) as resp:
        return json.loads(resp.read())


def post(url: str) -> dict:
    req = urllib.request.Request(url, data=b"{}", method="POST",
                                 headers={"Content-Type": "application/json", "X-Request-ID": uuid.uuid4().hex})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read() or b"{}")


def log(text: str) -> None:
    print(time.strftime("%H:%M:%S"), text, flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("run_id")
    parser.add_argument("--supervisor", required=True)
    parser.add_argument("--lanes", required=True, help="the worker lanes to let finish, comma-separated")
    parser.add_argument("--max-minutes", type=float, default=115)
    args = parser.parse_args()
    url = f"{args.supervisor.rstrip('/')}/api/runs/{args.run_id}"
    watched = set(args.lanes.split(","))
    deadline = time.time() + args.max_minutes * 60
    last = None
    while True:
        run = get(url)
        lanes = {lane["id"]: lane for lane in run.get("lanes") or []}
        busy = sorted(lane_id for lane_id in watched if (lanes.get(lane_id) or {}).get("status") == "running")
        state = (run.get("status"), tuple(busy))
        if state != last:
            log(f"workflow {run.get('status')}, phase {run.get('phase')!r}, still running: {busy or 'none'}")
            last = state
        if run.get("status") != "running" or not busy:
            break
        if time.time() > deadline:
            log("STILL WAITING")
            return 3
        time.sleep(5)
    if run.get("status") == "running":
        log("watched workers are done; stopping the workflow on the earlier board")
        post(f"{PANEL}/api/runs/{args.run_id}/stop")
    for _ in range(60):
        run = get(url)
        running = [lane["id"] for lane in run.get("lanes") or [] if lane.get("status") == "running"]
        if run.get("status") != "running" and not running:
            break
        time.sleep(3)
    else:
        log(f"the earlier board did not settle: status {run.get('status')}, running lanes {running}")
        return 1
    log(f"earlier board settled: status {run.get('status')}")
    here = os.path.dirname(os.path.abspath(__file__))
    result = subprocess.run([sys.executable, os.path.join(here, "legacy_import.py"), args.run_id,
                             "--supervisor", args.supervisor, "--send"], capture_output=True, text=True)
    print(result.stdout, result.stderr, flush=True)
    log("MOVED" if result.returncode == 0 else f"IMPORT FAILED ({result.returncode})")
    return 0 if result.returncode == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
