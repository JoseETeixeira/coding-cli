"""Move a workflow of the earlier agent board into an AgentScope session.

    python -m agentscope_hub.legacy_import RUN_ID [--supervisor URL] [--send]

It reads the workflow from its supervisor (or from its cache folder when
the supervisor is gone), writes a handoff file beside the workflow records,
and opens a session of the ``manager`` agent in the workflow's folder. With
``--send`` it also sends the handoff, so the manager continues the work with
AgentScope team members.

Team members inherit the leader's model. The earlier board ran code, blender
and looks work on Claude Opus, so the leader is Claude Opus 5.5 with Codex
GPT-6.2-Astra as its fallback (both at the board's ``xhigh`` effort).

Stop the workflow on the earlier board first: two managers must not drive
one workflow.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
import urllib.request
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agentscope_hub import client  # noqa: E402

CACHES = Path("~/.cache/openmu-agent-orchestrator").expanduser()
# The sender name of the handoff message. Not "owner": the event log stores "owner"
# messages as the owner's words (host 'web'), and skill mining reads them.
SENDER = "legacy-import"

HANDOFF = """# Workflow handoff: {title} ({run_id})

The owner moved this workflow from the earlier agent board to the AgentScope
service on {when}. The earlier board stopped it; nothing runs there now.

## Owner request

{prompt}

## Owner notes

{notes}

## State at the handoff

{counts}

| Task id | Role | State | Title | Depends on |
|---|---|---|---|---|
{table}

## Records

- Task records with prompts and results: `{tasks_file}`
- Worker and manager reports: `{reports}`
- The last manager report (its plan and decision): `{last_manager}`
- Workflow folder: `{run_dir}`

## Results of the last tasks

{latest}
"""

MESSAGE = """The owner moved the workflow "{title}" from the earlier agent board to this
AgentScope session. You are its manager now. Read the handoff first:
{handoff}

Then continue the work from the retained task records:
1. Read the results of the tasks that finished last, and the last manager report.
2. Do the unfinished tasks in their dependency order: {unfinished}.
   Rewrite each brief from its prompt in the task records, with the newer results.
3. Review each result with its evidence, then decide the next round, until the
   owner request is complete. Then report to the owner.

Rules for this session:
- The agent-board fences do not apply here. Create a team once (TeamCreate),
  then team members with AgentCreate (subagent_type code, grunt, blender, looks,
  systems, cutscene, researcher or reviewer) and talk to them with TeamSay.
  AgentInvite borrows a coding-cli specialist, for example `openmu-godot`.
- Do not edit files yourself. Give each member a narrow write scope.
- Members work in {workdir} on the owner's subscriptions. Follow AGENTS.md:
  engine runs go through tools/engine_runs.py, and never kill another run.
"""


def fetch(url: str) -> dict:
    with urllib.request.urlopen(url, timeout=30) as resp:
        return json.loads(resp.read())


def find_run_dir(run_id: str) -> Path:
    for path in sorted(CACHES.glob(f"*/{run_id}")):
        if (path / "run.json").is_file():
            return path
    raise SystemExit(f"No cache folder holds workflow {run_id}.")


def load_run(run_id: str, supervisor: str | None) -> dict:
    if supervisor:
        try:
            return fetch(f"{supervisor.rstrip('/')}/api/runs/{run_id}")
        except OSError as exc:
            print(f"supervisor unavailable ({exc}); reading the cache folder", file=sys.stderr)
    run_dir = find_run_dir(run_id)
    run = json.loads((run_dir / "run.json").read_text())
    tasks_file = run_dir / "tasks.json"
    if tasks_file.is_file() and not run.get("tasks"):
        run["tasks"] = json.loads(tasks_file.read_text())
    return run


def build_handoff(run: dict, run_dir: Path, out_dir: Path) -> tuple[Path, list[str]]:
    tasks = run.get("tasks") or []
    lanes = run.get("lanes") or []
    managers = [lane for lane in lanes if lane.get("role") == "manager"]
    last_manager = (managers[-1].get("report") if managers else "") or "(none)"
    # Our own copy: the board's tasks.json stays as the board wrote it.
    tasks_file = out_dir / "agentscope-tasks.json"
    tasks_file.write_text(json.dumps(tasks, ensure_ascii=False, indent=2))
    states: dict[str, int] = {}
    for task in tasks:
        states[task.get("state", "?")] = states.get(task.get("state", "?"), 0) + 1
    rows = [f"| `{t['id'].split(':', 1)[-1]}` | {t.get('role', '')} | {t.get('state', '')} | "
            f"{t.get('title', '').replace('|', '/')} | "
            f"{', '.join(d.split(':', 1)[-1] for d in t.get('dependsOn') or [])} |" for t in tasks]
    unfinished = [t["id"].split(":", 1)[-1] for t in tasks if t.get("state") != "completed"]
    finished = [t for t in tasks if t.get("state") == "completed"]
    latest = []
    for task in finished[-4:]:
        result = (task.get("result") or "").strip()
        latest.append(f"### {task.get('title')} (`{task['id'].split(':', 1)[-1]}`)\n\n"
                      + (result[:6000] + (" …(truncated; see the task records)" if len(result) > 6000 else "")))
    def body(m: dict) -> str:
        return (m.get("body") or m.get("text") or "").strip()

    notes = [f"- {body(m)}" for m in run.get("messages") or [] if m.get("id") != "brief" and body(m)]
    text = HANDOFF.format(
        title=run.get("title", ""), run_id=run.get("id", ""),
        when=dt.datetime.now().strftime("%Y-%m-%d %H:%M"), prompt=(run.get("prompt") or "").strip(),
        notes="\n".join(notes) or "(none)",
        counts=", ".join(f"{count} {state}" for state, count in sorted(states.items())),
        table="\n".join(rows), tasks_file=tasks_file, reports=run_dir / "reports",
        last_manager=last_manager, run_dir=run_dir, latest="\n\n".join(latest) or "(none)")
    path = out_dir / "agentscope-handoff.md"
    path.write_text(text, encoding="utf-8")
    return path, unfinished


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("run_id")
    parser.add_argument("--supervisor", default="")
    parser.add_argument("--agent", default="manager")
    parser.add_argument("--model", default="claude-opus-5-5")
    parser.add_argument("--fallback", default="gpt-6.2-astra")
    parser.add_argument("--effort", default="xhigh")
    parser.add_argument("--send", action="store_true", help="send the handoff and start the manager")
    parser.add_argument("--dry-run", metavar="DIR", help="write the handoff into DIR and print the message only")
    args = parser.parse_args()
    run = load_run(args.run_id, args.supervisor or None)
    run_dir = find_run_dir(args.run_id)
    workdir = run.get("workspace") or str(Path.cwd())
    if args.dry_run:
        handoff, unfinished = build_handoff(run, run_dir, Path(args.dry_run))
        print(MESSAGE.format(title=run.get("title", ""), handoff=handoff,
                             unfinished=", ".join(unfinished) or "none", workdir=workdir))
        return
    if run.get("status") == "running":
        raise SystemExit("The workflow still runs on the earlier board. Stop it there first.")
    handoff, unfinished = build_handoff(run, run_dir, run_dir)
    agent = client.agents()[args.agent]
    body = {"agent_id": agent["id"], "name": f"{run.get('title', args.run_id)} (from the earlier board)",
            "chat_model_config": client.model_config(args.model, workdir, args.effort),
            "fallback_chat_model_config": client.model_config(args.fallback, workdir, args.effort)}
    session = client.call("POST", "/sessions/", body)["session_id"]
    message = MESSAGE.format(title=run.get("title", ""), handoff=handoff,
                             unfinished=", ".join(unfinished) or "none", workdir=workdir)
    record = {"run": args.run_id, "session": session, "agent": args.agent, "handoff": str(handoff),
              "url": client.session_url(agent["id"], session), "sent": False}
    if args.send:
        payload = {"name": SENDER, "role": "user", "content": [{"type": "text", "text": message}]}
        client.call("POST", "/chat/", {"agent_id": agent["id"], "session_id": session, "input": payload})
        record["sent"] = True
    (run_dir / "agentscope-session.json").write_text(json.dumps(record, indent=1))
    print(json.dumps(record, indent=1))


if __name__ == "__main__":
    main()
