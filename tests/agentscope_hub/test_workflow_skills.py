import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from agentscope_hub.hubs import CodingCliSkillHub
from agentscope_hub.service import workflow_tools
from agentscope_hub.workflow_rollout import activate_if_idle, archive_workspaces
from agentscope_hub.workflow_skills import ENTRYPOINT, ROOT, read_manifest, workflow_skills


class WorkflowTests(unittest.TestCase):
    def test_manifest_covers_every_skill_except_entrypoint(self):
        configured = {name for workflow in read_manifest().values() for name in workflow["skills"]}
        files = {path.parent.name for path in (ROOT / "skills").glob("*/SKILL.md")}
        self.assertEqual(configured, files - {ENTRYPOINT})

    def test_initial_list_does_not_read_skill_files(self):
        with patch("agentscope_hub.workflow_skills._read_skill", side_effect=AssertionError):
            choices = workflow_skills()
        self.assertIn("`continuity`", choices)
        self.assertNotIn("shared-memory", choices)

    def test_narrow_render_only_contains_selected_markdown(self):
        result = workflow_skills(["continuity"], ["shared-memory"])
        for text in ("## shared-memory", "Source: [SKILL.md](file://", "memory_search", "memory_read"):
            self.assertIn(text, result)
        self.assertNotIn("\n## game-continuity\n", result)
        self.assertNotIn("Check CloudWatch", result)
        self.assertEqual(result.count("Source:"), 1)

    def test_many_workflows_deduplicate_shared_skills(self):
        result = workflow_skills(["review", "implementation", "review"])
        self.assertEqual(result.count("\n## code-review\n"), 1)
        self.assertIn("\n## domain-modeling\n", result)
        self.assertIn("\n## ponytail\n", result)

    def test_catalog_returns_only_selected_descriptions(self):
        catalog = workflow_skills(["continuity"], catalog=True)
        self.assertIn("`shared-memory`", catalog)
        self.assertNotIn("Source:", catalog)
        self.assertNotIn("`ponytail`", catalog)

    def test_rejects_unknown_workflow_or_out_of_scope_skill(self):
        with self.assertRaisesRegex(ValueError, "Unknown workflow"):
            workflow_skills(["../continuity"])
        with self.assertRaisesRegex(ValueError, "outside the selected workflows"):
            workflow_skills(["continuity"], ["ponytail"])

    def test_agent_tool_and_hub_use_new_policy(self):
        tools = asyncio.run(workflow_tools("owner", "agent", "session"))
        # AskUser is the hub question tool (questions.py, the WhatsApp bridge).
        self.assertEqual([tool.name for tool in tools], ["WorkflowSkills", "AskUser"])
        hub = CodingCliSkillHub()
        self.assertEqual([card.id for card in asyncio.run(hub.list_skills("owner")).cards], [ENTRYPOINT])
        with self.assertRaises(KeyError):
            asyncio.run(hub.download("owner", "shared-memory"))

    def test_migration_archives_skill_copies_and_keeps_sessions(self):
        with tempfile.TemporaryDirectory() as scratch:
            state = Path(scratch)
            root = state / "workspaces" / "workspace"
            file = root / "skills" / ".seed" / "old-skill" / "SKILL.md"
            file.parent.mkdir(parents=True)
            file.write_text("local change")
            (root / "sessions").mkdir()
            self.assertEqual(archive_workspaces(state), 1)
            self.assertEqual(archive_workspaces(state), 0)
            self.assertTrue((root / "sessions").is_dir())
            self.assertFalse(file.exists())
            saved = state / "backups" / "workflow-skill-workspaces" / "workspace"
            self.assertEqual((saved / ".seed" / "old-skill" / "SKILL.md").read_text(), "local change")

    def test_deployment_does_not_restart_a_busy_hub(self):
        api = Mock(side_effect=[{"cards": [{"id": "old-card"}]}, {"running": 1, "queued": []}])
        with patch("agentscope_hub.workflow_rollout.subprocess.run") as run:
            activate_if_idle(api, ROOT)
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
