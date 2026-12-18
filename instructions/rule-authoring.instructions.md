---
name: Rule authoring
description: How to write a rule that agents keep. Use when you write or change an agent file, a skill, an instruction, an AGENTS.md or CLAUDE.md, a memory rule or a team brief.
applyTo: '**'
---

# Rule authoring

Owner request, 2026-12-03. Source: the getunblocked.com article about agents
that ignore CLAUDE.md rules. A rules file is context, not enforced
configuration. When a rule and the code disagree, the agent follows the code
and says nothing. These rules make a rule easy to keep and easy to examine.

Use them when you write or change an agent file, a skill, an instruction, an
`AGENTS.md` or `CLAUDE.md`, a memory rule or a team brief.

## Budget

1. Keep each always-loaded file at 200 lines or fewer. The always-loaded
   files are `AGENTS.md`, `CLAUDE.md`, `agents/*.agent.md`,
   `skills/generic-entry/SKILL.md` and `instructions/*-entry.md`.
2. Keep each always-loaded file at 16 KB or fewer. Keep
   `skills/generic-entry/SKILL.md` at 9 KB or fewer, because every task
   loads it.
3. Run `python3 ~/coding-cli/Scripts/check_rule_budget.py` after the
   change. It exits 1 when a file is over budget.
4. Claude Code auto memory loads only the first 200 lines or 25 KB of
   `MEMORY.md`. Keep one index line for each memory, and put the detail in
   the topic file.

## What goes in an always-loaded file

1. Put in it only what the agent cannot learn from the code: owner
   decisions, dates, limits and traps.
2. Put a procedure in a skill or a reference file that loads on demand.
   Leave a short rule and a pointer in the always-loaded file.
3. Give a rule for one path its own scope: a nested `AGENTS.md`, or a
   `.claude/rules/` file with `paths:` front matter.
4. Do not renumber steps that other files cite. Move the text, and keep the
   step number with a short rule and a pointer.
5. When you move text, keep each fact, owner quote and date.

## Pointer form

Write each rule so that an agent can examine it. Point at a file, a commit,
a test or a tool.

- Good: "Error handling: follow `src/lib/errors.ts`; PR #4120 gives the
  reason."
- Bad: "Keep errors consistent."

Give the owner date or the source for each rule.

## No emphasis words

Do not use `IMPORTANT`, `MUST`, `CRITICAL`, words in capitals or bold text
only for emphasis. Emphasis does not make an agent keep a rule. If an agent
ignores a rule, make the file shorter, change the rule into a pointer, or
make the rule a hook.

## Hook test

Ask: "Must this step occur every time, with no exception?"

- If yes, propose a hook (`PreToolUse` with exit 2 and a one-line reason),
  a deny rule or a managed setting.
- If no, keep the rule as prose with a pointer.

Keep the hook set small. Each hook fires falsely sometimes, and each hook
must have maintenance. Do not install a blocking hook without owner approval.

## Context first

The first rule for every agent: gather context before you act. Read the
memory recall, the files that the rule cites and the current source.

## Conflict rule

If the code, a test or a file contradicts a rule, state the conflict and cite
the source of the rule (path and line, commit or owner date). Do not follow
the code silently. If current sources do not resolve the conflict, ask the
owner one question. Then change the stale side: the rule or the code.

## Repeated correction

If the owner gives the same correction a second time, the rule is still
plain prose that agents do not keep. Change it into a pointer, or propose a
hook. `skills/auto-improvement/SKILL.md` owns this trigger.
