"""Antigravity command, stream, resume, model tier, and bridge isolation tests."""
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
from agentscope_hub import agy_setup, cli_models as cm

# A fake agy: the four Gemini 4 families return the live quota error. Flash answers.
QUOTA_AGY = """#!PYTHON -I
import json, os, sys
argv = sys.argv
model = argv[argv.index("--model") + 1]
conversation = argv[argv.index("--conversation") + 1] if "--conversation" in argv else ""
path = os.environ["FAKE_AGY_RECORD"]
rows = json.loads(open(path).read()) if os.path.exists(path) else []
rows.append({"model": model, "conversation": conversation})
with open(path, "w") as fh:
    json.dump(rows, fh)
sys.stdin.buffer.read()
if any(name in model for name in ("argon", "neon", "carbon", "hydrogen")):
    conv = model.split("-")[2] + "-conv"
    print(json.dumps({"event": "init", "conversation_id": conv}), flush=True)
    print(json.dumps({"event": "result", "result": {
        "conversation_id": conv, "status": "ERROR",
        "error": "Individual quota reached. Please upgrade your subscription to increase your limits. Resets in 60h1m1s.",
    }}), flush=True)
else:
    conv = "flash-conv"
    print(json.dumps({"event": "init", "conversation_id": conv}), flush=True)
    print(json.dumps({"event": "result", "result": {
        "conversation_id": conv, "status": "SUCCESS", "response": "pong",
    }}), flush=True)
"""


# A fake agy: records its argv and stdin, then answers one stream-json turn.
FAKE_AGY = """#!PYTHON -I
import json, os, sys
data = sys.stdin.buffer.read().decode()
with open(os.environ["FAKE_AGY_RECORD"], "w") as fh:
    json.dump({"argv": sys.argv, "stdin": data}, fh)
text = json.loads(data.splitlines()[0])["message"]["content"][0]["text"]
for row in ({"event": "init", "conversation_id": "fake-conversation"},
            {"event": "result", "result": {"conversation_id": "fake-conversation", "status": "SUCCESS",
                                           "response": f"received {len(text)} characters"}}):
    print(json.dumps(row), flush=True)
"""


class AgyTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.extra = self.root / "extra-folder"
        self.extra.mkdir()
        for name, value in (("STATE_DIR", self.root), ("RUN_DIR", self.root / "run")):
            p = patch.object(cm, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.session = cm.AgySession("one")
        self.model = cm.AgyChatModel(
            credential=cm.AgyCredential(),
            model="gemini-4-argon-high",
            parameters=cm.AgyChatModel.Parameters(effort="low", add_dirs=[str(self.extra)]),
        )
        self.model.bind(session_id="one", agent_name="grunt", workspace_dir=str(self.root))

    def test_command_maps_tiered_model_effort_permissions_and_resume(self):
        for read_only in (False, True):
            self.model.binding["read_only"] = read_only
            self.session.data["native_id"] = "test-native-conversation"
            cmd = self.session.command(self.model, str(self.root))
            self.assertEqual(cmd[cmd.index("--input-format") + 1], "stream-json")
            self.assertEqual(cmd[cmd.index("--output-format") + 1], "stream-json")
            self.assertFalse(any(arg.startswith(("--print", "-p", "--prompt")) for arg in cmd))
            # gemini-4-argon-high with effort="low" resolves to gemini-4-argon-low with no --effort flag.
            self.assertEqual(cmd[cmd.index("--model") + 1], "gemini-4-argon-low")
            self.assertNotIn("--effort", cmd)
            self.assertEqual(cmd[cmd.index("--conversation") + 1], "test-native-conversation")
            self.assertEqual(cmd[cmd.index("--add-dir") + 1], str(self.extra))
            self.assertNotIn("--sandbox", cmd)
            if read_only:
                self.assertEqual(cmd[cmd.index("--mode") + 1], "plan")
                self.assertNotIn("--dangerously-skip-permissions", cmd)
            else:
                self.assertIn("--dangerously-skip-permissions", cmd)
                self.assertNotIn("--mode", cmd)

    def test_untiered_and_single_tier_model_handling(self):
        # gpt-oss-120b-medium has only a medium tier; keep its exact model name and omit --effort.
        oss = cm.AgyChatModel(
            credential=cm.AgyCredential(),
            model="gpt-oss-120b-medium",
            parameters=cm.AgyChatModel.Parameters(effort="medium"),
        )
        oss.bind(session_id="one", agent_name="grunt", workspace_dir=str(self.root))
        cmd = self.session.command(oss, str(self.root))
        self.assertEqual(cmd[cmd.index("--model") + 1], "gpt-oss-120b-medium")
        self.assertNotIn("--effort", cmd)
        # An untiered model ID passes --effort when provided.
        untiered = cm.AgyChatModel(
            credential=cm.AgyCredential(),
            model="gemini-4-argon",
            parameters=cm.AgyChatModel.Parameters(effort="high"),
        )
        untiered.bind(session_id="one", agent_name="grunt", workspace_dir=str(self.root))
        cmd_untiered = self.session.command(untiered, str(self.root))
        self.assertEqual(cmd_untiered[cmd_untiered.index("--model") + 1], "gemini-4-argon")
        self.assertEqual(cmd_untiered[cmd_untiered.index("--effort") + 1], "high")

    def test_stream_input_is_one_user_message_line(self):
        prompt = "line one\nline two with --flags and \"quotes\""
        data = cm.AgySession.stream_input(prompt)
        self.assertTrue(data.endswith(b"\n"))
        self.assertEqual(data.count(b"\n"), 1)
        self.assertEqual(json.loads(data), {"event": "user",
                                            "message": {"content": [{"type": "text", "text": prompt}]}})

    async def test_large_prompt_goes_to_agy_through_stdin(self):
        # The session of 2026-11-06 failed with E2BIG: the prompt was one argv string.
        fake = self.root / "fake-agy"
        fake.write_text(FAKE_AGY.replace("PYTHON", sys.executable))
        fake.chmod(0o755)
        self.model.credential.executable = str(fake)
        record = self.root / "record.json"
        prompt = "x" * (300 * 1024) + " --print=not-a-flag"
        with patch.dict(os.environ, {"FAKE_AGY_RECORD": str(record)}):
            await self.session.start_turn(self.model, cm.TurnInput(text=prompt), "system rules", True)
            chunks = [c async for c in self.session.stream(self.model)]
            await self.session.proc.wait()
        seen = json.loads(record.read_text())
        self.assertLess(max(len(arg.encode()) for arg in seen["argv"]), 4096)
        self.assertEqual(seen["argv"][1:5], ["--input-format", "stream-json", "--output-format", "stream-json"])
        lines = seen["stdin"].splitlines()
        self.assertEqual(len(lines), 1)
        message = json.loads(lines[0])
        self.assertEqual(message["event"], "user")
        text = message["message"]["content"][0]["text"]
        self.assertTrue(text.startswith("<agent-instructions>\nsystem rules\n</agent-instructions>"))
        self.assertTrue(text.endswith(prompt))
        reply = "".join(b.text for c in chunks for b in c.content if isinstance(b, TextBlock))
        self.assertEqual(reply, f"received {len(text)} characters")
        self.assertEqual(self.session.data["native_id"], "fake-conversation")

    async def test_a_process_that_cannot_start_raises_cli_unavailable(self):
        cases = (([str(self.root / "missing-agy")], "ENOENT"),
                 (["/bin/true", "y" * (200 * 1024)], "E2BIG"))
        for cmd, code in cases:
            with self.assertRaises(cm.CLISpawnError) as caught:
                await self.session._spawn(cmd, str(self.root), dict(os.environ), b"input")
            self.assertIsInstance(caught.exception, cm.CLIUnavailableError)
            self.assertIn(code, str(caught.exception))
            self.assertIn("agy CLI", str(caught.exception))
            self.assertIsNone(self.session.proc)

    def test_environment_keeps_native_config_and_uses_distinct_sockets(self):
        with patch.dict(os.environ, {"AGY_CONFIG_DIR": str(self.root / "native")}):
            one = self.session.environment()
            two = cm.AgySession("two").environment()
        self.assertEqual(one["AGY_CONFIG_DIR"], str(self.root / "native"))
        self.assertNotEqual(one["AGENTSCOPE_BRIDGE_SOCKET"], two["AGENTSCOPE_BRIDGE_SOCKET"])

    async def events(self, rows):
        for row in rows:
            await self.session.inbox.put(("event", self.session.generation, row))
        return [chunk async for chunk in self.session.stream(self.model)]

    async def test_stream_parses_init_steps_tools_and_result(self):
        rows = [
            {"event": "init", "conversation_id": "conv-123"},
            {"event": "step_update", "step_update": {"conversation_id": "conv-123", "step_index": 0, "state": "DONE", "step_type": "user_input"}},
            {"event": "step_update", "step_update": {"conversation_id": "conv-123", "step_index": 1, "state": "ACTIVE", "step_type": "agent_response", "thinking_delta": "plan first"}},
            {"event": "step_update", "step_update": {"conversation_id": "conv-123", "step_index": 2, "state": "ACTIVE", "step_type": "tool", "tool_name": "read_file", "tool_info": {"name": "read_file", "parameters": {"Path": "/tmp/a.txt"}}}},
            {"event": "step_update", "step_update": {"conversation_id": "conv-123", "step_index": 3, "state": "ACTIVE", "step_type": "tool", "tool_name": "mcp_agentscope_ModelList", "tool_info": {"name": "mcp_agentscope_ModelList", "parameters": {}}}},
            {"event": "step_update", "step_update": {"conversation_id": "conv-123", "step_index": 4, "state": "ACTIVE", "step_type": "agent_response", "text_delta": "hello"}},
            {"event": "result", "result": {"conversation_id": "conv-123", "status": "SUCCESS", "response": "hello", "usage": {"input_tokens": 100, "output_tokens": 5, "cache_read_tokens": 20}}},
        ]
        chunks = await self.events(rows)
        text = [b.text for c in chunks for b in c.content if isinstance(b, TextBlock)]
        thinking = [b.thinking for c in chunks for b in c.content if isinstance(b, ThinkingBlock)]
        self.assertEqual(text, ["hello"])
        self.assertTrue(any("plan first" in t for t in thinking))
        self.assertTrue(any("read_file: /tmp/a.txt" in t for t in thinking))
        self.assertFalse(any("mcp_agentscope_ModelList" in t for t in thinking))
        self.assertEqual(cm.AgySession("one").data["native_id"], "conv-123")
        self.assertEqual(chunks[-1].usage.input_tokens, 120)
        self.assertEqual(chunks[-1].usage.output_tokens, 5)

    async def test_result_only_and_quota_errors(self):
        chunks = await self.events([{"event": "result", "result": {"status": "SUCCESS", "response": "answer"}}])
        self.assertEqual(chunks[0].content[0].text, "answer")
        with self.assertRaises(cm.CLIUnavailableError):
            await self.events([{"event": "result", "result": {"status": "ERROR", "error": "usage limit reached"}}])

    def test_quota_order_is_the_four_families_then_flash(self):
        names = cm._agy_attempt_names("gemini-4-argon-high", "high")
        self.assertEqual(names, [
            "gemini-4-argon-high",
            "gemini-4-neon-high",
            "gemini-4-carbon-high",
            "gemini-4-hydrogen-high",
            "gemini-3.8-flash-high",
        ])
        self.assertEqual(cm._agy_attempt_names("gemini-4-neon-xhigh", ""), [
            "gemini-4-neon-xhigh",
            "gemini-4-argon-high",
            "gemini-4-carbon-high",
            "gemini-4-hydrogen-xhigh",
            "gemini-3.8-flash-high",
        ])
        self.assertNotIn("gpt-oss-120b-medium", names)
        forced = cm._agy_attempt_names("gpt-oss-120b-medium", "medium")
        self.assertEqual(forced, [
            "gemini-4-argon-medium",
            "gemini-4-neon-medium",
            "gemini-4-carbon-medium",
            "gemini-4-hydrogen-medium",
            "gemini-3.8-flash-medium",
        ])

    def test_catalog_lists_argon_neon_carbon_hydrogen_then_flash(self):
        names = [card.name for card in cm.AgyChatModel.list_models()]
        self.assertEqual(names[0], "gemini-4-argon-high")
        for name in ("gemini-4-neon-high", "gemini-4-neon-xhigh", "gemini-4-carbon-high",
                     "gemini-4-hydrogen-high", "gemini-4-hydrogen-xhigh", "gemini-3.8-flash-high"):
            self.assertIn(name, names)
        self.assertEqual(names[-1], "gemini-3.8-flash-low")
        self.assertLess(names.index("gemini-4-hydrogen-low"), names.index("gemini-3.8-flash-high"))
        self.assertNotIn("claude-opus-5-5-high", names)
        self.assertNotIn("gpt-oss-120b-medium", names)

    async def test_a_quota_refusal_uses_another_antigravity_model(self):
        # Gemini 4 Argon is at its quota. The next Gemini model still answers.
        from agentscope.message import Msg

        cm._agy_until.clear()
        self.addCleanup(cm._agy_until.clear)
        fake = self.root / "quota-agy"
        fake.write_text(QUOTA_AGY.replace("PYTHON", sys.executable))
        fake.chmod(0o755)
        model = cm.AgyChatModel(
            credential=cm.AgyCredential(executable=str(fake)),
            model="gemini-4-argon-high",
            parameters=cm.AgyChatModel.Parameters(),
        )
        model.bind(session_id="quota", agent_name="grunt", workspace_dir=str(self.root))
        record = self.root / "quota-record.json"
        messages = [Msg(name="user", role="user", content=[TextBlock(text="ping")])]
        with patch.dict(os.environ, {"FAKE_AGY_RECORD": str(record)}):
            stream = await model._call_api("gemini-4-argon-high", messages, None, None)
            chunks = [chunk async for chunk in stream]
            rows = json.loads(record.read_text())
            record.unlink()
            again = await model._call_api("gemini-4-argon-high", messages, None, None)
            async for _chunk in again:
                pass
        text = "".join(block.text for chunk in chunks for block in chunk.content if isinstance(block, TextBlock))
        self.assertEqual(text, "pong")
        self.assertEqual([row["model"] for row in rows], [
            "gemini-4-argon-high",
            "gemini-4-neon-high",
            "gemini-4-carbon-high",
            "gemini-4-hydrogen-high",
            "gemini-3.8-flash-high",
        ])
        self.assertEqual(rows[-1]["conversation"], "")
        self.assertEqual(model.model, "gemini-4-argon-high")
        self.assertEqual(cm.served_mark(model), ("gemini-3.8-flash-high", ""))
        second = json.loads(record.read_text())
        self.assertEqual([row["model"] for row in second], ["gemini-3.8-flash-high"])
        self.assertEqual(second[0]["conversation"], "flash-conv")
        session = cm.REGISTRY.get(model.session_key(messages), cm.AgySession)
        self.addAsyncCleanup(session.close)
        kept = session.command(model, str(self.root))
        self.assertEqual(kept[kept.index("--conversation") + 1], "argon-conv")

    async def test_bridge_call_returns_then_resumes_same_process(self):
        future = asyncio.get_running_loop().create_future()
        call = cm.PendingCall("call-one", "ModelList", {}, future)
        await self.session.inbox.put(("call", None, call))
        await self.session.inbox.put(("event", self.session.generation, {"event": "result", "result": {"status": "SUCCESS"}}))
        chunks = [c async for c in self.session.stream(self.model)]
        self.assertEqual(chunks[0].content[0].name, "ModelList")
        self.assertEqual(self.session.pending, [call])
        self.assertFalse(future.done())

    def test_install_preserves_config_and_is_idempotent(self):
        original = {"mcpServers": {"eventlog": {"disabled": False, "serverUrl": "http://127.0.0.1:2334/mcp"}}}
        config = self.root / "mcp_config.json"
        config.write_text(json.dumps(original, indent=2) + "\n")
        self.assertTrue(agy_setup.install(self.root))
        saved = json.loads(config.read_text())
        self.assertEqual(saved["mcpServers"]["eventlog"], original["mcpServers"]["eventlog"])
        self.assertIs(saved["mcpServers"]["agentscope"]["eager"], True)
        self.assertFalse(agy_setup.install(self.root))
        saved["mcpServers"]["agentscope"]["command"] = "someone-else"
        config.write_text(json.dumps(saved))
        with self.assertRaises(ValueError):
            agy_setup.install(self.root)


if __name__ == "__main__":
    unittest.main()
