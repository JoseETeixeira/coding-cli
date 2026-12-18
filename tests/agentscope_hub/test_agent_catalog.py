"""The agents that the hub shows (sync.NOT_IN_HUB) and the command that hides old records (sync --retire)."""
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agentscope_hub import ask, client, mcp_server, sync

KEPT = ("batman", "manager", "frame_describer", "cpp-native", "godot-dev", "openmu-godot", "webgames-dev",
        "tree-specialist", "pixel-artist")
OUT = ("byond-dev", "byondot-engine", "channel-researcher", "diffusion-ml", "roblox-dev", "unreal-dev",
       "llm-fullstack", "fellow-software", "flutter-mobile", "ts-cloud",
       "private-simulation", "story-narrative", "webgames-promoter")


class FakeAPI(sync.API):
    """A hub with one record for each name. Each call that is not a GET goes to ``writes``."""

    def __init__(self, names=(), hides=True):
        self.names, self.writes, self.data = names, [], {"hidden": False} if hides else {}

    def __call__(self, method, path, body=None):
        if method != "GET":
            self.writes.append((method, path, body))
            return {"agent_id": f"id-{(body or {}).get('name')}"}
        return {"agents": [{"id": f"id-{n}", "data": {**self.data, "name": n, "chat_config": {
            "invite_config": {"invitable": True, "invite_description": f"About {n}"}}}} for n in self.names]}


class CatalogTests(unittest.TestCase):
    def setUp(self):
        quiet = contextlib.redirect_stdout(io.StringIO())
        quiet.__enter__()
        self.addCleanup(quiet.__exit__, None, None, None)

    def test_sync_creates_only_the_active_agents(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "agents").mkdir()
            for name in KEPT + OUT:
                if name != "manager":
                    (Path(tmp) / "agents" / f"{name}.agent.md").write_text(
                        f"---\nname: {name}\ndescription: About {name}\n---\nBody\n")
            with mock.patch.object(sync, "CODING_CLI", Path(tmp)):
                ids = sync.ensure_agents(FakeAPI())
        self.assertEqual(set(ids), set(KEPT))

    def test_preview_writes_nothing(self):
        api = FakeAPI(KEPT + OUT)
        self.assertEqual(sync.retire_agents(api), list(OUT))
        self.assertEqual(api.writes, [])

    def test_apply_only_hides_and_never_deletes(self):
        api = FakeAPI(KEPT + OUT)
        self.assertEqual(sync.retire_agents(api, apply=True), list(OUT))
        self.assertEqual(api.writes, [("PATCH", f"/agent/id-{n}", {"hidden": True, "chat_config": {
            "invite_config": {"invitable": False, "invite_description": f"About {n}"}}}) for n in OUT])

    def test_an_old_hub_release_gets_no_write(self):
        api = FakeAPI(("unreal-dev",), hides=False)
        with self.assertRaisesRegex(SystemExit, "Deploy first"):
            sync.retire_agents(api, apply=True)
        self.assertEqual(api.writes, [])

    def test_sync_writes_the_invitation_in_chat_config(self):
        api = FakeAPI()
        sync.ensure_agents(api)
        for _, _, body in api.writes:
            self.assertNotIn("invite_config", body)
            self.assertFalse(body["hidden"])
            self.assertTrue(body["chat_config"]["invite_config"]["invitable"], body["name"])

    def test_the_agent_lists_leave_out_a_hidden_agent(self):
        invite = {"invite_config": {"invitable": True, "invite_description": "About it"}}
        records = {n: {"data": {"name": n, "hidden": n == "old", "chat_config": invite}} for n in ("new", "old")}
        out = io.StringIO()
        with mock.patch.object(client, "agents", lambda: records), mock.patch("sys.argv", ["agents", "list"]):
            with contextlib.redirect_stdout(out):
                ask.main()
            self.assertEqual(json.loads(mcp_server.agents_list()), [{"name": "new", "description": "About it"}])
        self.assertIn("About it", out.getvalue())
        self.assertNotIn("old", out.getvalue())

    def test_the_agent_lists_accept_sparse_and_legacy_records(self):
        records = {
            "bare": {"data": {"name": "bare"}},
            "null": {"data": {"name": "null", "chat_config": None}},
            "nullinv": {"data": {"name": "nullinv", "chat_config": {"invite_config": None}}},
            "legacy": {"data": {"name": "legacy", "invite_config": {"invite_description": "Old text"}}},
            "nested": {"data": {"name": "nested", "invite_config": {"invite_description": "Old text"},
                                "chat_config": {"invite_config": {"invite_description": "New text"}}}},
            "partial": {"data": {"name": "partial", "invite_config": {"invite_description": "Old text"},
                                 "chat_config": {"invite_config": {"invite_description": ""}}}},
        }
        out = io.StringIO()
        with mock.patch.object(client, "agents", lambda: records), mock.patch("sys.argv", ["agents", "list"]):
            with contextlib.redirect_stdout(out):
                ask.main()
            rows = {r["name"]: r["description"] for r in json.loads(mcp_server.agents_list())}
        self.assertEqual(rows, {"bare": "", "null": "", "nullinv": "", "legacy": "Old text",
                                 "nested": "New text", "partial": "Old text"})
        lines = {line.split()[0]: line for line in out.getvalue().splitlines() if line.strip()}
        self.assertEqual(set(lines), set(records))
        self.assertIn("New text", lines["nested"])
        self.assertNotIn("Old text", lines["nested"])
        self.assertIn("Old text", lines["legacy"])
        self.assertIn("Old text", lines["partial"])
        for name in ("bare", "null", "nullinv"):
            self.assertNotIn("text", lines[name])

    def test_the_retire_command_does_not_run_the_sync(self):
        api = FakeAPI(("byondot-engine",))
        with mock.patch.object(sync, "API", lambda *_: api), mock.patch.object(sync, "ensure_credentials") as ensure:
            with mock.patch("sys.argv", ["sync", "--retire"]):
                sync.main()
            self.assertEqual(api.writes, [])
            with mock.patch("sys.argv", ["sync", "--retire", "--apply"]):
                sync.main()
            self.assertEqual([w[:2] for w in api.writes], [("PATCH", "/agent/id-byondot-engine")])
            with mock.patch("sys.argv", ["sync", "--apply"]), contextlib.redirect_stderr(io.StringIO()):
                self.assertRaises(SystemExit, sync.main)
            ensure.assert_not_called()


if __name__ == "__main__":
    unittest.main()
