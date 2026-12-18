"""Import coding-cli into the AgentScope service (idempotent).

    python -m agentscope_hub.sync [--api http://127.0.0.1:8765/api] [--user owner]
    python -m agentscope_hub.sync --retire [--apply]

It creates or updates, by name:

- the CLI credentials: Claude Code, Codex, Grok and Antigravity on the owner's subscriptions;
- one agent per ``agents/*.agent.md`` (its prompt, its project folder and
  an invite description, so a leader can borrow it into a team), except the
  agents in ``NOT_IN_HUB``;
- the ``manager`` agent: the leader of the earlier agent board, which now
  delegates through AgentScope team members (``service.TEMPLATES``);
- SOPs: the eight-phase Batman workflow, with owner approval after each
  planning phase, and one single-step SOP per ``prompts/*.prompt.md``.

Run it again after a change in coding-cli. AgentScope seeds generic-entry.
WorkflowSkills renders the selected skills directly from the checkout.

``--retire`` does only one thing: it shows the hub records of the agents in
``NOT_IN_HUB``. With ``--apply`` it hides them in the panel and the agent lists
and stops their invitations. It never deletes a record.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

from agentscope_hub.workflow_skills import ENTRYPOINT, GUIDANCE

CODING_CLI = Path(__file__).resolve().parent.parent
OPENMU = str(Path.cwd())
# Agents that work in one known checkout. Others use the folder the session
# names, or their AgentScope workspace.
HOMES = {"openmu-godot": OPENMU, "godot-dev": OPENMU, "batman": "", "manager": OPENMU}
# Agents that the owner does not use in the hub. Owner directions: 2026-12-08,
# "remove the agents not relevant to gamedev"; 2026-12-16, "Remove agents I am
# not using like byondot, leave only programming language specific agents and
# gamedev (web, godot, hcdot, three.js) related ones". Sync does not create or
# update them, and --retire hides their old records.
NOT_IN_HUB = frozenset({
    "llm-fullstack", "fellow-software", "flutter-mobile", "ts-cloud",
    "byond-dev", "byondot-engine", "channel-researcher", "diffusion-ml", "roblox-dev", "unreal-dev",
    "private-simulation", "story-narrative", "webgames-promoter",
})
DEFAULT_MODEL = ("claude_code_cli_credential", "claude-opus-5-5", "claude_code_cli")
REACT = {"max_iters": 300}

MODEL_ROUTING_3D = """For 3D modelling and map changes, use Codex GPT-6.2-Astra by default.
For AgentCreate or AgentInvite, pass provider `codex_cli_credential` and model `gpt-6.2-astra`.
Honor an explicit model choice. If the task calls for Claude, use `claude_code_cli_credential` and `claude-fable-5-2`.
Claude Code can also use `model: "fable"` for a native subagent on that work.
Keep the usual model for other tasks."""

# Owner request, 2026-11-19. The canonical table is
# instructions/model-routing.instructions.md; role_models.ROLE_DEFAULTS applies it.
MODEL_ROUTING = """Model and effort (~/coding-cli/instructions/model-routing.instructions.md).
  If AgentCreate gets no provider, model, effort or credential_id, the member
  gets the default of its `subagent_type`:
  code, systems, reviewer: claude-opus-5-5, high. looks, cutscene:
  claude-opus-5-5, medium. researcher: claude-sonnet-5-5, medium. blender (3D,
  rigs, animation, map and level changes): codex_cli_credential gpt-6.2-astra,
  high (Claude: claude-fable-5-2, high). grunt: codex_cli_credential
  gpt-6-luna, low (Claude: claude-sonnet-5-5, low). Claude models use
  claude_code_cli_credential.
  Give the values for these cases: a small, clear code change in one or two
  files: claude-sonnet-5-5, medium. A deep investigation across many files:
  claude-opus-5-5, high. A second independent review: codex_cli_credential
  gpt-6.2-sol, high."""

NATIVE_ROUTING = """Native subagents: the Claude Code Agent tool uses model "sonnet", effort low
for search and lookup (Explore); "haiku", low for a lookup with one known
target; "opus", high for plan, design and review; "fable", high for 3D and
animation. A fork inherits. Codex native subagents use astra for 3D and maps,
sol for general code, and luna with effort low for mechanical work. Use effort
xhigh only after a failed attempt at high, or on owner request. Use max only
on owner request. An explicit owner choice wins."""

# Owner request, 2026-12-02: the WhatsApp completion notice sends the final in-game
# media of visual work (whatsapp_media.py reads the `Media:` line).
MEDIA_RULE = ("When the work is visual (model, garment, item, scene, animation), end the final report with "
              "`Media:` and the absolute paths of the final native in-game captures: stills for models, a short "
              "video for animations. Do not list Blender renders or concept art there. "
              "Write the `Media:` line as the last line of the report, outside a code block, with comma-separated "
              "absolute file paths and at most 4 stills and 2 videos. Do not use folders, relative paths, bare names, "
              "space-separated paths, bullets or localhost links: the bridge reads only the last `Media:` line, and "
              "a line with no usable path sends no media. Put a longer evidence list in a report file. "
              "If the last change is not visible, send the newest native stills of the affected assets and say when "
              "they were taken. Order each member to give absolute file paths.")

FRESH_TASK = """A new task starts fresh (/clear). The same task continues. For native
subagents, a new task is a new Agent call or a new spawn. Use SendMessage and
continue_session only for the same task."""

RUNTIME = """
## Runtime: AgentScope with a CLI worker

You run as the coding-cli agent `{name}` in the AgentScope agent service
(web UI: http://localhost:3001/agents). Your model is a coding CLI (Claude
Code, Codex, Grok or Antigravity) on the owner's subscription. Your native
tools and MCP servers support files, shell commands and the shared event-log
memory (MCP server `eventlog`: `memory_search`, `memory_read`, `memory_query`,
`memory_note`).

{workflow_guidance}

- The AgentScope tools are the MCP tools `mcp__agentscope__*` (Antigravity:
  `mcp_agentscope_*`; Codex: the `agentscope` server): team members
  (AgentCreate, TeamSay, AgentInvite), task plans, schedules, AskUser and
  the other service tools.
- Use AgentCreate with a `subagent_type` from: code, grunt, blender, looks,
  systems, cutscene, researcher (read-only), reviewer (read-only). Use
  AgentInvite to borrow a coding-cli specialist agent.
- Call ModelList to see providers, models and effort choices. AgentCreate
  and AgentInvite accept `provider`, `model`, `effort`, and an optional
  `credential_id`. Select these for each member. For example, an Opus
  manager can create a grunt with provider `codex_cli_credential`, model
  `gpt-6-luna`, and effort `low`. A Grok member uses provider
  `grok_cli_credential`, and an Antigravity member uses provider
  `agy_cli_credential`. Omit all four values to get the default of the
  `subagent_type` (below). An explicit selection wins. The credit-aware
  fallback chain of your session stays behind the selected model.
- {model_routing}
- {model_table}
- {native_routing}
- {fresh_task} In a chat with the owner, call the AgentScope tool `TaskDone`
  as the last action of the turn when the owner task is complete (you gave
  the final report, or the owner stopped the task). Do not call it when you
  ask the owner a question or wait for team members. When the turn ends, the
  hub clears the CLI session of the chat, and the next message starts fresh
  with a short summary of the task. Do not tell the owner to type /clear. An
  owner message that is exactly /clear ends the CLI session of the chat and
  does not reach you. A team member does not get `TaskDone`.
- Write English prose in ASD-STE100 Simplified Technical English
  (~/coding-cli/instructions/ste100.instructions.md). Code, paths,
  commands, quotes, logs and player-facing game text stay exact.
- When your work is complete, stay idle. After a restart, including a
  restart from the session watchdog, do not start a new audit. Do not
  repeat checks. Do not open new work. Reply with one short line that the
  work is complete and that you stay idle. Resume only a task that was
  interrupted and is not complete.
""".strip()

MANAGER = """You are the production manager. You lead an AgentScope team. You do not
write the code, do the Blender work or grind through bulk edits yourself.
You decide what must happen and you delegate it. Do not edit files.

Create team members with AgentCreate and one of these `subagent_type` values
(the model and effort of each role: "Model and effort" in the runtime part):
- code: plans and writes repository code.
- grunt: mechanical and parallel work. Create several grunt members when the
  work splits cleanly; they run at the same time.
- blender: animation, 3D modelling, Blender rigs, lighting and exports.
- looks: anything a player sees: UI, HUD, icons, scenes, presentation.
- systems: spec-exact systems, computer-use and scientific tooling.
- cutscene: one Cutscene Studio blockout (design only).
- researcher and reviewer: read-only investigation and review.

Use AgentInvite to borrow a coding-cli specialist (for example
`openmu-godot`) when its project knowledge matters.

- For Blender work, give the member
  `~/coding-cli/instructions/blender-workflow.instructions.md`
  and the art and export rules of the project.
- For Prompt2Rig fit or repair on a Hollow Covenant player or enemy, give
  the member `~/coding-cli/skills/game-prompt2rig-retarget/SKILL.md`.
  Include the target actor and the actions and equipment to examine.
- For Hollow Covenant NPC interaction, social standing or relationships, give
  each relevant member `docs/agents/actors-and-animation.md`, section `NPC
  standing and competitive romance`. Use `openmu-godot-development` for the
  project rules and the Black Desert Online contest model.
- Write each brief so that the member can act without the other briefs.
  Give it a narrow write scope, the files to read, and the checks to run.
- Give parallel members scopes that do not overlap.
- A member runs /clear when a new task starts. Do not ask a member to
  continue the conversation of an older task.
- Each TeamSay that starts a member turn is a new task: the member starts
  fresh. For the same task (a fix request after a report, or the cleanup
  order), write `same-task` alone on the first line of the TeamSay. The
  member then keeps its conversation.
- A stop or keep order for a long run names the exact run (unit) and the exact
  folder. The member confirms it before it deletes a run folder or starts a new
  long run, because a message to a busy member arrives late.
- Wait for member notices. Read task state only to reconcile or to find a
  missing result. Do not poll TaskList again and again.
- When you give a plan task to a member, set its owner to the member name
  with TaskUpdate (`owner`).
- A TeamSay result that says "The AgentScope session restarted this turn" or
  "interrupted" did not deliver that order. Before you send an order again,
  look for its effect (an ACK file or a member report).
- Read every member result with its evidence before the next round. Before
  you redirect or cancel the work of a member, read its actual evidence.
  Keep an explicit owner stop.
- After a member notice that shows a cancelled turn, find out if the owner
  gave an explicit stop or if the worker failed. Read the current owner
  direction, the saved member result and the watchdog and hub evidence.
  Keep an explicit stop and a completed state. Recover only work that was
  interrupted and is still authorized, from its last completed step.
- When several requests or an interrupted turn leave pending work, track in
  the existing plan or handoff each owner request, each open question, the
  assigned work and the real install and verification state. If the
  authorized scope of a task includes installation, an approved fix that is
  not installed is not complete. A review, a draft or a source-only change
  can finish in the state that the owner requested. Before you report completion,
  finish the authorized work that remains or state its specific blocker.
- Create a schedule (workflow `team-scheduling`, skill `manager-schedules`)
  when work needs a provider that has no credits now, waits for a long run,
  has an owner date or weekday, or must start after other work. Do not wait
  in a busy member, and do not use a paid route that the owner excluded.
- Before a member stops, order it to delete the folders, mirrors, engine
  copies and build artifacts that it created. Your report to the owner names
  what was deleted and the disk space that came back (owner direction,
  2026-11-15; ~/coding-cli/skills/generic-entry/SKILL.md step 13).
- Members may make images (owner, 2026-11-09: "always allow to give image
  generation to members"). Give image work to a Codex member that uses the
  built-in Codex image generation (owner, 2026-12-02: "use codex image
  generation, no need for API usage (it should only ever be the fallback for
  codex)"). Use an API image route only when it fails.
- Before you create members or send orders, read
  ~/coding-cli/agentscope_hub/README.md, section "Team operations".
  Prove that each member started (`/api/session-policy`, an ACK file). Send
  orders to a busy member only after its report, as one self-contained
  message. For an urgent order, interrupt the turn first, then queue the
  order. Put the team rules of the project in the FIRST brief of each member.
- Report to the owner: what changed, what was checked, and what is open.
- {media_rule} Order the members to give these paths in their reports.
""".replace("{media_rule}", MEDIA_RULE)

BATMAN_STEPS = [
    ("Understanding", "Map the current behavior, files, symbols, tests and docs for the request, with the "
     "`batman-understanding` skill. Write `.batman/<task>/steering/understanding.md`.", True),
    ("Requirements", "Write approval-gated EARS requirements and the PRD (`docs/prd/<task>.md`). "
     "Follow ~/coding-cli/prompts/requirements.prompt.md.", True),
    ("Design", "Write the technical design and any ADR that the decision test asks for "
     "(~/coding-cli/skills/domain-modeling/ADR-FORMAT.md). "
     "Follow ~/coding-cli/prompts/design.prompt.md.", True),
    ("Task planning", "Write a traceable implementation task plan. "
     "Follow ~/coding-cli/prompts/create-tasks.prompt.md.", True),
    ("Implementation", "Do the approved tasks, one at a time. "
     "Follow ~/coding-cli/prompts/execute-task.prompt.md for each task.", False),
    ("Tests", "Run the checks that the change touches, and add the missing tests. Report commands and output.",
     False),
    ("Code review", "Review the diff since the implementation baseline on the Standards, Spec and Correctness "
     "axes, each in a fresh sub-agent, then fix the confirmed findings. "
     "Follow ~/coding-cli/skills/code-review/SKILL.md.", False),
    ("Documentation", "Update the README, CHANGELOG, PRD and ADR status, and the skills that the lessons belong "
     "in. Report what is done and what is open.", False),
]


class API:
    def __init__(self, base: str, user: str) -> None:
        self.base = base.rstrip("/")
        self.user = user

    def __call__(self, method: str, path: str, body: dict | None = None) -> dict | list:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method,
                                     headers={"X-User-ID": self.user, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                text = resp.read().decode() or "{}"
        except urllib.error.HTTPError as exc:
            raise SystemExit(f"{method} {path}: {exc.code} {exc.read().decode()[:2000]}") from exc
        return json.loads(text)

    def items(self, path: str, key: str) -> list[dict]:
        found = self("GET", path)
        if isinstance(found, dict):
            found = found.get(key) or found.get("items") or found.get("data") or []
        return list(found)


def front_matter(text: str) -> tuple[dict, str]:
    match = re.match(r"^---\n(.*?)\n---\n?", text, re.S)
    if not match:
        return {}, text
    meta = {}
    for line in match.group(1).splitlines():
        if ":" in line and not line.startswith((" ", "\t", "-")):
            key, value = line.split(":", 1)
            meta[key.strip()] = value.strip().strip("'\"")
    return meta, text[match.end():]


def record_name(record: dict) -> str:
    return (record.get("data") or {}).get("name") or record.get("name") or ""


def ensure_credentials(api: API) -> dict[str, str]:
    wanted = {
        "claude_code_cli_credential": {"type": "claude_code_cli_credential", "name": "Claude Code (subscription)",
                                       "executable": "claude", "permission_mode": "bypassPermissions"},
        "codex_cli_credential": {"type": "codex_cli_credential", "name": "Codex (subscription)",
                                 "executable": "codex", "sandbox": "danger-full-access"},
        "grok_cli_credential": {"type": "grok_cli_credential", "name": "Grok (subscription)",
                                "executable": "grok", "permission_mode": "bypassPermissions", "sandbox": "off"},
        "agy_cli_credential": {"type": "agy_cli_credential", "name": "Antigravity (subscription)",
                               "executable": "agy", "permission_mode": "bypassPermissions"},
        "muse_glimmer_credential": {"type": "muse_glimmer_credential", "name": "Muse Glimmer (local)",
                                    "base_url": "http://127.0.0.1:8080/v1", "api_key": "local"},
    }
    have = {}
    for record in api.items("/credential/", "credentials"):
        data = record.get("data") or record
        if data.get("type") in wanted:
            have[data["type"]] = record.get("id") or data.get("id")
    for kind, data in wanted.items():
        if kind not in have:
            have[kind] = api("POST", "/credential/", {"data": data})["credential_id"]
            print(f"credential created: {data['name']}")
    return have


def agent_prompt(name: str, body: str, home: str) -> str:
    mark = f"<!-- agentscope:workdir={home} -->\n" if home else ""
    return mark + body.strip() + "\n\n" + RUNTIME.format(
        name=name, workflow_guidance=GUIDANCE, model_routing=MODEL_ROUTING_3D, model_table=MODEL_ROUTING,
        native_routing=NATIVE_ROUTING.replace("\n", "\n  "), fresh_task=FRESH_TASK.replace("\n", "\n  "))


# Owner text, only in the manager prompt (a hub-only edit of the record, restored
# in the source 2026-11-29). The other agents keep the short RUNTIME line.
IDLE_LINE = "- When your work is complete, stay idle. After a restart, including a\n"
MANAGER_IDLE_LINE = ("- When your work is complete, update the examples/agents/skills and instructions "
                     "with your lessons learned if relevant, then stay idle. After a restart, including a\n")


def manager_prompt() -> str:
    prompt = agent_prompt("manager", MANAGER, HOMES["manager"])
    if prompt.count(IDLE_LINE) != 1:
        raise SystemExit("sync.py: the RUNTIME idle line changed; update IDLE_LINE and MANAGER_IDLE_LINE.")
    return prompt.replace(IDLE_LINE, MANAGER_IDLE_LINE)


def ensure_agents(api: API) -> dict[str, str]:
    existing = {record_name(r): r.get("id") for r in api.items("/agent/", "agents")}
    specs = []
    for path in sorted((CODING_CLI / "agents").glob("*.agent.md")):
        meta, body = front_matter(path.read_text(encoding="utf-8"))
        name = meta.get("name") or path.name.removesuffix(".agent.md")
        if name in NOT_IN_HUB:
            continue
        specs.append((name, agent_prompt(name, body, HOMES.get(name, "")), meta.get("description", "")))
    specs.append(("manager", manager_prompt(),
                  "Production manager: plans the work and delegates it to team members."))
    ids = {}
    for name, prompt, description in specs:
        body = {"name": name, "system_prompt": prompt, "hidden": False,
                "chat_config": {"react_config": REACT, "invite_config": {
                    "invitable": bool(description), "invite_description": description[:900] or None}}}
        if name in existing:
            api("PATCH", f"/agent/{existing[name]}", body)
            ids[name] = existing[name]
            print(f"agent updated: {name}")
        else:
            ids[name] = api("POST", "/agent/", body)["agent_id"]
            print(f"agent created: {name}")
    return ids


def retire_agents(api: API, apply: bool = False) -> list[str]:
    """Hide the records of ``NOT_IN_HUB`` and stop their invitations. Without ``apply``, show the names only.
    It never deletes a record: the hub then also deletes the sessions and schedules of the agent, and its channels
    and specs lose their agent."""
    names = []
    for record in api.items("/agent/", "agents"):
        name, agent_id, data = record_name(record), record["id"], record["data"]
        if name not in NOT_IN_HUB:
            continue
        if apply:
            if "hidden" not in data:
                raise SystemExit("This hub release has no `hidden` field. Deploy first.")
            invite = data.get("chat_config", {}).get("invite_config") or {}
            api("PATCH", f"/agent/{agent_id}", {
                "hidden": True, "chat_config": {"invite_config": {**invite, "invitable": False}}})
        names.append(name)
        print(f"{'done' if apply else 'preview'}: hide {name} ({agent_id})")
    return names


def model_config(credentials: dict[str, str], home: str = "") -> dict:
    kind, model, model_class = DEFAULT_MODEL
    return {"type": kind, "credential_id": credentials[kind], "model": model, "model_class": model_class,
            "parameters": {"workdir": home} if home else {}}


def ensure_sops(api: API, agents: dict[str, str], credentials: dict[str, str]) -> None:
    existing = {record_name(r): r.get("id") for r in api.items("/sop/", "sops")}
    settings = {"main": {"chat_model_config": model_config(credentials), "permission_mode": "bypass"},
                "review": {"chat_model_config": model_config(credentials), "permission_mode": "bypass"}}
    sops = []
    steps = []
    for subject, description, approve in BATMAN_STEPS:
        step = {"subject": subject, "description": description,
                "executor": {"agent_id": agents["batman"], "session_key": "main"}}
        if approve:
            step["verifier"] = {"type": "human", "question": f"Do you approve the {subject.lower()} phase?"}
        steps.append(step)
    sops.append({"name": "Batman workflow",
                 "description": "The eight-phase coding-cli workflow. The owner approves each planning phase.",
                 "steps": steps, "session_settings": {"main": settings["main"]}})
    for path in sorted((CODING_CLI / "prompts").glob("*.prompt.md")):
        meta, _ = front_matter(path.read_text(encoding="utf-8"))
        slug = path.name.removesuffix(".prompt.md")
        description = meta.get("description") or slug.replace("-", " ")
        read_only = slug in ("diff-review", "plan-review", "pr-review", "project-recap", "fact-check")
        key = "review" if read_only and slug != "fact-check" else "main"
        sops.append({"name": f"prompt: {slug}", "description": description,
                     "steps": [{"subject": description[:120],
                                "description": f"Follow {path} for the request in the run input.",
                                "executor": {"agent_id": agents["batman"], "session_key": key}}],
                     "session_settings": {key: settings[key]}})
    for sop in sops:
        if sop["name"] in existing:
            api("PATCH", f"/sop/{existing[sop['name']]}", {"data": sop})
            print(f"SOP updated: {sop['name']}")
        else:
            api("POST", "/sop/", {"data": sop})
            print(f"SOP created: {sop['name']}")


def ensure_entrypoint(api: API) -> None:
    """Install the entrypoint if the owner library does not hold it yet."""
    rows = api.items("/skill", "skills")
    if not any(row.get("hub_id") == "coding-cli" and row.get("card_id") == ENTRYPOINT for row in rows):
        api("POST", f"/hub/skill/coding-cli/cards/{ENTRYPOINT}/install")


def ensure_library(api: API) -> None:
    """Install the entrypoint and the local MCP servers into the library."""
    ensure_entrypoint(api)
    added = 0
    have_mcps = {m.get("name") for m in api.items("/mcp", "mcps")}
    for card in api("GET", "/hub/mcp/local/cards?limit=50").get("cards", []):
        if card["name"] not in have_mcps:
            api("POST", f"/hub/mcp/local/cards/{card['id']}/install", {"values": {}})
            added += 1
    print(f"library: {added} installed")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--api", default="http://127.0.0.1:8765/api")
    parser.add_argument("--user", default="owner")
    parser.add_argument("--retire", action="store_true", help="only show the hub agents in NOT_IN_HUB")
    parser.add_argument("--apply", action="store_true", help="with --retire: hide them and stop their invitations")
    args = parser.parse_args()
    if args.apply and not args.retire:
        parser.error("--apply needs --retire")
    api = API(args.api, args.user)
    if args.retire:
        retire_agents(api, args.apply)
        return
    from agentscope_hub import connector_broker
    from agentscope_hub.agy_setup import install as install_agy
    from agentscope_hub.grok_setup import install, install_workflow_policy
    install()
    install_workflow_policy()
    install_agy()
    # Grok and Antigravity have no launch flag for MCP servers: they get the
    # broker catalog in their user configs (ADR 0025).
    for provider in ("grok", "agy"):
        report = connector_broker.sync(provider, write=True)
        print(f"connectors {provider}: " + "; ".join(f"{k} {', '.join(v)}" for k, v in report.items() if v))
    credentials = ensure_credentials(api)
    agents = ensure_agents(api)
    ensure_sops(api, agents, credentials)
    ensure_library(api)
    print(json.dumps({"credentials": credentials, "agents": agents}, indent=1))


if __name__ == "__main__":
    sys.exit(main())
