"""Every CLI continues on the next CLI until all of them refuse the turn."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agentscope.agent import ModelConfig
from agentscope.message import Msg, TextBlock, ThinkingBlock
from agentscope.model import ChatResponse
from agentscope_hub import cli_models as cm
from agentscope_hub.service import CLIAgent


def _model(cls, credential, name, effort=""):
    return cls(credential=credential, model=name, parameters=cls.Parameters(effort=effort))


class ProviderChainTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="hub-chain-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        for name, value in (("STATE_DIR", self.root), ("RUN_DIR", self.root / "run"), ("REGISTRY", cm.Registry())):
            mock = patch.object(cm, name, value)
            mock.start()
            self.addCleanup(mock.stop)

    def test_claude_accounts_stay_ahead_of_the_other_clis(self):
        primary = _model(cm.ClaudeCodeChatModel, cm.ClaudeCodeCredential(), "claude-opus-5-5", "max")
        primary.bind(session_id="chain", agent_name="test", workspace_dir=str(self.root),
                     directories=[str(self.root / "extra")])
        explicit = _model(cm.CodexChatModel, cm.CodexCredential(executable="custom-codex"), "gpt-6-luna", "xhigh")
        chain = cm.provider_chain(primary, explicit)
        self.assertEqual([model.type for model in chain],
                         ["claude_code_cli", "codex_cli", "grok_cli", "agy_cli"])
        self.assertIs(chain[1], explicit)
        grok, agy = chain[2], chain[3]
        self.assertEqual(grok.model, "grok-4.7")
        self.assertEqual(grok.parameters.effort, "")
        self.assertEqual(agy.model, "gemini-4-argon-high")
        self.assertEqual(agy.parameters.effort, "")
        self.assertEqual(grok.parameters.add_dirs, [])
        self.assertEqual(agy.binding["session_id"], "chain")
        self.assertEqual(agy.credential.permission_mode, "bypassPermissions")

    def test_codex_primary_tries_claude_before_grok(self):
        primary = _model(cm.CodexChatModel, cm.CodexCredential(), "gpt-6-astra")
        chain = cm.provider_chain(primary, None)
        self.assertEqual([model.type for model in chain],
                         ["codex_cli", "claude_code_cli", "grok_cli", "agy_cli"])

    async def _agent(self, primary, explicit=None):
        agent = CLIAgent(name="chain", system_prompt="Fixture", model=primary,
                         model_config=ModelConfig(fallback_model=explicit))
        return agent

    async def test_the_turn_continues_until_one_cli_accepts_it(self):
        primary = _model(cm.ClaudeCodeChatModel, cm.ClaudeCodeCredential(), "claude-opus-5-5")
        explicit = _model(cm.CodexChatModel, cm.CodexCredential(), "gpt-6-astra")
        agent = await self._agent(primary, explicit)
        called = []

        async def fake(model, model_name, messages, tools=None, tool_choice=None, **kwargs):
            called.append(model.type)
            if model.type != "agy_cli":
                raise cm.CLIUnavailableError(model.type)

            async def chunks():
                yield ChatResponse(content=[TextBlock(text="continued")], is_last=True)

            return chunks()

        messages = [Msg(name="user", role="user", content=[TextBlock(text="do the work")])]
        with patch.object(cm.CLIChatModel, "_call_api", fake):
            stream = await agent._call_model(messages, [])
            chunks = [chunk async for chunk in stream]
        self.assertEqual(called, ["claude_code_cli", "codex_cli", "grok_cli", "agy_cli"])
        text = " ".join(block.text for chunk in chunks for block in chunk.content if isinstance(block, TextBlock))
        thought = " ".join(block.thinking for chunk in chunks for block in chunk.content
                           if isinstance(block, ThinkingBlock))
        self.assertIn("continued", text)
        self.assertIn("Claude Code, Codex, Grok", thought)
        self.assertIn("Antigravity (gemini-4-argon-high)", thought)
        self.assertIs(agent.model, primary)
        self.assertIs(agent.model_config.fallback_model, explicit)

    async def test_another_error_does_not_change_cli(self):
        primary = _model(cm.GrokChatModel, cm.GrokCredential(), "grok-4.7")
        agent = await self._agent(primary)
        called = []

        async def fake(model, model_name, messages, tools=None, tool_choice=None, **kwargs):
            called.append(model.type)
            raise RuntimeError("the CLI crashed")

        with patch.object(cm.CLIChatModel, "_call_api", fake):
            with self.assertRaisesRegex(RuntimeError, "crashed"):
                await agent._call_model([Msg(name="user", role="user", content=[TextBlock(text="work")])], [])
        self.assertEqual(called, ["grok_cli"])

    async def test_the_turn_stops_when_every_cli_refuses(self):
        primary = _model(cm.AgyChatModel, cm.AgyCredential(), "gemini-4-argon-high")
        agent = await self._agent(primary)
        called = []

        async def fake(model, model_name, messages, tools=None, tool_choice=None, **kwargs):
            called.append(model.type)
            raise cm.CLIUnavailableError(model.type)

        with patch.object(cm.CLIChatModel, "_call_api", fake):
            with self.assertRaises(cm.CLIUnavailableError):
                await agent._call_model([Msg(name="user", role="user", content=[TextBlock(text="work")])], [])
        self.assertEqual(called, ["agy_cli", "claude_code_cli", "codex_cli", "grok_cli"])

    async def test_a_cli_that_cannot_start_passes_the_turn_on(self):
        # 2026-11-06: agy failed at exec (E2BIG) and the whole chain stopped.
        primary = _model(cm.AgyChatModel, cm.AgyCredential(executable=str(self.root / "missing-agy")),
                         "gemini-4-argon-high")
        agent = await self._agent(primary)
        original = cm.CLIChatModel._call_api
        called = []

        async def next_cli(model, model_name, messages, tools=None, tool_choice=None, **kwargs):
            called.append(model.type)
            if model.type == "agy_cli":
                return await original(model, model_name, messages, tools, tool_choice, **kwargs)

            async def chunks():
                yield ChatResponse(content=[TextBlock(text="continued")], is_last=True)

            return chunks()

        messages = [Msg(name="user", role="user", content=[TextBlock(text="do the work")])]
        with patch.object(cm.CLIChatModel, "_call_api", next_cli):
            stream = await agent._call_model(messages, [])
            chunks = [chunk async for chunk in stream]
        self.assertEqual(called, ["agy_cli", "claude_code_cli"])
        text = " ".join(block.text for chunk in chunks for block in chunk.content if isinstance(block, TextBlock))
        self.assertIn("continued", text)
        session = next(iter(cm.REGISTRY.sessions.values()))
        self.assertIsInstance(session, cm.AgySession)
        self.addAsyncCleanup(session.close)
        # The input stays unseen for the next CLI and the next turn, and the lock is free.
        self.assertEqual(session.data["seen"], [])
        self.assertFalse(session.lock.locked())
        self.assertEqual(cm.REGISTRY.runs.active, 0)

    async def test_a_claude_spawn_error_does_not_touch_the_accounts(self):
        model = _model(cm.ClaudeCodeChatModel, cm.ClaudeCodeCredential(executable=str(self.root / "missing-claude")),
                       "claude-opus-5-5")
        model.bind(session_id="spawn", agent_name="test", workspace_dir=str(self.root))
        account = cm.claude_accounts.Account(id="default", label="Default", kind="login")
        messages = [Msg(name="user", role="user", content=[TextBlock(text="do the work")])]
        with patch.object(cm.claude_accounts, "pick", return_value=account) as pick, \
                patch.object(cm.claude_accounts, "env_for", side_effect=lambda acc, env: env), \
                patch.object(cm.claude_accounts, "mark_limited") as limited, \
                patch.object(cm.claude_accounts, "mark_auth") as auth, \
                patch.object(cm.claude_accounts, "note_turn") as turn:
            with self.assertRaisesRegex(cm.CLISpawnError, "ENOENT"):
                await model(messages, [], None)
        for session in cm.REGISTRY.sessions.values():
            await session.close()
        for call in pick.call_args_list:
            self.assertFalse(call.kwargs.get("skip"))
        limited.assert_not_called()
        auth.assert_not_called()
        turn.assert_not_called()

    async def test_a_refused_turn_keeps_its_input_unseen(self):
        model = _model(cm.CodexChatModel, cm.CodexCredential(), "gpt-6-astra")
        model.bind(session_id="limit", agent_name="test", workspace_dir=str(self.root))
        messages = [Msg(name="user", role="user", content=[TextBlock(text="do the work")])]
        session = cm.REGISTRY.get(model.session_key(messages), cm.CodexSession)

        async def boom(self_session, model_arg, messages_arg, tools, tool_choice):
            self_session.data["seen"].append("new-message")
            self_session.data["system_hash"] = "changed"
            self_session.save()

            async def stream():
                raise cm.CLIUnavailableError("Codex: usage limit")
                yield ChatResponse(content=[], is_last=True)

            return stream()

        with patch.object(cm.CodexSession, "call", boom):
            with self.assertRaises(cm.CLIUnavailableError):
                await model(messages, [], None)
        self.assertNotIn("new-message", session.data["seen"])
        self.assertNotIn("system_hash", session.data)
        self.assertFalse(session.lock.locked())
