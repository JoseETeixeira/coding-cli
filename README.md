# coding-cli

Use these tools to plan coding tasks, run CLI workers, and recover context across sessions.

## Try a workflow

From the repository root, use Python 3.12 or later. These commands read local files only.

```sh
python3 -c 'from agentscope_hub.workflow_skills import workflow_skills; print(workflow_skills())'
python3 -c 'from agentscope_hub.workflow_skills import workflow_skills; print(workflow_skills(["review"]))'
```

Start with [the entry agent](agents/batman.agent.md). The [workflow catalog](skills/workflows.json)
lists the skills in this edition. You can use the Markdown files without a running service.

## Optional components

- `context_compaction/` checks task recovery after context compaction. The pilot is disabled by default.
- `agentscope_hub/` contains the CLI worker integration. It needs a compatible AgentScope installation and local provider configuration. Some adapters and tests expect a customized AgentScope build.
- `eventlog/` stores local session events. It uses MCP SDK 2.x. Review the data sources before you enable it. Keep the database and service private.
- `gpt_image_2/` uses the OpenAI SDK, Pillow, AnyIO and MCP SDK 1.x. Install it in a separate environment. The standalone server can use an optional xAI fallback. It reads `XAI_API_KEY` from the environment. The default Codex connector only forwards `OPENAI_API_KEY`. Provider calls can incur charges.

This source edition excludes machine settings, deployment records, project data, private benchmarks and skills without confirmed redistribution terms. Some templates refer to optional tools and project workflows. Review commands and permissions before you enable integrations. Run tests for each component separately.

## License

[MIT](LICENSE) covers original code. See [third-party notices](THIRD_PARTY_NOTICES.md) for included upstream material.
