---
name: code-review
description: "Review changes since a fixed point (commit, branch, tag, merge-base or Batman baseline) on three axes: Standards, Spec and Correctness. Each axis runs in a fresh sub-agent. Use for Batman Phase 7, a branch or PR review, or \"review since X\"."
---

# Code review

Upstream: `mattpocock/skills` `skills/engineering/code-review` (pin and adaptations in `UPSTREAM.json`). Local changes: a third Correctness axis, the Batman spec and standards sources, path-scoped diffs for dirty working trees, STE briefs, and a Phase 7 fix loop. On Claude Code this skill is `coding-cli:code-review`. It is not the built-in `/code-review` command.

Three-axis review of the diff between the working state and a fixed point:

- **Standards**: does the code conform to this repo's documented coding standards?
- **Spec**: does the code faithfully implement the originating PRD, requirements, or issue?
- **Correctness** (local axis): does the code work without bugs, regressions, or unsafe failure handling?

Each axis runs as a **sub-agent with a fresh context window**, so the axes don't pollute each other's context. This skill then aggregates their findings.

## Process

### 1. Pin the fixed point and the scope

Whatever the user said is the fixed point (a commit SHA, branch name, tag, `main`, `HEAD~5`, etc.). In Batman Phase 7, use the implementation baseline that the task recorded under `.batman/<task_slug>/`: the commit before Implementation started. If you do not know the fixed point, ask for it.

Capture the diff command once:

- Committed work: `git diff <fixed-point>...HEAD` (three-dot, so the comparison is against the merge-base). Also note the list of commits via `git log <fixed-point>..HEAD --oneline`.
- Uncommitted work: `git diff <fixed-point> -- <paths>`, plus `git status --short -- <paths>` for untracked files in scope. The sub-agents read each untracked file in full.

If the working tree has changes that are not part of the task, limit the diff to the task paths. Do not review or change unrelated user edits.

Before going further, confirm the fixed point resolves (`git rev-parse <fixed-point>`) and the diff is non-empty. A bad ref or empty diff should fail here, not inside the sub-agents.

### 2. Identify the spec source

Look for the originating spec, in this order:

1. The Batman artifacts of the task: `.batman/<task_slug>/spec/requirements.md`, the approved Design, and `docs/prd/<task_slug>.md`.
2. Issue references in the commit messages (`#123`, `Closes #45`, GitLab `!67`, etc.). Get a GitHub issue with `GH_PAGER="" gh issue view <n>`.
3. A path the user passed as an argument.
4. A spec file under `docs/`, `specs/`, or `.scratch/` matching the branch name or feature.
5. If nothing is found, ask the user where the spec is. If they say there isn't one, the **Spec** sub-agent will skip and report "no spec available".

### 3. Identify the standards sources

Search the repo for every file that documents how code should be written. Check these files when available. If none exist, use the baseline below.

- Optional coding-cli review standards: `instructions/code-review.instructions.md` and `instructions/code-patterns.instructions.md` (`../../instructions/` from this skill). Apply only the sections that match the stack of the diff.
- `CODING_STANDARDS.md` or `CONTRIBUTING.md`, when one exists.
- The code rules in the repo's `AGENTS.md` or `CLAUDE.md`, the accepted ADRs in the area of the change, and the matching project skill (for example `openmu-godot-development` or `byond-projects`).

On top of whatever the repo documents, the Standards axis always carries the **smell baseline** below: a fixed set of Fowler code smells (_Refactoring_, ch.3) that applies even when a repo documents nothing. Two rules bind it:

- **The repo overrides.** A documented repo standard always wins; where it endorses something the baseline would flag, suppress the smell.
- **Always a judgement call.** Each smell is a labelled heuristic ("possible Feature Envy"), never a hard violation. Like any standard here, skip anything tooling already enforces.

Each smell reads *what it is* → *how to fix*; match it against the diff:

- **Mysterious Name**: a function, variable, or type whose name doesn't reveal what it does or holds. → rename it; if no honest name comes, the design's murky.
- **Duplicated Code**: the same logic shape appears in more than one hunk or file in the change. → extract the shared shape, call it from both.
- **Feature Envy**: a method that reaches into another object's data more than its own. → move the method onto the data it envies.
- **Data Clumps**: the same few fields or params keep travelling together (a type wanting to be born). → bundle them into one type, pass that.
- **Primitive Obsession**: a primitive or string standing in for a domain concept that deserves its own type. → give the concept its own small type.
- **Repeated Switches**: the same `switch`/`if`-cascade on the same type recurs across the change. → replace with polymorphism, or one map both sites share.
- **Shotgun Surgery**: one logical change forces scattered edits across many files in the diff. → gather what changes together into one module.
- **Divergent Change**: one file or module is edited for several unrelated reasons. → split so each module changes for one reason.
- **Speculative Generality**: abstraction, parameters, or hooks added for needs the spec doesn't have. → delete it; inline back until a real need shows.
- **Message Chains**: long `a.b().c().d()` navigation the caller shouldn't depend on. → hide the walk behind one method on the first object.
- **Middle Man**: a class or function that mostly just delegates onward. → cut it, call the real target direct.
- **Refused Bequest**: a subclass or implementer that ignores or overrides most of what it inherits. → drop the inheritance, use composition.

### 4. Spawn the sub-agents in parallel

Issue all sub-agent calls together, in the foreground, and aggregate the reports they return.

Give each sub-agent a fresh context. On Claude Code, use the Agent tool with a general-purpose agent, not a fork. On Codex, use a spawned agent. If the host has no sub-agents, do each axis as a separate pass that reads only the inputs of that axis, and say so in the report.

Write each brief in ASD-STE100 Simplified Technical English (`../../instructions/ste100.instructions.md`), and ask for a report in STE.

**Standards sub-agent prompt** should include:

- The full diff command and commit list (or the path scope).
- The list of standards-source files you found in step 3, **plus the smell baseline from step 3** pasted in full (the sub-agent has no other access to it).
- The brief: "Report, per file/hunk where relevant, (a) every place the diff violates a documented standard: cite the standard (file + the rule); and (b) any baseline smell you spot: name it and quote the hunk. Distinguish hard violations from judgement calls: documented-standard breaches can be hard, but baseline smells are always judgement calls, and a documented repo standard overrides the baseline. Skip anything tooling enforces. Under 400 words."

**Spec sub-agent prompt** should include:

- The diff command and commit list (or the path scope).
- The path or fetched contents of the spec.
- The brief: "Report: (a) requirements the spec asked for that are missing or partial; (b) behaviour in the diff that wasn't asked for (scope creep); (c) requirements that look implemented but where the implementation looks wrong. Quote the spec line for each finding. Under 400 words."

If the spec is missing, skip the Spec sub-agent and note this in the final report.

**Correctness sub-agent prompt** (local axis) should include:

- The diff command and commit list (or the path scope).
- The brief: "Read each changed file in full, and the code that calls the changed code. Report: (a) bugs: wrong logic, wrong edge cases, broken error paths; (b) regressions in behavior that the change did not intend to change; (c) failure handling that does not fail closed, and security problems such as unchecked input, unsafe paths, or leaked secrets; (d) changed behavior that no test covers. For each finding, give the file and line, a concrete failure scenario, and your confidence. Do not report style or spec scope. Under 400 words."

### 5. Aggregate

Present the three reports under `## Standards`, `## Spec`, and `## Correctness` headings, verbatim or lightly cleaned. Do **not** merge or rerank findings, because the axes are deliberately separate (see _Why separate axes_).

End with a one-line summary: total findings per axis, and the worst issue _within each axis_ (if any). Don't pick a single winner across axes: that's the reranking the separation exists to prevent.

### 6. Batman Phase 7 (local)

In Batman Phase 7, the review continues after the report:

1. Fix each hard Standards violation, each Spec gap, and each confirmed Correctness finding.
2. For each baseline smell, fix it or keep it. Give the reason in one line.
3. If a fix is outside the approved scope, record the finding as open. Do not make that fix without the approval of the owner.
4. After the fixes, run the affected axis again on the changed paths. Then run the tests that the fixes touch.
5. Record the fixed point, the diff command, the findings of each axis and their status in `.batman/<task_slug>/`.

If the reviewer finds a mistake that a rule or an automated check could prevent next time, give it to the parent agent as an auto-improvement candidate. The `retro` skill tells where such a rule belongs.

## Why separate axes

A change can pass one axis and fail the other:

- Code that follows every standard but implements the wrong thing → **Standards pass, Spec fail.**
- Code that does exactly what the issue asked but breaks the project's conventions → **Spec pass, Standards fail.**
- Code that follows the standards and matches the spec but breaks on an edge case → **Standards and Spec pass, Correctness fail.**

Reporting them separately stops one axis from masking the other.

## Dream lessons

- 2026-11-09: remove map 1 and dont prepare navigation data for it
