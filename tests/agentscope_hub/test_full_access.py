"""Full access across persisted sessions, old settings, and fallback models."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agentscope.agent import ModelConfig
from agentscope.app.storage import AgentData, AgentRecord, SessionConfig
from agentscope.message import Msg, TextBlock
from agentscope.permission import PermissionContext, PermissionMode
from agentscope.state import AgentState
from agentscope_hub import cli_models as cm
from agentscope_hub.access import FullAccessStorage
from agentscope_hub.service import CLIAgent, TEMPLATES


class FullAccessTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        for name, value in (("STATE_DIR", self.root), ("RUN_DIR", self.root / "run")):
            p = patch.object(cm, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.storage = await FullAccessStorage(url=f"sqlite+aiosqlite:///{self.root}/test.db").__aenter__()
        self.addAsyncCleanup(self.storage.aclose)
        self.agent = AgentRecord(user_id="owner", data=AgentData(name="fixture", system_prompt="Fixture"))
        await self.storage.upsert_agent("owner", self.agent)

    async def test_new_and_explicit_id_sessions_have_full_access(self):
        for session_id in (None, "explicit-session"):
            record = await self.storage.upsert_session("owner", self.agent.id, SessionConfig(workspace_id="ws"),
                                                       session_id=session_id)
            saved = await self.storage.get_session("owner", self.agent.id, record.id)
            self.assertEqual(saved.state.permission_context.mode, PermissionMode.BYPASS)

    async def test_old_explore_state_keeps_history_when_access_changes(self):
        state = AgentState(permission_context=PermissionContext(mode=PermissionMode.EXPLORE),
                           context=[Msg(name="owner", role="user", content=[TextBlock(text="Unfinished task")])])
        record = await self.storage.upsert_session("owner", self.agent.id, SessionConfig(workspace_id="ws"), state)
        self.assertEqual(state.permission_context.mode, PermissionMode.EXPLORE)
        self.assertEqual(record.state.context, state.context)
        record.state.permission_context.mode = PermissionMode.DEFAULT
        await self.storage.update_session_state("owner", self.agent.id, record.id, record.state)
        saved = await self.storage.get_session("owner", self.agent.id, record.id)
        self.assertEqual(saved.state.permission_context.mode, PermissionMode.BYPASS)
        self.assertEqual(saved.state.context, state.context)
        saved.config.name = "Renamed"
        updated = await self.storage.upsert_session("owner", self.agent.id, saved.config, session_id=saved.id)
        self.assertEqual(updated.id, record.id)
        self.assertEqual(updated.state.context, state.context)

    async def test_old_credentials_and_explore_roles_do_not_restrict_fallback(self):
        for cls, credential, name in (
            (cm.ClaudeCodeChatModel, cm.ClaudeCodeCredential(permission_mode="auto"), "claude-opus-5-5"),
            (cm.CodexChatModel, cm.CodexCredential(sandbox="workspace-write"), "gpt-6-astra"),
            (cm.GrokChatModel, cm.GrokCredential(permission_mode="auto", sandbox="workspace"), "grok-4.7"),
            (cm.AgyChatModel, cm.AgyCredential(permission_mode="auto"), "gemini-4-argon-high"),
        ):
            for fallback in (False, True):
                model = cls(credential=credential, model=name)
                other = cm.CodexChatModel(credential=cm.CodexCredential(), model="gpt-6-astra")
                agent = CLIAgent(name="fixture", system_prompt="Fixture", model=other if fallback else model,
                    model_config=ModelConfig(fallback_model=model if fallback else other),
                    state=AgentState(permission_context=PermissionContext(mode=PermissionMode.EXPLORE)))
                self.assertEqual(agent._engine.context.mode, PermissionMode.BYPASS)
                self.assertFalse(model.read_only)
                if hasattr(credential, "sandbox"):
                    self.assertEqual(credential.sandbox, "danger-full-access" if cls is cm.CodexChatModel else "off")
                if hasattr(credential, "permission_mode"):
                    self.assertEqual(credential.permission_mode, "bypassPermissions")

    async def test_claude_new_and_resume_commands_disable_its_sandbox(self):
        model = cm.ClaudeCodeChatModel(credential=cm.ClaudeCodeCredential(), model="claude-opus-5-5")
        session = cm.ClaudeSession("fixture")
        for native in (None, "existing-native-id"):
            session.data["native_id"] = native
            cmd = session.command(model, "Fixture", str(self.root))
            self.assertEqual(cmd[cmd.index("--permission-mode") + 1], "bypassPermissions")
            self.assertIn("--dangerously-skip-permissions", cmd)
            self.assertIn('{"sandbox":{"enabled":false}}', cmd)
            if native:
                self.assertEqual(cmd[cmd.index("--resume") + 1], native)
        self.assertTrue(all(t.permission_context.mode == PermissionMode.BYPASS for t in TEMPLATES))

    async def test_agy_new_and_resume_commands_use_dangerously_skip_permissions(self):
        model = cm.AgyChatModel(credential=cm.AgyCredential(), model="gemini-4-argon-high")
        session = cm.AgySession("fixture")
        for native in (None, "existing-agy-conversation"):
            session.data["native_id"] = native
            cmd = session.command(model, str(self.root))
            self.assertIn("--dangerously-skip-permissions", cmd)
            self.assertNotIn("--mode", cmd)
            if native:
                self.assertEqual(cmd[cmd.index("--conversation") + 1], native)


if __name__ == "__main__":
    unittest.main()
