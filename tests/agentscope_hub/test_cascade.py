"""The provider cascade: one default, a session copy, and the turn walk."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agentscope.agent import ModelConfig
from agentscope.app.storage import AsyncSQLAlchemyStorage, ChatModelConfig, SessionConfig
from agentscope.message import Msg, TextBlock, ThinkingBlock
from agentscope.model import ChatResponse
from agentscope_hub import cascade, cli_models as cm
from agentscope_hub.service import CLIAgent


def _step(cred_type, model_class, model, credential_id="cred", effort=""):
    return ChatModelConfig(
        type=cred_type, credential_id=credential_id, model=model,
        model_class=model_class, parameters={"effort": effort},
    )


def _model(cls, credential, name, effort=""):
    return cls(credential=credential, model=name, parameters=cls.Parameters(effort=effort))


class CascadeRulesTest(unittest.TestCase):
    def test_initial_list_and_rejection(self):
        steps = cascade.initial_steps()
        self.assertEqual([step.model for step in steps],
                         ["claude-opus-5-5", "gpt-6.2-astra", "grok-4.7", "gemini-4-argon-high"])
        self.assertEqual([card.name for card in cm.CodexChatModel.list_models()[:2]],
                         ["gpt-6.2-astra", "gpt-6.2-sol"])
        self.assertTrue(all(step.parameters["effort"] == "" for step in steps))
        self.assertTrue(all(step.credential_id == "" for step in steps))
        with self.assertRaises(cascade.CascadeError):
            cascade.validate_steps([])
        with self.assertRaisesRegex(cascade.CascadeError, "twice"):
            cascade.validate_steps([steps[0], steps[0]])
        foreign = _step("claude_code_cli_credential", "claude_code_cli", "gpt-6.2-astra")
        with self.assertRaisesRegex(cascade.CascadeError, "not a model"):
            cascade.validate_steps([foreign])
        too_high = _step("agy_cli_credential", "agy_cli", "gemini-4-argon-high", effort="xhigh")
        with self.assertRaisesRegex(cascade.CascadeError, "does not accept"):
            cascade.validate_steps([too_high])
        short = cascade.validate_steps([steps[2]])
        self.assertEqual(short[0].model, "grok-4.7")

    def test_promote_and_legacy_keep_each_provider_once(self):
        default = cascade.initial_steps()
        explicit = _step("codex_cli_credential", "codex_cli", "gpt-6-luna", effort="low")
        steps = cascade.promote(explicit, default)
        self.assertEqual([step.model for step in steps],
                         ["gpt-6-luna", "claude-opus-5-5", "grok-4.7", "gemini-4-argon-high"])
        self.assertEqual(len({cascade.provider_key(step.type) for step in steps}), 4)
        primary = _step("claude_code_cli_credential", "claude_code_cli", "claude-opus-5-5", effort="xhigh")
        same = primary.model_copy(deep=True)
        built = cascade.legacy_steps(primary, same, default)
        self.assertEqual(built[0].parameters["effort"], "xhigh")
        self.assertEqual([cascade.provider_key(step.type) for step in built],
                         ["claude_code_cli", "codex_cli", "grok_cli", "agy_cli"])

    def test_a_bad_file_uses_the_initial_list_and_a_rejected_save_keeps_the_previous(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "provider-cascade.json"
            with patch.object(cascade, "FILE", path):
                self.assertEqual([step.model for step in cascade.load_default()],
                                 ["claude-opus-5-5", "gpt-6.2-astra", "grok-4.7", "gemini-4-argon-high"])
                kept = cascade.validate_steps([cascade.initial_steps()[0]])
                cascade.save_default(kept)
                with self.assertRaises(cascade.CascadeError):
                    cascade.validate_steps([])
                self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["steps"][0]["model"],
                                 "claude-opus-5-5")
                path.write_text("{", encoding="utf-8")
                loaded = cascade.load_default()
                self.assertEqual([step.model for step in loaded],
                                 ["claude-opus-5-5", "gpt-6.2-astra", "grok-4.7", "gemini-4-argon-high"])
                self.assertEqual(path.read_text(encoding="utf-8"), "{")

    def test_muse_glimmer_is_a_provider(self):
        step = _step("muse_glimmer_credential", "muse_glimmer", "muse-glimmer", effort="low")
        steps = cascade.validate_steps([step])
        self.assertEqual(steps[0].model, "muse-glimmer")
        self.assertEqual(steps[0].parameters["effort"], "low")
        foreign = _step("muse_glimmer_credential", "muse_glimmer", "gpt-6.2-astra")
        with self.assertRaisesRegex(cascade.CascadeError, "not a model"):
            cascade.validate_steps([foreign])


class CascadeCopyTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.file = patch.object(cascade, "FILE", Path(self.temp.name) / "provider-cascade.json")
        self.file.start()
        self.addCleanup(self.file.stop)
        self.storage = await AsyncSQLAlchemyStorage(
            url=f"sqlite+aiosqlite:///{self.temp.name}/test.db").__aenter__()
        self.addAsyncCleanup(self.storage.aclose)
        self.ids = {}
        for cred in (cm.ClaudeCodeCredential(), cm.CodexCredential(), cm.GrokCredential(), cm.AgyCredential()):
            self.ids[cred.type] = await self.storage.upsert_credential("owner", cred)

    async def test_a_new_session_copies_the_default_and_keeps_that_copy(self):
        primary, fallback, steps = await cascade.apply_create(self.storage, "owner", None, None)
        self.assertEqual([step.model for step in steps],
                         ["claude-opus-5-5", "gpt-6.2-astra", "grok-4.7", "gemini-4-argon-high"])
        self.assertEqual(primary.credential_id, self.ids["claude_code_cli_credential"])
        self.assertEqual(fallback.model, "gpt-6.2-astra")
        session = await self.storage.upsert_session(
            "owner", "agent",
            SessionConfig(workspace_id="ws", chat_model_config=primary,
                          fallback_chat_model_config=fallback, provider_cascade=steps),
        )
        saved = cascade.validate_steps([cascade.initial_steps()[3]])
        saved[0].credential_id = self.ids["agy_cli_credential"]
        cascade.save_default(saved)
        again = await self.storage.get_session("owner", "agent", session.id)
        self.assertEqual([step.model for step in again.config.provider_cascade],
                         ["claude-opus-5-5", "gpt-6.2-astra", "grok-4.7", "gemini-4-argon-high"])
        fresh, _, fresh_steps = await cascade.apply_create(self.storage, "owner", None, None)
        self.assertEqual(fresh.model, "gemini-4-argon-high")
        self.assertEqual(len(fresh_steps), 1)

    async def test_an_explicit_model_is_step_1_and_an_old_session_is_stored(self):
        explicit = _step("grok_cli_credential", "grok_cli", "grok-4.7",
                         self.ids["grok_cli_credential"], "high")
        primary, fallback, steps = await cascade.apply_create(self.storage, "owner", explicit, None)
        self.assertEqual(primary.model, "grok-4.7")
        self.assertEqual(primary.parameters["effort"], "high")
        self.assertEqual(fallback.model, "claude-opus-5-5")
        self.assertEqual([step.model for step in steps][0], "grok-4.7")
        old_primary = _step("codex_cli_credential", "codex_cli", "gpt-6-luna",
                            self.ids["codex_cli_credential"], "low")
        old = await self.storage.upsert_session(
            "owner", "agent",
            SessionConfig(workspace_id="old", chat_model_config=old_primary),
        )
        stored = await cascade.materialize_session(self.storage, "owner", old)
        self.assertEqual(stored.config.provider_cascade[0].model, "gpt-6-luna")
        self.assertEqual(stored.config.chat_model_config.model, "gpt-6-luna")
        self.assertEqual(stored.config.fallback_chat_model_config.model, "claude-opus-5-5")
        cascade.save_default([cascade.initial_steps()[2]])
        second = await cascade.materialize_session(self.storage, "owner", stored)
        self.assertEqual(second.config.provider_cascade[0].model, "gpt-6-luna")
        self.assertGreater(len(second.config.provider_cascade), 1)

    async def test_a_preview_does_not_store_the_cascade(self):
        old_primary = _step("codex_cli_credential", "codex_cli", "gpt-6-luna",
                            self.ids["codex_cli_credential"], "low")
        old = await self.storage.upsert_session(
            "owner", "agent",
            SessionConfig(workspace_id="preview", chat_model_config=old_primary),
        )
        shown = await cascade.materialize_session(self.storage, "owner", old, store=False)
        self.assertEqual(shown.config.provider_cascade[0].model, "gpt-6-luna")
        stored = await self.storage.get_session("owner", "agent", old.id)
        self.assertIsNone(stored.config.provider_cascade)

    async def test_a_save_rejects_an_unknown_credential(self):
        steps = cascade.initial_steps()
        steps[0].credential_id = "missing"
        with self.assertRaisesRegex(cascade.CascadeError, "not available"):
            await cascade.assert_credentials(self.storage, "owner", [steps[0]])


class CascadeWalkTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="hub-cascade-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        for name, value in (("STATE_DIR", self.root), ("RUN_DIR", self.root / "run"), ("REGISTRY", cm.Registry())):
            mock = patch.object(cm, name, value)
            mock.start()
            self.addCleanup(mock.stop)

    def _agent(self, models):
        return CLIAgent(
            name="cascade", system_prompt="Fixture", model=models[0],
            model_config=ModelConfig(fallback_model=models[1] if len(models) > 1 else None,
                                     cascade_models=models),
        )

    async def test_a_limit_walks_only_the_session_cascade(self):
        claude = _model(cm.ClaudeCodeChatModel, cm.ClaudeCodeCredential(), "claude-opus-5-5")
        grok = _model(cm.GrokChatModel, cm.GrokCredential(), "grok-4.7")
        agent = self._agent([claude, grok])
        called = []

        async def fake(model, model_name, messages, tools=None, tool_choice=None, **kwargs):
            called.append(model.type)
            if model.type == "claude_code_cli":
                raise cm.CLIUnavailableError(model.type)

            async def chunks():
                yield ChatResponse(content=[TextBlock(text="continued")], is_last=True)

            return chunks()

        messages = [Msg(name="user", role="user", content=[TextBlock(text="do the work")])]
        with patch("agentscope_hub.service.provider_chain", side_effect=AssertionError("fixed chain")), \
                patch.object(cm.CLIChatModel, "_call_api", fake):
            stream = await agent._call_model(messages, [])
            chunks = [chunk async for chunk in stream]
        self.assertEqual(called, ["claude_code_cli", "grok_cli"])
        thought = " ".join(block.thinking for chunk in chunks for block in chunk.content
                           if isinstance(block, ThinkingBlock))
        self.assertIn("Claude Code", thought)
        self.assertIn("Grok (grok-4.7)", thought)
        self.assertIs(agent.model, claude)
        called.clear()
        with patch.object(cm.CLIChatModel, "_call_api", fake):
            stream = await agent._call_model(messages, [])
            async for _chunk in stream:
                break
        self.assertEqual(called[0], "claude_code_cli")

    async def test_another_error_stops_on_the_first_step(self):
        claude = _model(cm.ClaudeCodeChatModel, cm.ClaudeCodeCredential(), "claude-opus-5-5")
        grok = _model(cm.GrokChatModel, cm.GrokCredential(), "grok-4.7")
        agent = self._agent([claude, grok])
        called = []

        async def fake(model, model_name, messages, tools=None, tool_choice=None, **kwargs):
            called.append(model.type)
            raise RuntimeError("the CLI crashed")

        with patch.object(cm.CLIChatModel, "_call_api", fake):
            with self.assertRaisesRegex(RuntimeError, "crashed"):
                await agent._call_model(
                    [Msg(name="user", role="user", content=[TextBlock(text="work")])], [])
        self.assertEqual(called, ["claude_code_cli"])
