"""Move existing AgentScope skill copies out of the workspaces and verify activation."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import time

from agentscope_hub.sync import API, ensure_entrypoint
from agentscope_hub.workflow_skills import ENTRY_PATH, ENTRYPOINT, GUIDANCE

BASE = "http://127.0.0.1:8765/api"
STATE = Path(os.environ.get("AGENTSCOPE_HUB_STATE", "~/.local/share/agentscope")).expanduser()
TIMER = "agentscope-workflow-skills-cutover.timer"
LEGACY_PROMPT = "tools, the coding-cli skills and your MCP servers (ReMe memory included)\nstay yours."


def archive_workspaces(state: Path) -> int:
    """Archive the old per-workspace skill trees before the server opens them."""
    archive = state / "backups" / "workflow-skill-workspaces"
    count = 0
    source = (ENTRY_PATH / "SKILL.md").read_bytes()
    for root in sorted((state / "workspaces").glob("*/skills")):
        target = archive / root.parent.name
        if root.is_symlink() or not root.is_dir():
            continue
        skills = list(root.glob("*/*/SKILL.md"))
        if not any(p.parent.name != ENTRYPOINT or p.read_bytes() != source for p in skills):
            continue
        archive.mkdir(parents=True, exist_ok=True)
        if target.exists():
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
            target = archive / f"{root.parent.name}-{stamp}"
        root.rename(target)
        count += 1
    return count


def narrow_library(api: API, state: Path) -> int:
    """Keep the entrypoint and archive the exact records removed from the library."""
    ensure_entrypoint(api)
    rows = api.items("/skill", "skills")
    keep = next(row["id"] for row in rows
                if row.get("hub_id") == "coding-cli" and row.get("card_id") == ENTRYPOINT)
    old = [row["id"] for row in rows if row["id"] != keep]
    if old:
        saved = [api("GET", f"/skill/{skill_id}") for skill_id in old]
        folder = state / "backups" / "workflow-skill-library"
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        with (folder / f"{stamp}.json").open("x", encoding="utf-8") as handle:
            json.dump(saved, handle, indent=2)
        for skill_id in old:
            api("DELETE", f"/skill/{skill_id}")
    return len(old)


def update_agent_guidance(api: API) -> int:
    """Update only the legacy runtime paragraph of existing coding-cli agents."""
    changed = 0
    for record in api.items("/agent/", "agents"):
        prompt = record["data"].get("system_prompt") or ""
        if LEGACY_PROMPT not in prompt or GUIDANCE in prompt:
            continue
        updated = prompt.replace(LEGACY_PROMPT, "tools and MCP servers support files, shell commands and event-log memory.\n\n"
                                 + GUIDANCE, 1)
        api("PATCH", f"/agent/{record['id']}", {"data": {"system_prompt": updated}})
        changed += 1
    return changed


def is_active(api: API) -> bool:
    cards = api("GET", "/hub/skill/coding-cli/cards?limit=200")["cards"]
    return [card["id"] for card in cards] == [ENTRYPOINT]


def wait_for_activation(api: API) -> None:
    for _ in range(30):
        try:
            if is_active(api):
                return
        except (OSError, SystemExit):
            pass
        time.sleep(1)
    raise SystemExit("The hub did not report the new entrypoint-only catalog.")


def activate_if_idle(api: API, state: Path) -> None:
    if not is_active(api):
        policy = api("GET", "/session-policy")
        if policy["running"] or policy["queued"]:
            print(f"Waiting for idle. Running: {policy['running']}. Queued: {len(policy['queued'])}.")
            return
        subprocess.run(["systemctl", "--user", "restart", "agentscope-hub.service"], check=True)
        wait_for_activation(api)
    print(f"Workflow skill catalog active. Removed {narrow_library(api, state)} old library entries.")
    subprocess.run(["systemctl", "--user", "stop", TIMER], check=False)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["prepare", "activate-if-idle"])
    parser.add_argument("--api", default=BASE)
    parser.add_argument("--state", type=Path, default=STATE)
    args = parser.parse_args()
    api = API(args.api, "owner")
    if args.mode == "prepare":
        print(f"Updated {update_agent_guidance(api)} agent prompts.")
        print(f"Removed {narrow_library(api, args.state)} old library entries.")
    else:
        activate_if_idle(api, args.state)


if __name__ == "__main__":
    main()
