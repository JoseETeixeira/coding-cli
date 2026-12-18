"""TaskDone: the automatic /clear at the end of an owner task (2026-12-08).

Run: ~/.local/share/agentscope/venv/bin/python -m unittest tests.agentscope_hub.test_task_done -v
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from agentscope.message import Msg, TextBlock  # noqa: E402
from agentscope.model import ChatResponse  # noqa: E402

from agentscope_hub import cli_models  # noqa: E402
from agentscope_hub.cli_models import (  # noqa: E402
    CARRY_OVER_LIMIT, TASK_DONE, ClaudeSession, TurnInput, owner_clear,
)


class FakeModel:
    def __init__(self, session_id: str) -> None:
        self.binding = {"session_id": session_id}

    def cwd(self) -> str:
        return str(cli_models.STATE_DIR)


class FakeSession(ClaudeSession):
    """A Claude session with no process: each turn streams one text and ends."""

    backend = "claude"

    def __init__(self, key: str) -> None:
        super().__init__(key)
        self.started: list[tuple[str, bool]] = []
        self.reply = "Final report: done."
        self.task_done_args: dict | None = None  # the CLI calls TaskDone in the next turn

    async def start_turn(self, model, turn, system, starting) -> None:
        self.started.append((turn.text, starting))
        if starting:
            self.data["native_id"] = f"native-{len(self.started)}"

    async def stream(self, model):
        if self.task_done_args is not None:
            self.reply_of_call = self._task_done_call(self.task_done_args)
            self.task_done_args = None
        self.in_turn = False
        yield ChatResponse(content=[TextBlock(text=self.reply, id="t1")], is_last=False)


async def run_turn(session: FakeSession, model: FakeModel, text: str, index: int) -> list[str]:
    messages = [Msg(name="system", content=[TextBlock(text="You are a test agent.")], role="system"),
                Msg(name="user", content=[TextBlock(text=text)], role="user", id=f"m{index}")]
    out = []
    await session.lock.acquire()
    try:
        stream = await session.call(model, messages, None, None)
        async for chunk in stream:
            out += [b.text for b in chunk.content if isinstance(b, TextBlock)]
    finally:
        session.lock.release()
    return out


class TaskDoneTest(unittest.IsolatedAsyncioTestCase):
    """Each test has its own state folder, run folder and registry.

    The module constants are patched, not the environment: in the full suite
    another module imports cli_models first, and the live state folder
    (~/.local/share/agentscope) must stay untouched.
    """

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="agentscope-task-done-")
        root = Path(self.temp.name)
        self.patches = [patch.object(cli_models, "STATE_DIR", root / "state"),
                        patch.object(cli_models, "RUN_DIR", root / "run"),
                        patch.object(cli_models, "REGISTRY", cli_models.Registry())]
        for item in self.patches:
            item.start()

    def session(self, key: str) -> FakeSession:
        session = FakeSession(key)
        self.assertTrue(str(session.state_path).startswith(self.temp.name))
        cli_models.REGISTRY.sessions[f"{session.backend}:{key}"] = session
        return session

    def stored(self, session: FakeSession) -> dict:
        return json.loads(session.state_path.read_text())

    async def test_flag_then_turn_end_clears_and_keeps_carry_over(self) -> None:
        session = self.session("s1:manager")
        model = FakeModel("s1")
        await run_turn(session, model, "Do task A.", 1)
        self.assertEqual(session.data["native_id"], "native-1")
        self.assertTrue(session.owner_chat)
        self.assertIn(TASK_DONE, [tool["name"] for tool in session.bridge.tools])

        # The CLI calls TaskDone during the next turn; the turn then ends.
        session.task_done_args = {"summary": "Task A is complete. Changed a.py."}
        session.reply = "All done."
        await run_turn(session, model, "same task: finish A.", 2)
        self.assertFalse(session.reply_of_call["isError"])
        self.assertFalse(session.started[-1][1])  # the turn ran on the old session
        self.assertIsNone(session.data["native_id"])
        self.assertIsNone(session.task_done)
        self.assertEqual(self.stored(session)["carry_over"], "Task A is complete. Changed a.py.")

        # The owner follow-up starts a fresh session with the carry-over.
        await run_turn(session, model, "Also fix that.", 3)
        text, starting = session.started[-1]
        self.assertTrue(starting)
        self.assertIn("<previous-task-summary>", text)
        self.assertIn("Task A is complete. Changed a.py.", text)
        self.assertIn("Also fix that.", text)
        self.assertNotIn("Do task A.", text)
        self.assertNotIn("carry_over", self.stored(session))
        self.assertEqual(session.data["native_id"], "native-3")

    async def test_empty_summary_keeps_last_text_capped(self) -> None:
        session = self.session("s2:manager")
        model = FakeModel("s2")
        session.task_done_args = {}
        session.reply = "x" * (CARRY_OVER_LIMIT + 500)
        await run_turn(session, model, "Do task B.", 1)
        self.assertIsNone(session.data["native_id"])
        carry = self.stored(session)["carry_over"]
        self.assertEqual(len(carry), CARRY_OVER_LIMIT + 1)
        self.assertTrue(carry.startswith("…x"))

    async def test_no_flag_clears_nothing(self) -> None:
        session = self.session("s3:manager")
        model = FakeModel("s3")
        await run_turn(session, model, "Do task C.", 1)
        await run_turn(session, model, "Which file?", 2)
        self.assertEqual(session.data["native_id"], "native-1")
        self.assertFalse(session.started[-1][1])
        self.assertNotIn("carry_over", self.stored(session))

    async def test_owner_clear_still_works(self) -> None:
        self.assertTrue(owner_clear(TurnInput(text="/clear")))
        session = self.session("s4:manager")
        model = FakeModel("s4")
        await run_turn(session, model, "Do task D.", 1)
        session.data["carry_over"] = "old summary"
        out = await run_turn(session, model, "/clear", 2)
        self.assertEqual(out, [cli_models.CLEAR_REPLY])
        self.assertIsNone(session.data["native_id"])
        self.assertNotIn("carry_over", self.stored(session))
        self.assertEqual(len(session.started), 1)

    async def test_member_does_not_get_the_tool(self) -> None:
        original = cli_models.team_member_session
        cli_models.team_member_session = lambda session_id: True
        try:
            session = self.session("s5:coder")
            await run_turn(session, FakeModel("s5"), "Do task E.", 1)
            self.assertFalse(session.owner_chat)
            self.assertNotIn(TASK_DONE, [tool["name"] for tool in session.bridge.tools])
            self.assertTrue(session._task_done_call({"summary": "x"})["isError"])
            self.assertIsNone(session.task_done)
        finally:
            cli_models.team_member_session = original

    async def test_bridge_answers_task_done_locally(self) -> None:
        """The bridge.py path of every backend: no ReAct turn, no inbox item."""
        import asyncio
        session = self.session("s6:manager")
        session.owner_chat = True
        await session.bridge.start()
        reader, writer = await asyncio.open_unix_connection(str(session.bridge.path))
        writer.write((json.dumps({"op": "call", "id": 7, "name": TASK_DONE,
                                  "arguments": {"summary": "S6 done."}}) + "\n").encode())
        await writer.drain()
        reply = json.loads(await asyncio.wait_for(reader.readline(), 5))
        writer.close()
        self.assertEqual(reply["id"], 7)
        self.assertFalse(reply["isError"])
        self.assertEqual(session.task_done, "S6 done.")
        self.assertTrue(session.inbox.empty())
        self.assertEqual(session.bridge.unanswered(), [])

    async def asyncTearDown(self) -> None:
        registry = cli_models.REGISTRY
        for session in list(registry.sessions.values()):
            await session.bridge.close()
        registry.sessions.clear()
        if registry.reaper is not None:
            registry.reaper.cancel()
            registry.reaper = None

    def tearDown(self) -> None:
        for item in reversed(self.patches):
            item.stop()
        self.temp.cleanup()


if __name__ == "__main__":
    unittest.main()
