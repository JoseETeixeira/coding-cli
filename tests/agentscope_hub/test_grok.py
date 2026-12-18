"""Grok command, stream, resume and bridge isolation tests."""
import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from agentscope.message import TextBlock, ThinkingBlock
from agentscope_hub import cli_models as cm, grok_setup


class GrokTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        for name, value in (("STATE_DIR", self.root), ("RUN_DIR", self.root / "run")):
            p = patch.object(cm, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.session = cm.GrokSession("one")
        self.model = cm.GrokChatModel(credential=cm.GrokCredential(), model="grok-4.7",
                                     parameters=cm.GrokChatModel.Parameters(effort="low"))
        self.model.bind(session_id="one", agent_name="grunt", workspace_dir=str(self.root))

    def test_command_preserves_native_policy_model_effort_and_resume(self):
        for read_only in (False, True):
            self.model.binding["read_only"] = read_only
            self.session.data["native_id"] = "test-native-session"
            cmd = self.session.command(self.model, self.root / "prompt with spaces.md", str(self.root))
            self.assertEqual(cmd[cmd.index("--model") + 1], "grok-4.7")
            self.assertEqual(cmd[cmd.index("--reasoning-effort") + 1], "low")
            self.assertEqual(cmd[cmd.index("--resume") + 1], "test-native-session")
            self.assertEqual(cmd[cmd.index("--sandbox") + 1], "read-only" if read_only else "off")
            self.assertEqual(cmd[cmd.index("--permission-mode") + 1], "plan" if read_only else "bypassPermissions")
            self.assertNotIn("--always-approve", cmd)
            self.assertEqual("bypassPermissions" in cmd, not read_only)
            self.assertNotIn("--add-dir", cmd)

    def test_environment_keeps_native_home_and_uses_distinct_sockets(self):
        with patch.dict(os.environ, {"GROK_HOME": str(self.root / "native")}):
            one = self.session.environment()
            two = cm.GrokSession("two").environment()
        self.assertEqual(one["GROK_HOME"], str(self.root / "native"))
        self.assertNotEqual(one["AGENTSCOPE_BRIDGE_SOCKET"], two["AGENTSCOPE_BRIDGE_SOCKET"])

    async def events(self, rows):
        for row in rows:
            await self.session.inbox.put(("event", self.session.generation, row))
        return [chunk async for chunk in self.session.stream(self.model)]

    async def test_stream_deduplicates_text_and_keeps_thinking_and_native_id(self):
        rows = [
            {"type": "system", "session_id": "native-123"},
            {"type": "stream_event", "event": {"type": "message_start", "message": {"id": "m"}}},
            {"type": "stream_event", "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "hello"}}},
            {"type": "assistant", "message": {"id": "m", "content": [
                {"type": "text", "text": "hello"}, {"type": "thinking", "thinking": "reason"}]}},
            {"type": "result", "subtype": "success", "result": "hello", "session_id": "native-123"},
        ]
        chunks = await self.events(rows)
        text = [b.text for c in chunks for b in c.content if isinstance(b, TextBlock)]
        self.assertEqual(text, ["hello"])
        self.assertTrue(any(isinstance(b, ThinkingBlock) for c in chunks for b in c.content))
        self.assertEqual(cm.GrokSession("one").data["native_id"], "native-123")

    async def test_result_only_and_quota_errors(self):
        chunks = await self.events([{"type": "result", "subtype": "success", "result": "answer"}])
        self.assertEqual(chunks[0].content[0].text, "answer")
        with self.assertRaises(cm.CLIUnavailableError):
            await self.events([{"type": "result", "is_error": True, "result": "usage limit reached"}])

    async def test_bridge_call_returns_then_resumes_same_process(self):
        future = asyncio.get_running_loop().create_future()
        call = cm.PendingCall("call-one", "ModelList", {}, future)
        await self.session.inbox.put(("call", None, call))
        await self.session.inbox.put(("event", self.session.generation, {"type": "result", "subtype": "success"}))
        chunks = [c async for c in self.session.stream(self.model)]
        self.assertEqual(chunks[0].content[0].name, "ModelList")
        self.assertEqual(self.session.pending, [call])
        self.assertFalse(future.done())

    def test_install_preserves_config_and_is_idempotent(self):
        original = '[ui]\nyolo = false\n[mcp_servers.eventlog]\nurl = "http://127.0.0.1:2334/mcp"\n'
        config = self.root / "config.toml"
        config.write_text(original)
        self.assertTrue(grok_setup.install(self.root))
        self.assertTrue(config.read_text().startswith(original))
        self.assertFalse(grok_setup.install(self.root))
        config.write_text('[mcp_servers.agentscope]\ncommand = "someone-else"\n')
        with self.assertRaises(ValueError):
            grok_setup.install(self.root)

    def test_bridge_exposes_no_tools_without_hub_socket(self):
        env = dict(os.environ)
        env.pop("AGENTSCOPE_BRIDGE_SOCKET", None)
        proc = subprocess.Popen([sys.executable, str(cm.BRIDGE), "--socket-env", "AGENTSCOPE_BRIDGE_SOCKET"],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
        try:
            proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}) + "\n")
            proc.stdin.flush()
            self.assertEqual(json.loads(proc.stdout.readline())["result"], {"tools": []})
        finally:
            proc.terminate()
            proc.communicate(timeout=5)


if __name__ == "__main__":
    unittest.main()
