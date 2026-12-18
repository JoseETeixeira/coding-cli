"""Use real sockets to test provider fallback and bridge shutdown."""
import asyncio
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from agentscope_hub import cli_models as cm
from agentscope_hub.bridge import Host


class BridgeRoutingTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="as-bridge-")
        self.addCleanup(self.temp.cleanup)
        for name in ("RUN_DIR", "STATE_DIR"):
            change = patch.object(cm, name, Path(self.temp.name) / name)
            change.start()
            self.addCleanup(change.stop)
        self.sessions = [cls("same-session:manager") for cls in
                         (cm.ClaudeSession, cm.CodexSession, cm.GrokSession, cm.AgySession)]
        for session in self.sessions:
            self.addAsyncCleanup(session.close)

    async def connect(self, session):
        reader, writer = await asyncio.open_unix_connection(str(session.bridge.path))
        self.addCleanup(writer.close)
        return reader, writer

    async def roundtrip(self, session, name):
        reader, writer = await self.connect(session)
        writer.write((json.dumps({"op": "call", "id": 1, "name": name,
                                  "arguments": {"content": "fixture"}}) + "\n").encode())
        await writer.drain()
        kind, _, call = await asyncio.wait_for(session.inbox.get(), .5)
        self.assertEqual((kind, call.name), ("call", name))
        call.future.set_result({"content": [{"type": "text", "text": "delivered"}], "isError": False})
        reply = json.loads(await asyncio.wait_for(reader.readline(), .5))
        self.assertEqual(reply["content"][0]["text"], "delivered")
        writer.close()
        await writer.wait_closed()

    async def test_return_to_primary_after_each_fallback(self):
        primary, codex, grok, agy = self.sessions
        await primary.bridge.start()
        for fallback in (codex, grok, agy, codex):
            await fallback.bridge.start()
            await self.roundtrip(fallback, "TeamSay")
            # start() is a no-op when the primary listener already exists.
            await primary.bridge.start()
            await self.roundtrip(primary, "AgentCreate")
            self.assertTrue(fallback.inbox.empty())

    async def test_close_one_provider_keeps_other_provider_reachable(self):
        primary, fallback, _, _ = self.sessions
        await primary.bridge.start()
        await fallback.bridge.start()
        await primary.bridge.close()
        await self.roundtrip(fallback, "TeamSay")

    async def test_native_ids_survive_new_provider_sockets(self):
        for session in self.sessions:
            session.data["native_id"] = session.backend + "-existing-native-id"
            session.save()
            restored = type(session)(session.key)
            self.assertEqual(restored.data["native_id"], session.data["native_id"])
            self.assertEqual(restored.state_path, session.state_path)

    async def test_shutdown_closes_connected_bridge(self):
        session = self.sessions[0]
        await session.bridge.start()
        host = Host(str(session.bridge.path), lambda: asyncio.sleep(0))
        self.assertTrue(await host.connect())
        self.addCleanup(host.writer.close)
        self.assertEqual((await host.request({"op": "list"}))["tools"], [])
        await session.bridge.close()
        for _ in range(20):
            if host.writer is None:
                break
            await asyncio.sleep(.01)
        self.assertIsNone(host.writer)
        self.assertIn("error", await host.request({"op": "call", "name": "TeamSay"}))


if __name__ == "__main__":
    unittest.main()
