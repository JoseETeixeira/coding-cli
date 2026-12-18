"""Check fallback and resume through AgentScope and the native CLI parser."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from agentscope.agent import Agent
from agentscope.message import Msg, TextBlock
from agentscope_hub import cli_models as cm, claude_accounts as ca, codex_api
from agentscope_hub.codex_compat import normalize

REAL_CODEX = shutil.which("codex")
HERE = Path(__file__).parent


@unittest.skipUnless(REAL_CODEX, "The native Codex parser is not installed")
class CodexFallbackTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="hub-codex-test-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.work = self.root / "project"
        self.extra = self.root / 'workspace with spaces'
        self.work.mkdir()
        self.extra.mkdir()
        for module, attr, value in (
            (cm, "STATE_DIR", self.root / "state"),
            (cm, "RUN_DIR", self.root / "run"),
            (cm, "REGISTRY", cm.Registry()),
            (ca, "ACCOUNTS_FILE", self.root / "accounts.json"),
            (ca, "STATE_FILE", self.root / "accounts-state.json"),
            (ca, "TOKENS_DIR", self.root / "tokens"),
            (ca, "CONFIG_DIR", self.root / "config"),  # no real Anthropic API key file
            (codex_api, "STATE_FILE", self.root / "codex-api-state.json"),
            (codex_api, "HOME", self.root / "codex-api-home"),
        ):
            mock = patch.object(module, attr, value)
            mock.start()
            self.addCleanup(mock.stop)
        env = patch.dict(os.environ, {
            "REAL_CODEX": REAL_CODEX, "FAKE_CODEX_LOG": str(self.root / "codex.log"),
            "FAKE_CLAUDE_LOG": str(self.root / "claude.log"),
            "FAKE_CLAUDE_LIMITED": "", "FAKE_CLAUDE_BADAUTH": "",
        })
        env.start()
        self.addCleanup(env.stop)
        self.model = cm.CodexChatModel(
            credential=cm.CodexCredential(executable=str(HERE / "fake_codex.py")),
            model="gpt-6-astra", parameters=cm.CLIChatModel.Parameters(effort="xhigh"))
        self.model.bind(session_id="test", agent_name="test", workspace_dir=str(self.extra),
                        directories=[str(self.work)])

    async def asyncTearDown(self):
        await cm.REGISTRY.close()

    def test_native_parser_accepts_new_and_resumed_commands(self):
        session = cm.CodexSession("parser")
        for native in (None, "00000000-0000-4000-8000-000000000001"):
            for read_only in (False, True):
                for images in ([], [str(self.root / "test image.png")]):
                    with self.subTest(native=native, read_only=read_only, images=images):
                        session.data["native_id"] = native
                        self.model.binding["read_only"] = read_only
                        cmd = session.command(self.model, images, str(self.work))
                        result = subprocess.run([REAL_CODEX, *cmd[1:], "--help"], capture_output=True, text=True)
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertIn(str(self.extra), cmd)
                        self.assertIn('approval_policy="never"', cmd)
                        sandbox = "read-only" if read_only else "danger-full-access"
                        self.assertIn(f'sandbox_mode="{sandbox}"', cmd)
                        self.assertEqual("--dangerously-bypass-approvals-and-sandbox" in cmd, not read_only)
                        if native:
                            self.assertLess(cmd.index("--add-dir"), cmd.index("resume"))
                            self.assertEqual(cmd[-2:], [native, "-"])

    def test_live_launcher_moves_only_parent_options(self):
        old = ["exec", "resume", "--json", "-c", "--add-dir", "--add-dir", str(self.extra),
               "--add-dir=/tmp/second", "--image=test.png", "thread", "--add-dir"]
        fixed = normalize(old)
        self.assertEqual(fixed, ["exec", "--add-dir", str(self.extra), "--add-dir=/tmp/second", "resume",
                                "--json", "-c", "--add-dir", "--image=test.png", "thread", "--add-dir"])
        self.assertEqual(normalize(fixed), fixed)
        new = ["exec", "--add-dir", str(self.extra), "--json", "-"]
        self.assertEqual(normalize(new), new)

    def test_live_launcher_accepts_the_old_resume_command(self):
        result = subprocess.run([str(Path(cm.__file__).with_name("codex_compat.py")), "exec", "resume",
                                 "--json", "--add-dir", str(self.extra), "--help"], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    async def test_claude_limits_and_auth_fall_back_then_resume(self):
        for refusal in ("FAKE_CLAUDE_LIMITED", "FAKE_CLAUDE_BADAUTH"):
            with self.subTest(refusal=refusal):
                ca.STATE_FILE.unlink(missing_ok=True)
                os.environ["FAKE_CLAUDE_LIMITED"] = ""
                os.environ["FAKE_CLAUDE_BADAUTH"] = ""
                os.environ[refusal] = "default"
                primary = cm.ClaudeCodeChatModel(
                    credential=cm.ClaudeCodeCredential(executable=str(HERE / "fake_claude.py")),
                    model="claude-opus-5-5")
                for model in (primary, self.model):
                    model.bind(session_id=refusal, agent_name="test", workspace_dir=str(self.extra),
                               directories=[str(self.work)])
                agent = SimpleNamespace(name="fallback-test", model=primary, _model_call_middlewares=[],
                                        model_config=SimpleNamespace(fallback_model=self.model, max_retries=0))
                messages = [Msg(name="system", content=[TextBlock(text="Fixture only")], role="system")]
                for text in ("first turn", "next turn"):
                    messages.append(Msg(name="user", content=[TextBlock(text=text)], role="user"))
                    stream = await Agent._call_model(agent, messages, [], None)
                    chunks = [chunk async for chunk in stream]
                    self.assertTrue(any(isinstance(b, TextBlock) and b.text == "codex accepted"
                                        for chunk in chunks for b in chunk.content))
                rows = [json.loads(s) for s in (self.root / "codex.log").read_text().splitlines()][-2:]
                self.assertNotIn("resume", rows[0]["args"])
                self.assertIn("resume", rows[1]["args"])
                self.assertIn("first turn", rows[0]["prompt"])
                self.assertIn("next turn", rows[1]["prompt"])
                self.assertNotIn("first turn", rows[1]["prompt"])
                os.environ[refusal] = ""
