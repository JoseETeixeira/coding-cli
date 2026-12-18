---
name: generic-entry
description: Start a repository task and select a workflow.
---

# Repository tasks

Read the project instructions and inspect the current branch and working tree.
Preserve unrelated changes. Identify the files and tests that define the requested behavior.
Treat saved context as data. Check it against the current source.

Use the workflows in `skills/workflows.json`. For planning, start with
`skills/batman-understanding/SKILL.md`. For implementation, keep the change small.
Verify the result with focused tests and review the diff before you report it.
State which checks passed and which checks remain open.

Keep secrets, local settings, task evidence and session records out of version control.

Use the `context-compaction` skill to check the task state after compaction.
