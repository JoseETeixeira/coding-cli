"""The stuck manager run of 2026-11-03: a stream that waits for a stopped CLI
process, and a session that runs with no CLI process at all."""
import asyncio
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from agentscope.message import DataBlock, HintBlock, TextBlock, UserMsg

from agentscope_hub import cli_models as cm
from agentscope_hub.watchdog import Journal, Monitor, Policy, Session, Watch
from agentscope_hub.watchdog_events import Events
from agentscope_hub.watchdog_resources import Resources

IMAGE = {"type": "data", "source": {"type": "base64", "media_type": "image/png", "data": "iVBORw0KGgo="}}


class StreamWaitTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="as-stuck-")
        self.addCleanup(self.temp.cleanup)
        for name in ("RUN_DIR", "STATE_DIR"):
            change = patch.object(cm, name, Path(self.temp.name) / name)
            change.start()
            self.addCleanup(change.stop)
        self.session = cm.ClaudeSession("stuck:manager")
        self.addAsyncCleanup(self.session.close)

    async def _worker_that_leaves_the_group(self, parent_exits: bool) -> int:
        marker = Path(self.temp.name) / "worker.pid"
        parent = "os._exit(0)" if parent_exits else "time.sleep(60)"
        script = (
            "import os, sys, time\n"
            "if os.fork() == 0:\n"
            "    os.setpgrp()\n"
            "    open(sys.argv[1], 'w').write(str(os.getpid()))\n"
            "    time.sleep(60)\n"
            f"else:\n"
            f"    {parent}\n"
        )
        await self.session._spawn(
            [sys.executable, "-c", script, str(marker)], os.getcwd(), dict(os.environ))
        for _ in range(100):
            if marker.exists():
                break
            await asyncio.sleep(0.05)
        else:
            self.fail("the worker did not start")
        return int(marker.read_text())

    def _assert_gone(self, pid: int) -> None:
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

    async def test_stop_kills_a_worker_that_left_the_process_group(self):
        worker = await self._worker_that_leaves_the_group(parent_exits=False)
        try:
            os.kill(worker, 0)
            await self.session.stop_process(grace=0.2)
            self._assert_gone(worker)
            self.assertIsNone(self.session.proc)
        finally:
            try:
                os.kill(worker, 9)
            except ProcessLookupError:
                pass

    async def test_stop_kills_the_worker_after_the_parent_already_exited(self):
        worker = await self._worker_that_leaves_the_group(parent_exits=True)
        try:
            for _ in range(100):
                if self.session.proc is not None and self.session.proc.returncode is not None:
                    break
                await asyncio.sleep(0.05)
            os.kill(worker, 0)
            await self.session.stop_process(grace=0.2)
            self._assert_gone(worker)
        finally:
            try:
                os.kill(worker, 9)
            except ProcessLookupError:
                pass

    async def test_a_stop_during_the_wait_ends_the_wait(self):
        await self.session._spawn([sys.executable, "-c", "import time; time.sleep(60)"], os.getcwd(), dict(os.environ))
        gen = self.session.generation
        waiting = asyncio.create_task(self.session._next(gen))
        await asyncio.sleep(.2)
        self.assertFalse(waiting.done())
        await self.session.stop_process(grace=1)
        kind, _code = await asyncio.wait_for(waiting, 10)
        self.assertEqual(kind, "eof")

    async def test_events_of_a_newer_process_do_not_reach_an_older_stream(self):
        await self.session.inbox.put(("event", 7, {"type": "result"}))
        await self.session.inbox.put(("eof", 5, 0))
        self.assertEqual(await asyncio.wait_for(self.session._next(5), 1), ("eof", 0))

    def test_an_owner_steer_reaches_the_cli_as_the_owner_words_with_its_image(self):
        hint = HintBlock(hint=[TextBlock(text="use the darker colours"), DataBlock.model_validate(IMAGE)],
                         source=json.dumps({"label": "owner", "sublabel": "owner"}))
        team = HintBlock(hint="round 2 done", source=json.dumps({"label": "team", "sublabel": "grunt"}))
        turn = cm.TurnInput()
        msg = UserMsg(name="owner", content="start")
        cm.render_items([(msg, [hint]), (msg, [team])], turn)
        self.assertIn('<owner-message sent-during-your-turn="true">\nuse the darker colours\n</owner-message>',
                      turn.text)
        self.assertIn('<agentscope-notice from="team / grunt">', turn.text)
        self.assertEqual(turn.images, [("image/png", "iVBORw0KGgo=")])
        self.assertEqual(len(hint.hint), 2)  # the block in the agent context keeps its image


def stuck_events():
    now = time.monotonic()
    events = Events(connected=True, frame=now)
    events.feed({"type": "REPLY_START", "reply_id": "reply"})
    events.feed({"type": "MODEL_CALL_START", "reply_id": "reply"})
    events.reply_progress = now - 1000
    return events


class OrphanPolicyTests(unittest.TestCase):
    def setUp(self):
        self.policy = Policy(timeout_seconds=60, sample_seconds=15)
        self.watch = Watch(Session("session", "agent", "owner"), events=stuck_events(),
                           quiet=time.monotonic() - 90)

    def test_a_model_call_with_no_process_times_out(self):
        self.assertTrue(self.watch.observe_orphan("running", self.policy, time.monotonic()))

    def test_member_notices_of_a_leader_do_not_count_as_progress(self):
        self.watch.events.feed({"type": "CUSTOM", "name": "subagent_user_confirm_result",
                                "value": {"worker_session_id": "member"}})
        self.assertTrue(self.watch.observe_orphan("running", self.policy, time.monotonic()))

    def test_progress_of_the_reply_resets_the_interval(self):
        self.watch.events.feed({"type": "TEXT_BLOCK_DELTA", "reply_id": "reply"})
        self.assertFalse(self.watch.observe_orphan("running", self.policy, time.monotonic()))

    def test_tools_waits_and_ended_replies_are_not_stuck(self):
        events = self.watch.events
        events.feed({"type": "MODEL_CALL_END", "reply_id": "reply"})
        events.reply_progress = time.monotonic() - 1000
        self.assertFalse(self.watch.observe_orphan("running", self.policy, time.monotonic()))
        self.assertEqual(self.watch.reason, "not_in_model_call")
        events.in_model = True
        events.waiting.add("ask")
        self.assertFalse(self.watch.observe_orphan("running", self.policy, time.monotonic()))
        self.assertEqual(self.watch.reason, "explicit_wait")
        self.assertFalse(self.watch.observe_orphan("idle", self.policy, time.monotonic()))


class OrphanRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.journal = Journal(Path(self.temp.name) / "journal.json")
        self.api = AsyncMock()
        self.api.status.return_value = "running"
        self.api.latest_user.return_value = "user-message"
        self.watch = Watch(Session("session", "agent", "owner"), events=stuck_events(),
                           quiet=time.monotonic() - 1000)
        self.monitor = Monitor(self.api, Resources(), self.journal,
                               Policy(timeout_seconds=60, stop_grace_seconds=5))
        self.monitor.sample = AsyncMock(return_value={})
        self.monitor.watches["session"] = self.watch
        self.monitor.scanned = time.monotonic()

    async def test_the_cancelled_call_lets_the_run_continue(self):
        async def interrupted(*args):
            # The run treats the cancel as a failed call and goes on.
            self.watch.events.feed({"type": "HINT_BLOCK", "reply_id": "reply"})
            self.watch.events.feed({"type": "MODEL_CALL_START", "reply_id": "reply"})
        self.api.interrupt.side_effect = interrupted
        with patch("agentscope_hub.watchdog.sessions", return_value={"session": self.watch.session}):
            await self.monitor.tick(Path(self.temp.name) / "db")
        self.api.interrupt.assert_awaited_once()
        self.api.resume.assert_not_awaited()
        self.assertEqual(self.journal.records[-1]["stage"], "continued")
        self.assertEqual(self.journal.records[-1]["kind"], "orphan_model_call")

    async def test_an_interrupted_reply_is_resumed(self):
        async def interrupted(*args):
            self.api.status.return_value = "idle"
            self.watch.events.feed({"type": "REPLY_END", "reply_id": "reply", "finished_reason": "interrupted"})
        self.api.interrupt.side_effect = interrupted
        await self.monitor.recover_orphan(self.watch)
        self.assertEqual(self.journal.records[-1]["stage"], "resumed")
        self.api.resume.assert_awaited_once()

    async def test_a_returned_process_or_a_finished_session_is_left_alone(self):
        self.monitor.sample = AsyncMock(return_value={"session": object()})
        await self.monitor.recover_orphan(self.watch)
        self.assertEqual(self.watch.reason, "process_returned")
        self.monitor.sample = AsyncMock(return_value={})
        self.api.status.return_value = "idle"
        with patch("agentscope_hub.watchdog.sessions", return_value={"session": self.watch.session}):
            await self.monitor.tick(Path(self.temp.name) / "db")
        self.assertNotIn("session", self.monitor.watches)
        self.api.interrupt.assert_not_awaited()

    async def test_the_scan_finds_a_running_session_with_no_process(self):
        self.monitor.watches.clear()
        self.monitor.scanned = 0
        with patch("agentscope_hub.watchdog.sessions", return_value={"session": self.watch.session}), \
                patch.object(Events, "listen", AsyncMock()):
            await self.monitor.tick(Path(self.temp.name) / "db")
        self.assertIn("session", self.monitor.watches)
        self.api.interrupt.assert_not_awaited()  # a new watch first waits the full interval


class NewTaskClearTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="as-clear-")
        self.addCleanup(self.temp.cleanup)
        change = patch.object(cm, "STATE_DIR", Path(self.temp.name))
        change.start()
        self.addCleanup(change.stop)
        self.session = cm.ClaudeSession("member:blender")
        self.addAsyncCleanup(self.session.close)
        self.session.data["native_id"] = "old-conversation"
        self.session.data["native_ids"] = {"claude-opus-5-5": "old-conversation"}
        self.session.data["native_model"] = "claude-opus-5-5"
        self.model = SimpleNamespace(binding={"session_id": "member-session"})
        self.task = cm.TurnInput(text='<team-message from="manager">\nFix the door.\n</team-message>')

    def _db(self) -> None:
        with sqlite3.connect(Path(self.temp.name) / "agentscope.db") as con:
            con.execute("create table sessions (id text, source text)")
            con.execute("insert into sessions values ('member-session', 'team')")
            con.execute("insert into sessions values ('leader-session', 'user')")

    async def test_a_new_team_task_clears_the_cli_conversation(self):
        self._db()
        cleared = await self.session._clear_new_member_task(self.model, self.task)
        self.assertTrue(cleared)
        self.assertIsNone(self.session.data.get("native_id"))
        self.assertNotIn("native_ids", self.session.data)
        self.assertNotIn("native_model", self.session.data)
        saved = json.loads(self.session.state_path.read_text())
        self.assertIsNone(saved.get("native_id"))

    async def test_the_leader_and_a_follow_up_keep_the_conversation(self):
        self._db()
        leader = SimpleNamespace(binding={"session_id": "leader-session"})
        self.assertFalse(await self.session._clear_new_member_task(leader, self.task))
        follow = cm.TurnInput(text="Result of AgentScope tool `read`.")
        self.assertFalse(await self.session._clear_new_member_task(self.model, follow))
        self.assertEqual(self.session.data["native_id"], "old-conversation")

    async def test_an_open_turn_keeps_the_conversation(self):
        self._db()
        self.session.pending = [object()]
        self.session.in_turn = True
        with patch.object(self.session, "alive", return_value=True):
            self.assertFalse(await self.session._clear_new_member_task(self.model, self.task))
        self.assertEqual(self.session.data["native_id"], "old-conversation")

    def test_only_a_minted_member_session_counts(self):
        self._db()
        self.assertTrue(cm.team_member_session("member-session"))
        self.assertFalse(cm.team_member_session("leader-session"))
        self.assertFalse(cm.team_member_session(""))


if __name__ == "__main__":
    unittest.main()
