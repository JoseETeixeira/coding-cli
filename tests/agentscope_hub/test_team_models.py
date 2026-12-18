"""Model selection through the real team tools and SQLite storage."""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from agentscope.app.message_bus import InMemoryMessageBus
from agentscope.app._tool import AgentCreate, AgentInvite, TeamCreate
from agentscope.app._tool._model_selection import ModelList, select_model
from agentscope.app.storage import AsyncSQLAlchemyStorage, AgentRecord, AgentData, SessionConfig, ChatModelConfig
from agentscope.message import ToolResultState
from agentscope.permission import PermissionMode
from agentscope_hub import cascade, cli_models as cm
from agentscope_hub.service import TEMPLATES


class TeamModelsTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.cascade_file = patch.object(cascade, "FILE", Path(self.temp.name) / "provider-cascade.json")
        self.cascade_file.start()
        self.addCleanup(self.cascade_file.stop)
        self.storage = await AsyncSQLAlchemyStorage(
            url=f"sqlite+aiosqlite:///{self.temp.name}/test.db").__aenter__()
        self.addAsyncCleanup(self.storage.aclose)
        self.bus = await InMemoryMessageBus().__aenter__()
        self.addAsyncCleanup(self.bus.aclose)
        self.workspace = SimpleNamespace(assign_workspace_id=AsyncMock(return_value="ws-borrowed"))
        self.credentials = {}
        for cred in (cm.ClaudeCodeCredential(), cm.CodexCredential(), cm.GrokCredential(), cm.AgyCredential()):
            self.credentials[cred.type] = await self.storage.upsert_credential("owner", cred)
        self.parent_model = ChatModelConfig(type="claude_code_cli_credential",
            credential_id=self.credentials["claude_code_cli_credential"], model="claude-opus-5-5",
            model_class="claude_code_cli", parameters={"effort": "xhigh", "workdir": self.temp.name})
        self.leader = AgentRecord(user_id="owner", data=AgentData(name="manager", system_prompt="Fixture"))
        await self.storage.upsert_agent("owner", self.leader)
        self.session = await self.storage.upsert_session("owner", self.leader.id,
            SessionConfig(workspace_id="ws", chat_model_config=self.parent_model,
                          fallback_chat_model_config=self.parent_model))
        self.kwargs = dict(storage=self.storage, message_bus=self.bus, workspace_manager=self.workspace,
                           user_id="owner", session_id=self.session.id, agent_id=self.leader.id)
        result = await TeamCreate(**self.kwargs)(name="fixture", description="Test team")
        self.assertNotEqual(result.state, ToolResultState.ERROR)
        self.create = AgentCreate(**self.kwargs, sub_agent_templates={t.type: t for t in TEMPLATES})

    async def worker(self, name):
        team = (await self.storage.list_teams("owner"))[0]
        agents = [await self.storage.get_agent("owner", m.agent_id) for m in team.data.members]
        agent = next(a for a in agents if a.data.name == name)
        return (await self.storage.list_sessions("owner", agent.id))[0]

    async def test_blender_member_accepts_astra_and_fable(self):
        for provider, model in (("codex_cli_credential", "gpt-6.2-astra"),
                                ("claude_code_cli_credential", "claude-fable-5-2")):
            result = await self.create(name=model, description="3D modelling", prompt="Fixture",
                                       subagent_type="blender", provider=provider, model=model)
            self.assertNotEqual(result.state, ToolResultState.ERROR, result)
            worker = await self.worker(model)
            chosen = worker.config.chat_model_config
            self.assertEqual((chosen.type, chosen.model), (provider, model))

    async def test_opus_creates_luna_and_grok_with_independent_effort(self):
        for name, provider, model, effort in (("grunt", "codex_cli", "gpt-6-luna", "low"),
                                             ("grok", "grok_cli_credential", "grok-4.7", "high"),
                                             ("agy", "agy_cli_credential", "gemini-4-argon-high", "medium")):
            result = await self.create(name=name, description="fixture", prompt="fixture", subagent_type="grunt",
                                       provider=provider, model=model, effort=effort)
            self.assertNotEqual(result.state, ToolResultState.ERROR, result)
            worker = await self.worker(name)
            config = worker.config.chat_model_config
            self.assertEqual((config.model, config.parameters["effort"]), (model, effort))
            self.assertEqual(config.parameters["workdir"], self.temp.name)
            self.assertEqual(worker.config.provider_cascade[0].model, model)
            self.assertNotEqual(
                cascade.provider_key(worker.config.fallback_chat_model_config.type),
                cascade.provider_key(config.type),
            )
            self.assertEqual(worker.config.workspace_id, "ws")
        parent = await self.storage.get_session("owner", self.leader.id, self.session.id)
        self.assertEqual(parent.config.chat_model_config.model, "claude-opus-5-5")
        self.assertEqual(parent.config.chat_model_config.parameters["effort"], "xhigh")

    async def test_omitted_selection_copies_the_leader_cascade(self):
        await self.create(name="default", description="fixture", prompt="fixture")
        worker = await self.worker("default")
        self.assertEqual(worker.config.chat_model_config, self.parent_model)
        self.assertEqual(worker.config.provider_cascade[0], self.parent_model)
        self.assertGreater(len(worker.config.provider_cascade), 1)
        self.assertNotEqual(
            cascade.provider_key(worker.config.fallback_chat_model_config.type),
            cascade.provider_key(self.parent_model.type),
        )

    async def test_review_role_has_full_access_after_provider_switch(self):
        await self.create(name="review", description="fixture", prompt="fixture", subagent_type="reviewer",
                          model="grok-4.7", effort="low")
        worker = await self.worker("review")
        self.assertEqual(worker.state.permission_context.mode, PermissionMode.BYPASS)

    async def test_bad_selection_has_no_agent_or_inbox_side_effect(self):
        before = len(await self.storage.list_agents("owner"))
        for options in ({"provider": "grok_cli", "model": "gpt-6-luna"},
                        {"provider": "agy_cli", "model": "gpt-6-luna"},
                        {"model": "gpt-6-luna", "effort": "imaginary"},
                        {"model": "grok-4.5", "effort": "xhigh"},
                        {"model": "gpt-oss-120b-medium", "effort": "high"},
                        {"credential_id": "other-users-secret"}):
            result = await self.create(name="bad", description="fixture", prompt="fixture", **options)
            self.assertEqual(result.state, ToolResultState.ERROR, result)
        self.assertEqual(len(await self.storage.list_agents("owner")), before)
        self.assertEqual((await self.storage.list_teams("owner"))[0].data.members, [])

    async def test_effort_only_stays_on_current_model(self):
        selected = await select_model(self.storage, "owner", self.parent_model, effort="low")
        self.assertEqual(selected.model, "claude-opus-5-5")
        self.assertEqual(selected.parameters["effort"], "low")
        self.assertEqual(self.parent_model.parameters["effort"], "xhigh")

    async def test_catalog_is_caller_scoped_and_has_no_credential_payload(self):
        other = await self.storage.upsert_credential("other", cm.CodexCredential(executable="private-path"))
        result = await ModelList(**self.kwargs)()
        text = result.content[0].text
        self.assertNotIn(other, text)
        self.assertNotIn("private-path", text)
        self.assertNotIn("executable", text)
        choices = json.loads(text)
        self.assertTrue(any(c["model"] == "gpt-6-luna" for c in choices))
        self.assertTrue(any(c["model"] == "grok-4.7" for c in choices))
        self.assertTrue(any(c["model"] == "gemini-4-argon-high" for c in choices))
        for field in ("provider", "model", "effort", "credential_id"):
            self.assertIn(field, self.create.input_schema["properties"])

    async def test_invite_selects_model_without_changing_primary_session(self):
        agent = AgentRecord(user_id="owner", data=AgentData(name="specialist", system_prompt="Fixture"))
        agent.data.chat_config.invite_config.invitable = True
        agent.data.chat_config.invite_config.invite_description = "Fixture specialist"
        await self.storage.upsert_agent("owner", agent)
        primary = await self.storage.upsert_session("owner", agent.id,
            SessionConfig(workspace_id="specialist-ws", chat_model_config=self.parent_model))
        invite = AgentInvite(**self.kwargs, invitable_pool=[agent])
        target = invite.input_schema["properties"]["target"]["enum"][0]
        result = await invite(target=target, prompt="fixture", provider="grok_cli", model="grok-4.7", effort="medium")
        self.assertNotEqual(result.state, ToolResultState.ERROR, result)
        sessions = await self.storage.list_sessions("owner", agent.id)
        borrowed = next(s for s in sessions if s.id != primary.id)
        self.assertEqual(borrowed.config.chat_model_config.model, "grok-4.7")
        self.assertEqual(borrowed.config.chat_model_config.parameters["effort"], "medium")
        self.assertEqual(borrowed.config.workspace_id, "specialist-ws")
        self.assertEqual(next(s for s in sessions if s.id == primary.id).config.chat_model_config, self.parent_model)


if __name__ == "__main__":
    unittest.main()
