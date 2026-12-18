"""The hub posts that an agent or a script makes do not use the owner's name.

The event-log writer stores a hub user message as host 'web' (the owner's words)
only when its name is in OWNER_NAMES. Skill mining reads those rows."""
import json
import unittest
from pathlib import Path
from unittest.mock import patch

from agentscope_hub import client, legacy_import
from eventlog.sources.hub import OWNER_NAMES

ROOT = Path(__file__).resolve().parents[2]


class SenderIdentityTests(unittest.TestCase):
    def test_sender_names_are_not_owner_names(self):
        for name in (client.ASK_SENDER, legacy_import.SENDER, "agent-sop"):
            self.assertNotIn(name, OWNER_NAMES)
        self.assertIn("owner", OWNER_NAMES)

    def test_run_posts_as_agent_ask(self):
        posts = []

        def fake_stream(agent_id, session_id, ready):
            ready.set()
            return iter(())

        with patch.object(client, "stream", fake_stream), \
                patch.object(client, "call", lambda *args: posts.append(args)):
            client.run("ag1", "s1", "Do the task.", timeout=0)
        method, path, body = posts[0]
        self.assertEqual((method, path), ("POST", "/chat/"))
        self.assertEqual(body["input"]["name"], "agent-ask")
        self.assertEqual(body["input"]["content"][0]["text"], "Do the task.")

    def test_run_sop_posts_as_agent_sop(self):
        try:
            from agentscope_hub import mcp_server
        except ImportError as exc:  # the mcp package is absent in this interpreter
            self.skipTest(str(exc))
        posts = []

        def fake_call(method, path, body=None):
            posts.append((method, path, body))
            return {"sops": [{"id": "sop1", "data": {"name": "Batman workflow"}}]} if method == "GET" else {"id": "r1"}

        with patch.object(mcp_server.client, "call", fake_call):
            json.loads(mcp_server.agents_run_sop("Batman workflow", "Plan the change."))
        method, path, body = posts[-1]
        self.assertEqual((method, path), ("POST", "/sop/sop1/runs"))
        self.assertEqual(body["inputs"][0]["name"], mcp_server.SOP_SENDER)
        self.assertEqual(mcp_server.SOP_SENDER, "agent-sop")

    def test_no_caller_posts_as_owner(self):
        for relative in ("agentscope_hub/client.py", "agentscope_hub/mcp_server.py",
                         "agentscope_hub/legacy_import.py"):
            body = (ROOT / relative).read_text(encoding="utf-8")
            self.assertNotIn('"name": "owner"', body, relative)


if __name__ == "__main__":
    unittest.main()
