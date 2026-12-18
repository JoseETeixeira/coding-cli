"""The hub connector broker and the connector renderer (ADR 0025)."""
import functools
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch

from agentscope_hub import cli_models as cm, connector_broker as broker, connectors, hubs

ROOT = Path(__file__).resolve().parents[2]
BOOTSTRAP = ROOT / "Scripts/bootstrap_agentscope.sh"


class BrokerCase(unittest.TestCase):
    """A temporary broker store and home. Every command of the built-in list exists."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        builtin = functools.partial(connectors.builtin, home=self.home)
        for target, name, value in ((broker, "STORE", self.home / "store"),
                                    (connectors, "builtin", lambda root=connectors.CODING_CLI, home=None: builtin(root)),
                                    (broker, "_available", lambda c: True),
                                    (cm, "STATE_DIR", self.home), (cm, "RUN_DIR", self.home / "run")):
            p = patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.env = {"OPENAI_API_KEY": "x"}


class BridgeTest(BrokerCase):
    """The agentscope bridge entry must not change (the hub is live)."""

    def test_claude_bridge_document_is_the_previous_literal(self):
        model = cm.ClaudeCodeChatModel(credential=cm.ClaudeCodeCredential(), model="claude-opus-5-5")
        session = cm.ClaudeSession("connectors:claude")
        cmd = session.command(model, "Fixture", str(self.home))
        before = {"mcpServers": {"agentscope": {"type": "stdio", "command": sys.executable,
                                                "args": [str(cm.BRIDGE), "--socket", str(session.bridge.path)],
                                                "timeout": cm.CLAUDE_MCP_TIMEOUT_MS}}}
        index = cmd.index("--mcp-config")
        self.assertEqual(cmd[index + 1], json.dumps(before))
        self.assertEqual(cm.CLAUDE_MCP_TIMEOUT_MS, 24 * 3600 * 1000)
        catalog = json.loads(cmd[index + 2])["mcpServers"]
        self.assertIn("eventlog", catalog)
        self.assertNotIn("agentscope", catalog)

    def test_codex_bridge_flags_are_the_previous_literal(self):
        socket = self.home / "bridge.sock"
        before = [
            "-c", f"mcp_servers.agentscope.command={json.dumps(sys.executable)}",
            "-c", f"mcp_servers.agentscope.args={json.dumps([str(cm.BRIDGE), '--socket', str(socket)])}",
            "-c", "mcp_servers.agentscope.tool_timeout_sec=86400",
            "-c", "mcp_servers.agentscope.startup_timeout_sec=60",
            "-c", 'mcp_servers.agentscope.default_tools_approval_mode="approve"',
        ]
        flags = broker.codex_args(socket, self.env)
        self.assertEqual(flags[:len(before)], before)
        self.assertIn('mcp_servers.eventlog.env.EVENTLOG_HOST="codex"', flags)

    def test_codex_command_gets_the_broker_flags(self):
        model = cm.CodexChatModel(credential=cm.CodexCredential(), model="gpt-6.2-astra")
        model.bind(session_id="one", agent_name="grunt", workspace_dir=str(self.home))
        session = cm.CodexSession("connectors:codex")
        with patch.dict(os.environ, self.env):
            cmd = session.command(model, [], str(self.home))
            flags = broker.codex_args(session.bridge.path)
        start = cmd.index(flags[1]) - 1
        self.assertEqual(cmd[start:start + len(flags)], flags)

    def test_user_config_bridge_for_grok_and_agy(self):
        b = connectors.bridge(python="/py")
        self.assertEqual(connectors.entry("grok", b), {
            "command": "/py", "args": [str(cm.BRIDGE), "--socket-env", "AGENTSCOPE_BRIDGE_SOCKET"],
            "tool_timeout_sec": 86400, "startup_timeout_sec": 60, "enabled": True})
        self.assertEqual(connectors.entry("agy", b), {
            "command": "/py", "args": [str(cm.BRIDGE), "--socket-env", "AGENTSCOPE_BRIDGE_SOCKET"],
            "timeoutSeconds": 86400, "eager": True})


class CatalogTest(BrokerCase):
    def test_one_change_reaches_every_provider(self):
        broker.put("demo", {"command": "/bin/demo", "args": ["mcp"], "tool_timeout_sec": 90})
        claude = json.loads(broker.claude_args("/s", self.env)[2])["mcpServers"]
        self.assertEqual(claude["demo"], {"type": "stdio", "command": "/bin/demo", "args": ["mcp"]})
        self.assertIn("mcp_servers.demo.tool_timeout_sec=90", broker.codex_args("/s", self.env))
        for provider in ("grok", "agy"):
            self.assertIn("demo", connectors.servers(provider, broker.catalog()))

    def test_change_and_remove_a_builtin_connector(self):
        broker.put("rea", {"tool_timeout_sec": 900})
        rea = {c.name: c for c in broker.catalog()}["rea"]
        self.assertEqual((rea.tool_timeout_sec, rea.args), (900, ("mcp",)))
        broker.remove("rea")
        self.assertNotIn("rea", {c.name for c in broker.catalog()})
        broker.put("rea", {})
        self.assertIn("rea", {c.name for c in broker.catalog()})
        with self.assertRaises(KeyError):
            broker.remove("nothing")

    def test_bad_input_is_refused_and_a_bad_store_entry_is_skipped(self):
        for fields in ({"command": "/x", "url": "https://y"}, {"command": "/x", "bogus": 1},
                       {"command": "/x", "providers": ["other"]}, {"command": "/x", "secrets": ["lower"]}):
            with self.assertRaises(ValueError):
                broker.put("bad", fields)
        broker.STORE.mkdir()
        (broker.STORE / "catalog.json").write_text(json.dumps({"set": {"broken": {"command": 3}}}))
        self.assertIn("eventlog", {c.name for c in broker.catalog()})

    def test_a_connector_waits_for_its_secret(self):
        self.assertNotIn("polyfork", {c.name for c in broker.launch("codex", self.env)})
        self.assertNotIn("gpt-image-2", {c.name for c in broker.launch("claude", {})})
        broker.set_secret("POLYFORK_KEY", "pf-test")
        path = broker.STORE / "secrets/POLYFORK_KEY"
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertIn("polyfork", {c.name for c in broker.launch("codex", self.env)})
        self.assertNotIn("polyfork", {c.name for c in broker.launch("claude", self.env)})
        self.assertEqual(broker.launch_env({"A": "1"}), {"A": "1", "POLYFORK_KEY": "pf-test"})
        flags = " ".join(broker.codex_args("/s", self.env))
        self.assertIn('bearer_token_env_var="POLYFORK_KEY"', flags)
        self.assertNotIn("pf-test", flags + json.dumps(broker.describe()))
        for name in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "AGENTSCOPE_SESSION", "GROK_HOME", "lower"):
            with self.assertRaises(ValueError):
                broker.set_secret(name, "x")

    def test_sign_in_state_for_login_connectors(self):
        creds = self.home / ".claude/.credentials.json"
        creds.parent.mkdir()
        creds.write_text(json.dumps({"mcpOAuth": {"tripo|abc": {"accessToken": "t"}}}))
        with patch.object(Path, "home", return_value=self.home):
            state = broker.sign_in_state()
            described = broker.describe()
        self.assertEqual(state["tripo"]["claude"], "signed in")
        self.assertEqual(state["suno"]["claude"], "sign-in needed")
        self.assertNotIn("claude", state.get("eventlog", {}))
        tripo = next(r for r in described["connectors"] if r["name"] == "tripo")
        self.assertEqual(tripo["sign_in"]["codex"]["command"], "codex mcp login tripo")
        suno = next(r for r in described["connectors"] if r["name"] == "suno")
        self.assertEqual(suno["sign_in"]["grok"]["command"], "grok mcp login suno")
        self.assertEqual(suno["sign_in"]["agy"]["command"], "/mcp in the CLI")
        self.assertNotIn('"t"', json.dumps(described))


class RoutesTest(BrokerCase):
    def test_hub_routes_change_the_catalog_once(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        app = FastAPI()
        broker.add_routes(app)
        client = TestClient(app)
        self.assertEqual(client.put("/hub-api/connectors/demo", json={"url": "https://d.invalid/mcp"}).status_code, 200)
        self.assertEqual(client.get("/hub-api/connectors/render/agy").json()["demo"], {"serverUrl": "https://d.invalid/mcp"})
        self.assertEqual(client.put("/hub-api/connectors/bad", json={"command": "/x", "url": "y"}).status_code, 400)
        names = [row["name"] for row in client.delete("/hub-api/connectors/demo").json()["connectors"]]
        self.assertNotIn("demo", names)
        self.assertEqual(client.get("/hub-api/connectors/render/other").status_code, 404)


class RenderTest(unittest.TestCase):
    def setUp(self):
        self.items = connectors.builtin(Path("/repo"), Path("/h"))

    def test_eventlog_gets_the_host_name_of_each_provider(self):
        got = {p: connectors.servers(p, self.items)["eventlog"]["env"]["EVENTLOG_HOST"] for p in connectors.PROVIDERS}
        self.assertEqual(got, {"claude": "claude_code", "codex": "codex", "grok": "grok", "agy": "agy"})

    def test_provider_formats(self):
        claude = connectors.servers("claude", self.items)
        self.assertEqual(claude["suno"], {"type": "http", "url": "https://api.suno.com/mcp"})
        self.assertEqual(claude["gpt-image-2"]["timeout"], 600_000)
        self.assertNotIn("timeout", claude["rea"])  # Claude Code keeps its own long default
        codex = connectors.servers("codex", self.items)
        self.assertEqual(codex["gpt-image-2"]["env_vars"], ["OPENAI_API_KEY"])
        self.assertEqual(codex["polyfork"], {"url": "https://polyfork.dev/mcp", "bearer_token_env_var": "POLYFORK_KEY"})
        self.assertNotIn("env_vars", connectors.servers("grok", self.items)["gpt-image-2"])
        agy = connectors.servers("agy", self.items)
        self.assertEqual(agy["suno"], {"serverUrl": "https://api.suno.com/mcp"})
        self.assertEqual(agy["eventlog"]["timeoutSeconds"], 120)
        self.assertNotIn("tripo", agy)  # Tripo has OAuth clients only for Claude Code and Codex

    def test_toml_parses_and_round_trips(self):
        for provider in ("codex", "grok"):
            parsed = tomllib.loads(connectors.toml_block(provider, self.items))["mcp_servers"]
            self.assertEqual(parsed, connectors.servers(provider, self.items))

    def test_no_secret_in_any_rendering(self):
        text = json.dumps({p: connectors.servers(p, self.items) for p in connectors.PROVIDERS})
        self.assertIsNone(re.search(r"sk-[A-Za-z0-9]|pf_[a-f0-9]{8}|Bearer ", text))

    def test_hub_list_comes_from_the_broker(self):
        self.assertEqual([row[0] for row in hubs.LOCAL_MCPS], ["eventlog", "gpt-image-2", "rea", "agents"])
        self.assertEqual(hubs.LOCAL_MCPS[0][3].url, "http://127.0.0.1:2334/mcp")
        self.assertEqual([row[4] for row in hubs.LOCAL_MCPS], [False, True, True, True])

    def test_repository_adapters_match_the_builtin_list(self):
        if not str(ROOT).startswith(str(Path.home()) + os.sep):
            self.skipTest("the adapters hold the paths of the source machine")
        stale = [str(p) for p, text in connectors.repo_files(ROOT).items()
                 if not p.exists() or p.read_text(encoding="utf-8") != text]
        self.assertEqual(stale, [], "run: python3 agentscope_hub/connectors.py write-repo")


class SyncTest(BrokerCase):
    def test_toml_sync_adds_updates_and_removes_only_its_own_entries(self):
        path = self.home / "config.toml"
        original = 'model = "x"\n\n[mcp_servers.suno]\nurl = "https://other"\n'
        path.write_text(original)
        report = broker.sync("codex", path)
        self.assertEqual(report["differs"], ["suno"])
        self.assertEqual(path.read_text(), original)  # report only
        report = broker.sync("codex", path, write=True)
        self.assertIn("eventlog", report["added"])
        data = tomllib.loads(path.read_text())
        self.assertEqual(data["model"], "x")
        self.assertEqual(data["mcp_servers"]["suno"], {"url": "https://other"})  # not written by the broker
        self.assertTrue(list(self.home.glob("config.toml.bak-connectors-*")))
        # One change in the broker reaches the file at the next sync.
        broker.put("hcsmith", {"args": ["mcp", "--quiet"]})
        broker.put("demo", {"command": "/bin/demo"})
        report = broker.sync("codex", path, write=True)
        self.assertEqual((report["updated"], report["added"]), (["hcsmith"], ["demo"]))
        data = tomllib.loads(path.read_text())
        self.assertEqual(data["mcp_servers"]["hcsmith"]["args"], ["mcp", "--quiet"])
        broker.remove("demo")
        report = broker.sync("codex", path, write=True)
        self.assertEqual(report["removed"], ["demo"])
        self.assertNotIn("demo", tomllib.loads(path.read_text())["mcp_servers"])
        self.assertEqual(tomllib.loads(path.read_text())["model"], "x")
        # --replace takes over an entry that someone else wrote.
        report = broker.sync("codex", path, write=True, replace=["suno"])
        self.assertEqual(report["updated"], ["suno"])
        self.assertEqual(tomllib.loads(path.read_text())["mcp_servers"]["suno"], {"url": "https://api.suno.com/mcp"})

    def test_json_sync_keeps_other_settings_and_adds_the_bridge_for_agy(self):
        path = self.home / "mcp_config.json"
        path.write_text(json.dumps({"other": 1, "mcpServers": {"rea": {"command": "/x"}}}))
        report = broker.sync("agy", path, write=True)
        data = json.loads(path.read_text())
        self.assertEqual(data["other"], 1)
        self.assertEqual(data["mcpServers"]["rea"], {"command": "/x"})
        self.assertEqual(report["differs"], ["rea"])
        self.assertIs(data["mcpServers"]["agentscope"]["eager"], True)
        self.assertNotIn("tripo", data["mcpServers"])

    def test_missing_commands_are_skipped(self):
        with patch.object(broker, "_available", lambda c: c.name != "blender"):
            report = broker.sync("claude", self.home / ".claude.json", write=True)
        self.assertEqual(report["skipped"], ["blender"])

    def test_bridge_install_raises_on_a_different_entry(self):
        path = self.home / "agy.json"
        self.assertTrue(connectors.install_bridge("agy", path))
        self.assertFalse(connectors.install_bridge("agy", path))
        path.write_text(json.dumps({"mcpServers": {"agentscope": {"command": "other"}}}))
        with self.assertRaises(ValueError):
            connectors.install_bridge("agy", path)


@unittest.skipUnless(BOOTSTRAP.is_file(), "Requires the private host installer")
class BootstrapTest(unittest.TestCase):
    """The bootstrap helper renders the host MCP servers from the built-in list."""

    def helper(self, home: Path, *args: str, stdin: str = "") -> str:
        text = BOOTSTRAP.read_text()
        code = text.split("read -r -d '' HELPER <<'PYEOF' || true\n", 1)[1].split("\nPYEOF\n", 1)[0]
        env = {**os.environ, "HOME": str(home), "BS_DRY": "0", "BS_FORCE": "0", "BS_STAMP": "t",
               "BS_SOURCE_HOME": "/nowhere", "BS_DEST": str(ROOT), "BS_SCRIPT_DIR": str(ROOT / "Scripts")}
        result = subprocess.run([sys.executable, "-I", "-c", code, *args], input=stdin, env=env,
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def test_host_configs_get_the_builtin_servers(self):
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            self.helper(home, "config", ".codex/config.toml", "600", "mcp=codex", stdin='model = "m"\n')
            codex = tomllib.loads((home / ".codex/config.toml").read_text())
            self.assertEqual(codex["model"], "m")
            self.assertEqual(codex["mcp_servers"]["eventlog"]["env"]["EVENTLOG_HOST"], "codex")
            self.assertIn("tripo", codex["mcp_servers"])
            self.assertNotIn("blender", codex["mcp_servers"])  # not installed in this home
            self.helper(home, "config", ".grok/config.toml", "600", "mcp=grok", stdin="[ui]\nyolo = false\n")
            grok = tomllib.loads((home / ".grok/config.toml").read_text())["mcp_servers"]
            self.assertEqual(grok["agentscope"]["args"][1:], ["--socket-env", "AGENTSCOPE_BRIDGE_SOCKET"])
            self.helper(home, "config", ".gemini/config/mcp_config.json", "644", "mcp=agy", stdin="{}\n")
            agy = json.loads((home / ".gemini/config/mcp_config.json").read_text())["mcpServers"]
            self.assertIs(agy["agentscope"]["eager"], True)
            self.helper(home, "claude_mcp")
            claude = json.loads((home / ".claude.json").read_text())["mcpServers"]
            self.assertEqual(claude["eventlog"]["env"]["EVENTLOG_HOST"], "claude_code")
            self.assertNotIn("agentscope", claude)  # Claude Code gets the bridge on its command line
            # A second run changes nothing.
            out = self.helper(home, "config", ".codex/config.toml", "600", "mcp=codex", stdin='model = "m"\n')
            self.assertIn("SAME", out)


if __name__ == "__main__":
    unittest.main()
