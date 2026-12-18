---
name: Model routing
description: The provider, model and effort for each AgentScope team member and each native subagent. Use when you create a member, spawn a subagent or pick an effort.
applyTo: '**'
---

# Model and effort for spawned agents

Owner request, 2026-11-19: every spawned agent gets an explicit model and
effort from this table. The AgentScope hub applies the row of the
`subagent_type` when AgentCreate gets no provider, model, effort or
credential_id (`agentscope_hub/role_models.py`).

## AgentScope team members

| Work | Provider | Model | Effort |
|---|---|---|---|
| Manager or team leader | claude_code_cli_credential | claude-opus-5-5 | high |
| code: change in many files, design, unclear root cause | claude_code_cli_credential | claude-opus-5-5 | high |
| code: small, clear change in one or two files | claude_code_cli_credential | claude-sonnet-5-5 | medium |
| systems: spec-exact work | claude_code_cli_credential | claude-opus-5-5 | high |
| blender, 3D modelling, rigs, animation, map and level changes | codex_cli_credential | gpt-6.2-astra | high (Claude: claude-fable-5-2, high). Use hcsmith for the proven classes (blender-workflow.instructions.md). |
| Tripo jobs (Tripo Studio MCP, owner direction 2026-11-29) | codex_cli_credential | gpt-6.2-astra | high (Claude: claude-fable-5-2, high). Codex and Claude Code have the `tripo` tools. Do not give Tripo jobs to Grok or Antigravity members: they have no `tripo` tools. Never use the Tripo API scripts. |
| Image generation: concepts, projection views, icons, atlas art (owner direction 2026-12-02: "use codex image generation, no need for API usage (it should only ever be the fallback for codex)") | codex_cli_credential | gpt-6.2-astra | medium (owner approved 2026-12-02). Use the built-in Codex image generation. Use an API image route only when it fails, and say so. |
| Suno music jobs (Suno MCP) | claude_code_cli_credential | claude-sonnet-5-5 | medium (owner approved 2026-12-02). A Codex turn can refuse `suno` calls. |
| looks: UI, HUD, icons, VFX, presentation (not map changes) | claude_code_cli_credential | claude-opus-5-5 | medium |
| grunt: mechanical, bulk or parallel edits | codex_cli_credential | gpt-6-luna | low (Claude: claude-sonnet-5-5, low) |
| researcher: lookups and file search | claude_code_cli_credential | claude-sonnet-5-5 | medium |
| researcher: deep investigation across many files | claude_code_cli_credential | claude-opus-5-5 | high |
| reviewer | claude_code_cli_credential | claude-opus-5-5 | high (second independent read: codex_cli_credential gpt-6.2-sol, high) |
| cutscene (design only) | claude_code_cli_credential | claude-opus-5-5 | medium |

The hub default for each `subagent_type` is the first row of that type:
code and researcher get the larger row. For the smaller row, give the
provider, model and effort in AgentCreate.

## Native subagents

- Claude Code Agent tool:
  - Search and lookup (Explore): model "sonnet", effort low.
  - A lookup with one known target: model "haiku", effort low.
  - Plan, design and review: model "opus", effort high.
  - 3D and animation: model "fable", effort high.
  - A fork inherits the model of its parent.
- Codex native subagents use the same tiers: astra for 3D and maps, sol for
  general code, and luna with effort low for mechanical work.

## Rules

1. Use effort xhigh only after a failed attempt at high, or on owner request.
2. Use effort max only on owner request.
3. An explicit owner choice wins over this table.
4. The owner 3D routing stays: for 3D modelling and map changes, use Codex
   GPT-6.2-Astra by default (provider `codex_cli_credential`, model
   `gpt-6.2-astra`). If the task calls for Claude, use
   `claude_code_cli_credential` and `claude-fable-5-2`.
5. An explicit provider, model, effort or credential_id in AgentCreate wins
   over the role default. The credit-aware fallback chain of the leader
   session stays behind the selected model.

## Start fresh for a new task

1. A new task starts fresh (/clear). The same task continues.
2. For native subagents, a new task is a new Agent call or a new spawn.
   Use SendMessage and continue_session only for the same task.
3. An AgentScope member starts fresh on each TeamSay that starts a turn. To
   keep the conversation for the same task, the leader writes `same-task`
   alone on the first line of the TeamSay.
4. In a chat of the web UI, the owner types exactly `/clear` to end the
   native CLI session of that chat. When the owner gives a new task in an
   old manager chat, the manager tells the owner in one line to type
   /clear before the next new task.

## Lessons from the human-realm map build (2026-11-30)

1. Before a batch of Codex members, test the quota. A held quota failed five members at once ("Quota exceeded"). If it is held,
   use `claude_code_cli_credential` and `claude-fable-5-2` for map and 3D members.
2. A TeamSay that arrives during a member turn can be lost. If the member does not answer, send the message again as a new turn.
3. Visual map art (terrain relief, rock dressing, matching a concept image) needs a strong model. Weaker models gave a thin dark
   strip, repeated rock grids and dark overhang voids. Use Codex GPT-6.2-Astra or Claude Fable 5.2, and review stills against the concept.
