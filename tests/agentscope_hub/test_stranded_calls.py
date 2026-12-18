"""The frame-budget manager hang of 2026-12-03.

A resumed ``claude -p`` first reports each background task of the old
process that did not finish, as its own turn with an empty ``result``. The
hub took that ``result`` as the end of its turn: the owner got an empty reply,
the hub showed the session idle, and the TeamSay calls of the real turn waited
with no reader. ``interrupt`` did not stop that CLI, and the watchdog did not
see it.

A fake ``claude`` (``fake_claude.py``) stands in for the CLI. Every path is a
temporary folder, so the live hub is not touched.

    ~/.local/share/agentscope/venv/bin/python -m unittest tests.agentscope_hub.test_stranded_calls -v
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

ROOT = Path(tempfile.mkdtemp(prefix="hub-stranded-test-"))
FAKE = Path(__file__).with_name("fake_claude.py")
(ROOT / "run").mkdir(mode=0o700)
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from agentscope.message import Msg, TextBlock  # noqa: E402

from agentscope_hub import claude_accounts as ca  # noqa: E402
from agentscope_hub import cli_models as cm  # noqa: E402
from agentscope_hub import session_policy  # noqa: E402
from agentscope_hub.cli_models import ClaudeCodeChatModel, ClaudeCodeCredential  # noqa: E402
from agentscope_hub.service import interrupt_target  # noqa: E402
from agentscope_hub.watchdog import API, Journal, Monitor, Policy, Session, Watch  # noqa: E402
from agentscope_hub.watchdog_events import Events  # noqa: E402
from agentscope_hub.watchdog_resources import Process, Resources, Sample  # noqa: E402

ISOLATION = ExitStack()


def setUpModule() -> None:
    env = {k: v for k, v in os.environ.items() if not k.startswith("FAKE_CLAUDE")
           and k not in ("ANTHROPIC_API_KEY", "AGENTSCOPE_SESSION")}
    env.update(FAKE_CLAUDE_LOG=str(ROOT / "fake.log"))
    ISOLATION.enter_context(patch.dict(os.environ, env, clear=True))
    for module, name, value in (
        (ca, "CONFIG_DIR", ROOT / "config"),
        (ca, "STATE_DIR", ROOT / "state"),
        (ca, "ACCOUNTS_FILE", ROOT / "config" / "claude-accounts.json"),
        (ca, "TOKENS_DIR", ROOT / "config" / "claude-accounts"),
        (ca, "STATE_FILE", ROOT / "state" / "claude-accounts-state.json"),
        (ca, "EXECUTABLE", str(FAKE)),
        (cm, "STATE_DIR", ROOT / "state"),
        (cm, "RUN_DIR", ROOT / "run"),
        (cm, "REGISTRY", cm.Registry()),
        (cm, "WAKE_SECONDS", 0.1),
    ):
        ISOLATION.enter_context(patch.object(module, name, value))


def tearDownModule() -> None:
    ISOLATION.close()
    shutil.rmtree(ROOT, ignore_errors=True)


def model_for(session: str) -> ClaudeCodeChatModel:
    model = ClaudeCodeChatModel(credential=ClaudeCodeCredential(executable=str(FAKE)), model="claude-opus-5-5")
    model.bind(session_id=session, agent_name="manager", workspace_dir=str(ROOT / "work"))
    return model


async def turn(model: ClaudeCodeChatModel, text: str) -> str:
    messages = [Msg(name="system", role="system", content=[TextBlock(text="You are a test.")]),
                Msg(name="user", role="user", content=[TextBlock(text=text)])]
    stream = await model(messages=messages)
    reply = ""
    async for chunk in stream:
        if chunk.is_last:
            continue
        for block in chunk.content:
            if isinstance(block, TextBlock):
                reply += block.text
    return reply


def cli_session(session_id: str) -> cm.CLISession:
    return next(s for s in cm.REGISTRY.sessions.values() if s.key.split(":", 1)[0] == session_id)


class ResumedTurnTests(unittest.IsolatedAsyncioTestCase):
    """The stale task turn of a resumed CLI does not end the hub turn."""

    async def asyncTearDown(self) -> None:
        os.environ.pop("FAKE_CLAUDE_STALE_TASK", None)
        for session in list(cm.REGISTRY.sessions.values()):
            await session.close()
        cm.REGISTRY.sessions.clear()

    async def test_the_cli_echoes_each_hub_message(self):
        model = model_for("echo")
        self.assertEqual(await turn(model, "one"), "hello from default")
        self.assertIn("--replay-user-messages", cli_session("echo").command(model, "sys", str(ROOT)))

    async def _resumed_reply(self, sid: str) -> str:
        model = model_for(sid)
        self.assertEqual(await turn(model, "one"), "hello from default")
        session = cli_session(sid)
        # The hub stops an idle CLI after 20 minutes. Its next turn resumes it,
        # and the old background task becomes a stale task turn.
        await session.stop_process(grace=1)
        os.environ["FAKE_CLAUDE_STALE_TASK"] = "1"
        return await turn(model, "two")

    async def test_a_stale_task_turn_on_resume_does_not_end_the_hub_turn(self):
        reply = await self._resumed_reply("stale")
        session = cli_session("stale")
        self.assertEqual(reply, "hello from default")
        self.assertFalse(session.in_turn)
        self.assertFalse(session.cli_busy)
        self.assertEqual((session.sent, session.echoed), (1, 1))

    async def test_the_old_rule_gave_the_empty_reply_of_2026_12_03(self):
        # Control: with every result taken as the end of the hub turn, the
        # reply is empty and the real turn runs on with no reader.
        with patch.object(cm.ClaudeSession, "owns_result", lambda self, event: True):
            reply = await self._resumed_reply("control")
        self.assertEqual(reply, "")

    def test_only_a_result_after_every_echo_belongs_to_the_hub(self):
        session = cm.ClaudeSession("unit:manager")
        session.sent = 1
        stale = {"type": "result", "num_turns": 0}
        session._note_event(stale)
        self.assertFalse(session.owns_result(stale))
        self.assertTrue(session.cli_busy)
        session._note_event({"type": "user", "isReplay": True})
        own = {"type": "result", "num_turns": 1}
        session._note_event(own)
        self.assertTrue(session.owns_result(own))
        self.assertFalse(session.cli_busy)
        # A later hub message: an old result still in the inbox is not its end.
        session.sent = 2
        self.assertFalse(session.owns_result(own))


class StrandedCallTests(unittest.IsolatedAsyncioTestCase):
    """A tool call that arrives with no open turn gets a turn, and the
    session policy shows it while it waits."""

    async def asyncSetUp(self) -> None:
        self.session = cm.ClaudeSession("strand:manager")
        await self.session._spawn([sys.executable, "-c", "import time; time.sleep(60)"], str(ROOT), dict(os.environ))
        await self.session.bridge.start()
        self.started: list[tuple[str, str]] = []

        async def starter(key: str, prompt: str) -> None:
            self.started.append((key, prompt))
        self.registry = patch.object(cm.REGISTRY, "resume_starter", starter)
        self.registry.start()
        cm.REGISTRY.sessions["claude:strand:manager"] = self.session

    async def asyncTearDown(self) -> None:
        self.registry.stop()
        cm.REGISTRY.sessions.pop("claude:strand:manager", None)
        await self.session.close()

    async def _call(self, name: str = "TeamSay") -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        reader, writer = await asyncio.open_unix_connection(str(self.session.bridge.path))
        writer.write((json.dumps({"op": "call", "id": 1, "name": name,
                                  "arguments": {"to": "render", "content": "go"}}) + "\n").encode())
        await writer.drain()
        for _ in range(100):
            if self.session.bridge.open_calls:
                break
            await asyncio.sleep(0.02)
        return reader, writer

    async def test_a_call_with_no_open_turn_queues_a_turn(self):
        reader, writer = await self._call()
        for _ in range(100):
            if self.started:
                break
            await asyncio.sleep(0.02)
        self.assertEqual(self.started, [("strand:manager", cm.STRANDED_CALLS_PROMPT)])
        self.assertGreater(self.session.stranded_seconds(), 0)
        row = session_policy.snapshot([self.session], cm.REGISTRY.runs)["sessions"][0]
        self.assertEqual(row["open_tool_calls"], 1)
        self.assertFalse(row["in_turn"])
        self.assertGreater(row["stranded_seconds"], 0)
        # The queued turn reads the call from the inbox first.
        kind, call = await asyncio.wait_for(self.session._next(), 1)
        self.assertEqual((kind, call.name), ("call", "TeamSay"))
        writer.close()

    async def test_a_call_in_an_open_turn_is_left_to_that_turn(self):
        self.session.in_turn = True
        reader, writer = await self._call()
        await asyncio.sleep(0.3)
        self.assertEqual(self.started, [])
        self.assertEqual(self.session.stranded_seconds(), 0)
        writer.close()

    async def test_interrupt_stops_a_cli_that_no_reply_owns(self):
        reader, writer = await self._call()
        self.assertTrue(self.session.busy())
        stopped = await cm.REGISTRY.interrupt_cli("strand", wait=0.1)
        self.assertEqual(stopped, ["claude:strand:manager"])
        self.assertFalse(self.session.alive())
        answer = json.loads(await asyncio.wait_for(reader.readline(), 2))
        self.assertTrue(answer["isError"])
        self.assertIn("interrupted", answer["content"][0]["text"])
        writer.close()

    async def test_interrupt_leaves_an_idle_cli(self):
        self.assertFalse(self.session.busy())
        self.assertEqual(await cm.REGISTRY.interrupt_cli("strand", wait=0.1), [])
        self.assertTrue(self.session.alive())

    def test_the_hub_acts_only_on_an_accepted_interrupt(self):
        self.assertEqual(interrupt_target("POST", "/api/sessions/abc/interrupt", 202), "abc")
        self.assertEqual(interrupt_target("POST", "/sessions/abc/interrupt", 202), "abc")
        self.assertEqual(interrupt_target("POST", "/api/sessions/abc/interrupt", 404), "")
        self.assertEqual(interrupt_target("GET", "/api/sessions/abc/interrupt", 202), "")
        self.assertEqual(interrupt_target("POST", "/api/sessions/abc/status", 202), "")


def a_sample() -> Sample:
    proc = Process(123, 10, 1, 0, 0, "session")
    return Sample({proc.identity: proc}, gpu="idle")


class WatchdogStrandedTests(unittest.IsolatedAsyncioTestCase):
    """The watchdog finds "hub idle, CLI alive and waiting" and recovers it."""

    async def asyncSetUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="hub-stranded-watchdog-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.database = self.root / "agentscope.db"
        with sqlite3.connect(self.database) as connection:
            connection.execute("CREATE TABLE sessions (id TEXT, agent_id TEXT, user_id TEXT)")
            connection.execute("INSERT INTO sessions VALUES ('session', 'agent', 'owner')")
        self.api = AsyncMock()
        self.api.status.return_value = "idle"
        self.api.latest_user.return_value = "user-message"
        self.api.waiting_for_slot.return_value = set()
        self.api.stranded.return_value = {"session": 300.0}
        resources = Resources()
        resources.same = lambda p: False
        resources.gone = lambda p: True
        self.monitor = Monitor(self.api, resources, Journal(self.root / "journal.json"),
                               Policy(stop_grace_seconds=.01))
        self.monitor.scanned = time.monotonic()
        self.monitor.sample = AsyncMock(return_value={"session": a_sample()})
        now = time.monotonic()
        self.monitor.watches["session"] = Watch(Session("session", "agent", "owner"),
                                                events=Events(connected=True, frame=now), sampled=now - 15)

    async def test_an_idle_session_with_a_stranded_cli_is_stopped_and_resumed(self):
        report = await self.monitor.tick(self.database)
        self.api.interrupt.assert_awaited_once()
        self.api.resume.assert_awaited_once()
        self.assertEqual(self.api.resume.await_args.kwargs, {"stranded": True})
        record = self.monitor.journal.records[-1]
        self.assertEqual((record["stage"], record["kind"]), ("resumed", "stranded_cli"))
        self.assertEqual(report[0]["status"], "resumed")

    async def test_a_short_wait_is_left_to_the_hub_wake(self):
        self.api.stranded.return_value = {"session": 5.0}
        await self.monitor.tick(self.database)
        self.api.interrupt.assert_not_awaited()

    async def test_a_running_session_is_not_a_stranded_one(self):
        self.api.status.return_value = "running"
        await self.monitor.tick(self.database)
        self.api.resume.assert_not_awaited()

    async def test_owner_input_after_the_stop_is_not_resumed(self):
        self.api.latest_user.side_effect = ["user-message", "new-owner-message"]
        await self.monitor.tick(self.database)
        self.api.interrupt.assert_awaited_once()
        self.api.resume.assert_not_awaited()
        self.assertEqual(self.monitor.journal.records[-1]["reason"], "owner_input")

    async def test_the_api_reads_stranded_rows_from_the_session_policy(self):
        def handler(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.url.path, "/api/session-policy")
            return httpx.Response(200, json={"sessions": [
                {"session_id": "a", "in_turn": False, "stranded_seconds": 130.5},
                {"session_id": "b", "in_turn": True, "stranded_seconds": 0},
                {"session_id": "c", "in_turn": False}], "queued": []})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://hub") as client:
            self.assertEqual(await API(client).stranded(), {"a": 130.5})


if __name__ == "__main__":
    unittest.main()
