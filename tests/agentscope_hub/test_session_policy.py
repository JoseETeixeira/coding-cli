"""Fresh tasks, the 14 hour stop and the cap of 12 running sessions."""
import unittest

from agentscope_hub import session_policy


class PolicyTests(unittest.TestCase):
    def test_a_new_ask_starts_fresh_and_continue_keeps_the_session(self):
        self.assertTrue(session_policy.fresh_ask(
            new_session=False, continue_session=False, has_session=True))
        self.assertFalse(session_policy.fresh_ask(
            new_session=False, continue_session=True, has_session=True))
        self.assertTrue(session_policy.fresh_ask(
            new_session=True, continue_session=True, has_session=True))
        self.assertTrue(session_policy.fresh_ask(
            new_session=False, continue_session=True, has_session=False))

    def test_terminal_ask_is_one_task_and_chat_continues(self):
        self.assertTrue(session_policy.fresh_terminal(
            command="ask", force_new=False, continue_session=False, has_session=True))
        self.assertFalse(session_policy.fresh_terminal(
            command="ask", force_new=False, continue_session=True, has_session=True))
        self.assertFalse(session_policy.fresh_terminal(
            command="chat", force_new=False, continue_session=False, has_session=True))
        self.assertTrue(session_policy.fresh_terminal(
            command="chat", force_new=True, continue_session=False, has_session=True))

    def test_fourteen_hours_is_too_old_and_the_cap_is_fourteen(self):
        self.assertEqual(session_policy.MAX_RUN_SECONDS, 50400)
        self.assertEqual(session_policy.MAX_RUNNING, 14)
        self.assertFalse(session_policy.too_old(0, 8 * 3600))
        self.assertFalse(session_policy.too_old(0, 50399))
        self.assertTrue(session_policy.too_old(0, 50400))
        self.assertFalse(session_policy.too_old(0, session_policy.MAX_RUN_SECONDS - 1))
        self.assertTrue(session_policy.too_old(0, session_policy.MAX_RUN_SECONDS))
        self.assertFalse(session_policy.too_old(None, 10**9))


class ResumeTests(unittest.TestCase):
    def test_the_note_records_the_task_and_the_prompt_names_the_note(self):
        note = session_policy.resume_document(
            when="2026-11-05 23:00:00", key="s1:manager", backend="claude",
            native_id="native-1", workdir="/tmp/work", prompt="finish the door",
            pending=["Edit"])
        self.assertIn("finish the door", note)
        self.assertIn("native-1", note)
        self.assertIn("/tmp/work", note)
        self.assertIn("Edit", note)
        self.assertIn("s1:manager", note)
        prompt = session_policy.resume_prompt("/tmp/resume.md")
        self.assertIn("/tmp/resume.md", prompt)
        self.assertIn("same task", prompt)


class ResumeFormatTests(unittest.TestCase):
    def test_new_text_says_14_hours_and_the_old_8_hour_prompt_is_still_known(self):
        self.assertTrue(session_policy.resume_prompt("/x").startswith("This session ran for 14 hours"))
        self.assertTrue(session_policy.AGED_RESUME.startswith("This session ran for 14 hours"))
        self.assertIn("stopped after 14 hours", session_policy.resume_document(
            when="w", key="k", backend="b", native_id="", workdir="", prompt="p", pending=[]))
        source = (__import__("pathlib").Path(__file__).parents[2]
                  / "agentscope_hub" / "cli_models.py").read_text()
        # A resume prompt saved by the old hub must not become the last prompt.
        self.assertIn('"This session ran for 8 hours"', source)
        self.assertIn('"This session ran for 14 hours"', source)


class QueueTests(unittest.IsolatedAsyncioTestCase):
    async def test_waiters_start_in_prompt_order_when_a_slot_frees(self):
        import asyncio

        queue = session_policy.RunQueue(limit=1)
        await queue.acquire("first", "s1:leader")
        order = []

        async def wait(prompt: str, key: str) -> None:
            await queue.acquire(prompt, key)
            order.append(prompt)

        later = asyncio.create_task(wait("second", "s2:worker"))
        last = asyncio.create_task(wait("third", "s3:worker"))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        self.assertEqual([row["prompt"] for row in queue.waiting()], ["second", "third"])
        await queue.release()
        await later
        self.assertEqual(order, ["second"])
        await queue.release()
        await last
        self.assertEqual(order, ["second", "third"])
        await queue.release()
        self.assertEqual(queue.active, 0)
        self.assertEqual(queue.waiting(), [])

    async def test_a_cancelled_waiter_is_skipped(self):
        import asyncio

        queue = session_policy.RunQueue(limit=1)
        await queue.acquire("first", "s1:leader")
        cancelled = asyncio.create_task(queue.acquire("skip", "s2:worker"))
        await asyncio.sleep(0)
        kept = asyncio.create_task(queue.acquire("keep", "s3:worker"))
        await asyncio.sleep(0)
        cancelled.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await cancelled
        self.assertEqual([row["prompt"] for row in queue.waiting()], ["keep"])
        await queue.release()
        await kept
        self.assertEqual(queue.active, 1)
        await queue.release()
        self.assertEqual(queue.active, 0)


class AgeStopTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import os
        import tempfile
        from pathlib import Path
        from unittest.mock import AsyncMock, patch

        from agentscope_hub import cli_models as cm

        self.cm = cm
        self.temp = tempfile.TemporaryDirectory(prefix="as-age-")
        self.addCleanup(self.temp.cleanup)
        for name in ("RUN_DIR", "STATE_DIR"):
            change = patch.object(cm, name, Path(self.temp.name) / name)
            change.start()
            self.addCleanup(change.stop)
        os.makedirs(self.temp.name, exist_ok=True)
        self.session = cm.ClaudeSession("s1:manager")
        self.session.proc = type("Live", (), {"returncode": None, "pid": 0})()
        self.session.proc_started = 0
        self.session.last_prompt = "finish the door"
        self.session.workdir = "/tmp/work"
        self.session.pending = [type("Call", (), {"name": "Edit"})()]
        self.session.interrupt = AsyncMock()
        self.session.stop_process = AsyncMock()
        self.seen: list[tuple[str, str]] = []

        async def starter(key: str, prompt: str) -> None:
            self.seen.append((key, prompt))

        self.registry = cm.Registry()
        self.registry.sessions["claude:s1:manager"] = self.session
        self.registry.resume_starter = starter
        self.addAsyncCleanup(self.session.close)

    async def test_a_live_turn_writes_a_note_and_enters_the_queue(self):
        self.session.in_turn = True
        await self.registry.make_room()
        await self._done()
        note = (self.session.files_dir / "resume.md").read_text()
        self.assertIn("finish the door", note)
        self.assertIn("Edit", note)
        self.assertEqual(len(self.seen), 1)
        self.assertEqual(self.seen[0][0], "s1:manager")
        self.assertIn(str(self.session.files_dir / "resume.md"), self.seen[0][1])
        self.assertEqual(self.session.stop_reason, session_policy.AGED_RESUME)
        self.session.interrupt.assert_awaited()
        await self.registry.make_room()
        await self._done()
        self.assertEqual(len(self.seen), 1)

    async def test_an_idle_process_stops_without_a_note(self):
        self.session.in_turn = False
        await self.registry.make_room()
        await self._done()
        self.assertEqual(self.seen, [])
        self.assertFalse((self.session.files_dir / "resume.md").exists())
        self.assertEqual(self.session.stop_reason, session_policy.AGED)
        self.session.stop_process.assert_awaited()
        self.session.interrupt.assert_not_awaited()

    async def _done(self) -> None:
        import asyncio

        if self.registry.resume_tasks:
            await asyncio.wait(self.registry.resume_tasks)


class SlotCleanupTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from agentscope_hub import cli_models as cm

        self.cm = cm
        self.temp = tempfile.TemporaryDirectory(prefix="as-slots-")
        self.addCleanup(self.temp.cleanup)
        for name in ("RUN_DIR", "STATE_DIR"):
            change = patch.object(cm, name, Path(self.temp.name) / name)
            change.start()
            self.addCleanup(change.stop)
        # The live Codex state (a held plan or API step) must not refuse these turns.
        change = patch.object(cm.codex_api, "STATE_FILE", Path(self.temp.name) / "codex-api-state.json")
        change.start()
        self.addCleanup(change.stop)
        self.registry = cm.Registry()
        self.registry.runs = session_policy.RunQueue(limit=1)
        change = patch.object(cm, "REGISTRY", self.registry)
        change.start()
        self.addCleanup(change.stop)

    async def test_cancelled_stream_hands_slot_to_next_turn_on_every_backend(self):
        import asyncio
        from unittest.mock import AsyncMock

        for cls in (self.cm.ClaudeSession, self.cm.CodexSession,
                    self.cm.GrokSession, self.cm.AgySession):
            with self.subTest(backend=cls.backend):
                self.registry.runs = session_policy.RunQueue(limit=1)
                session = cls("s1:agent")
                session.stop_process = AsyncMock()
                session.in_turn = session._holds_run = True
                await self.registry.runs.acquire("first", session.key)
                entered = asyncio.Event()

                async def next_event(gen):
                    entered.set()
                    await asyncio.Event().wait()

                session._next = next_event
                stream = session._finish_run(session.stream(None))
                active = asyncio.create_task(anext(stream))
                await asyncio.wait_for(entered.wait(), 1)
                waiter = asyncio.create_task(self.registry.runs.acquire("next", "s2:worker"))
                await asyncio.sleep(0)
                active.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await active
                await asyncio.wait_for(waiter, 1)
                self.assertFalse(session.in_turn)
                self.assertFalse(session._holds_run)
                self.assertEqual(self.registry.runs.active, 1)
                await session.interrupt()
                await stream.aclose()
                self.assertEqual(self.registry.runs.active, 1)
                await self.registry.runs.release()
                await session.close()

    async def test_tool_call_keeps_slot_until_explicit_interrupt(self):
        import asyncio
        from unittest.mock import AsyncMock

        session = self.cm.CodexSession("s1:agent")
        session.stop_process = AsyncMock()
        session.in_turn = session._holds_run = True
        await self.registry.runs.acquire("first", session.key)

        async def tool_call():
            yield "tool call"

        self.assertEqual([x async for x in session._finish_run(tool_call())], ["tool call"])
        self.assertEqual(self.registry.runs.active, 1)
        waiter = asyncio.create_task(self.registry.runs.acquire("next", "s2:worker"))
        await asyncio.sleep(0)
        await session.interrupt()
        await asyncio.wait_for(waiter, 1)
        await session.close()
        self.assertEqual(self.registry.runs.active, 1)
        await self.registry.runs.release()

    async def test_concurrent_stops_wait_for_process_exit_before_handoff(self):
        import asyncio
        from types import SimpleNamespace
        from unittest.mock import patch

        session = self.cm.CodexSession("s1:agent")
        session.in_turn = session._holds_run = True
        await self.registry.runs.acquire("first", session.key)
        entered = asyncio.Event()

        # Delay the reaping event. There is no real process to signal.
        proc = SimpleNamespace(pid=2**31, returncode=None)
        session.proc = proc
        waiter = asyncio.create_task(self.registry.runs.acquire("next", "s2:worker"))

        def targets(_proc):
            entered.set()
            return {}

        with patch.object(session, "_stop_targets", side_effect=targets):
            first = asyncio.create_task(session.interrupt())
            await asyncio.wait_for(entered.wait(), 1)
            second = asyncio.create_task(session.interrupt())
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            self.assertFalse(first.done())
            self.assertFalse(second.done())
            self.assertFalse(waiter.done())
            self.assertIs(session.proc, proc)
            proc.returncode = 0
            await asyncio.wait_for(asyncio.gather(first, second, waiter), 1)
        self.assertFalse(session._holds_run)
        self.assertEqual(self.registry.runs.active, 1)
        await session.close()
        self.assertEqual(self.registry.runs.active, 1)
        await self.registry.runs.release()

    async def test_refusal_reaps_the_cli_even_when_another_writer_holds_stdout(self):
        import asyncio
        import os
        import sys

        session = self.cm.ClaudeSession("s1:agent")
        await self.registry.runs.acquire("first", session.key)
        session.in_turn = session._holds_run = True
        await session._spawn([sys.executable, "-c", "import time; time.sleep(30)"], self.temp.name, os.environ)
        self.addAsyncCleanup(session.close)
        proc = session.proc
        generation = session.generation
        writer = os.open(f"/proc/{proc.pid}/fd/1", os.O_WRONLY)
        self.addCleanup(os.close, writer)
        waiter = asyncio.create_task(self.registry.runs.acquire("next", "s2:worker"))

        async def refused():
            session.in_turn = False
            raise self.cm.CLIUnavailableError("account limit")
            yield

        with self.assertRaisesRegex(self.cm.CLIUnavailableError, "account limit"):
            await asyncio.wait_for(anext(session._finish_run(refused())), 1)
        self.assertIsNotNone(proc.returncode)
        self.assertIsNone(session.proc)
        self.assertEqual(await asyncio.wait_for(session._next(generation), 1), ("eof", proc.returncode))
        await asyncio.wait_for(waiter, 1)
        self.assertFalse(session._holds_run)
        await self.registry.runs.release()

    async def test_preflight_refusal_releases_a_previous_slot(self):
        import asyncio
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch

        from agentscope.message import UserMsg

        model = self.cm.CodexChatModel(credential=self.cm.CodexCredential(), model="gpt-6.2-astra")
        model.bind(session_id="s1", agent_name="agent", workspace_dir=self.temp.name)
        messages = [UserMsg(name="owner", content="same task")]
        session = self.registry.get(model.session_key(messages), self.cm.CodexSession)
        self.addAsyncCleanup(session.close)
        await self.registry.runs.acquire("previous turn", session.key)
        session.proc = SimpleNamespace(pid=2**31, returncode=1)
        session.in_turn = session._holds_run = session._stop_failed = True

        with patch.object(self.cm.codex_api, "route", return_value=None), \
                patch.object(self.cm.codex_api, "unavailable_message", return_value="account limit"):
            with self.assertRaisesRegex(self.cm.CLIUnavailableError, "account limit"):
                await model(messages, [], None)
        self.assertIsNone(session.proc)
        self.assertFalse(session.in_turn)
        self.assertFalse(session._holds_run)
        self.assertEqual(self.registry.runs.active, 0)
        self.assertNotIn(messages[0].id, session.data["seen"])

        async def reply(_model):
            session.in_turn = False
            yield self.cm.ChatResponse(content=[], is_last=False)

        session.start_turn = AsyncMock()
        session.stream = reply
        with patch.object(self.cm.codex_api, "route", return_value="plan"):
            response = await asyncio.wait_for(model(messages, [], None), 1)
            self.assertEqual(len([chunk async for chunk in response]), 1)
        self.assertIn("same task", session.start_turn.await_args.args[1].text)
        self.assertEqual(self.registry.runs.active, 0)

    async def test_provider_change_releases_the_previous_provider_slot(self):
        import asyncio
        import os
        import sys

        runs = session_policy.RunQueue(limit=2)
        self.registry.runs = runs
        old = self.registry.get("s1:agent", self.cm.ClaudeSession)
        new = self.registry.get(old.key, self.cm.CodexSession)
        command = [sys.executable, "-c", "import time; time.sleep(30)"]
        self.addAsyncCleanup(old.close)
        self.addAsyncCleanup(new.close)
        await runs.acquire("previous turn", old.key)
        old.in_turn = old._holds_run = True
        await old._spawn(command, self.temp.name, os.environ)
        proc = old.proc
        old._stop_failed = True
        await runs.acquire("fallback turn", new.key)
        new._holds_run = True

        await asyncio.wait_for(new._spawn(command, self.temp.name, os.environ), 2)
        self.assertIsNotNone(proc.returncode)
        self.assertIsNone(old.proc)
        self.assertFalse(old.in_turn)
        self.assertFalse(old._holds_run)
        self.assertEqual(runs.active, 1)
        self.assertTrue(new.alive())

    async def test_next_turn_retries_a_failed_stop_after_the_process_exits(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch

        session = self.cm.CodexSession("s1:agent")
        session.proc = SimpleNamespace(pid=2**31, returncode=None)
        session.in_turn = session._holds_run = True
        await self.registry.runs.acquire("first", session.key)
        with patch.object(session, "_wait_until_gone", new=AsyncMock(return_value=False)):
            with self.assertRaisesRegex(RuntimeError, "run slot stays reserved"):
                await session.interrupt()
        self.assertEqual(self.registry.runs.active, 1)
        session.proc.returncode = 0

        async def stream(_model):
            session.in_turn = False
            yield "ok"

        session.start_turn = AsyncMock()
        session.stream = stream
        model = SimpleNamespace(cwd=lambda: self.temp.name)
        reply = await session.call(model, [], [], None)
        self.assertEqual([chunk async for chunk in reply], ["ok"])
        self.assertIsNone(session.proc)
        self.assertEqual(self.registry.runs.active, 0)
        await session.close()

    async def test_reaper_releases_a_failed_stop_only_after_its_child_exits(self):
        import asyncio
        from types import SimpleNamespace
        from unittest.mock import patch

        session = self.cm.CodexSession("s1:agent")
        self.registry.sessions[session.key] = session
        session.proc = SimpleNamespace(pid=2**31, returncode=0)
        await self.registry.runs.acquire("first", session.key)
        session._holds_run = True
        child = 2**31 + 1
        identity = (1, 2**31)
        session._stop_pids[child] = identity

        async def refused():
            session.in_turn = False
            session._stop_failed = True
            raise RuntimeError("could not stop")
            yield

        with self.assertRaisesRegex(RuntimeError, "could not stop"):
            await anext(session._finish_run(refused()))
        waiter = asyncio.create_task(self.registry.runs.acquire("next", "s2:worker"))
        with patch.object(self.cm, "_proc_identity", side_effect=lambda pid: identity if pid == child else None):
            await self.registry.make_room()
            self.assertTrue(session._holds_run)
            self.assertFalse(waiter.done())
        # The old child is gone. This PID now belongs to a different process.
        with patch.object(self.cm, "_proc_identity", side_effect=lambda pid: (2, 3) if pid == child else None):
            await self.registry.make_room()
        await asyncio.wait_for(waiter, 1)
        self.assertFalse(session._holds_run)
        self.assertIsNone(session.proc)
        await self.registry.runs.release()

    async def test_second_cancellation_does_not_cancel_process_cleanup(self):
        import asyncio
        from unittest.mock import AsyncMock

        for cls in (self.cm.ClaudeSession, self.cm.CodexSession,
                    self.cm.GrokSession, self.cm.AgySession):
            with self.subTest(backend=cls.backend):
                self.registry.runs = session_policy.RunQueue(limit=1)
                session = cls("s1:agent")
                session.in_turn = session._holds_run = True
                await self.registry.runs.acquire("first", session.key)
                entered, stopping, exited = asyncio.Event(), asyncio.Event(), asyncio.Event()

                async def next_event(gen):
                    entered.set()
                    await asyncio.Event().wait()

                async def stop():
                    stopping.set()
                    await exited.wait()

                session._next = next_event
                session.stop_process = AsyncMock(side_effect=stop)
                stream = session._finish_run(session.stream(None))
                active = asyncio.create_task(anext(stream))
                await asyncio.wait_for(entered.wait(), 1)
                active.cancel()
                await asyncio.wait_for(stopping.wait(), 1)
                active.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await active
                self.assertTrue(session._holds_run)
                self.assertFalse(session._interrupt_task.done())
                exited.set()
                await asyncio.wait_for(asyncio.shield(session._interrupt_task), 1)
                self.assertFalse(session._holds_run)
                self.assertFalse(session.in_turn)
                self.assertEqual(self.registry.runs.active, 0)
                await session.close()

    async def test_snapshot_uses_reserved_slots_even_without_a_live_process(self):
        await self.registry.runs.acquire("starting", "s1:agent")
        session = self.cm.CodexSession("s1:agent")
        snap = session_policy.snapshot([session], self.registry.runs)
        self.assertEqual(snap["running"], 1)
        self.assertEqual(snap["max_running"], 1)
        self.assertEqual(snap["sessions"], [])
        await self.registry.runs.release()
        await session.close()

    async def test_policy_route_reports_queue_occupancy_and_waiters(self):
        import asyncio
        from pathlib import Path
        from unittest.mock import patch
        import httpx
        from agentscope_hub import service

        await self.registry.runs.acquire("starting", "s1:agent")
        waiter = asyncio.create_task(self.registry.runs.acquire("next", "s2:worker"))
        await asyncio.sleep(0)
        try:
            with patch.object(service, "STATE_DIR", Path(self.temp.name)), \
                    patch.object(service, "REGISTRY", self.registry), \
                    patch.object(service.knowledge, "app_kwargs", return_value={}):
                app = service.build_api()
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                             base_url="http://fixture") as client:
                    response = await client.get("/session-policy")
            self.assertEqual(response.status_code, 200)
            data = response.json()
            self.assertEqual(data["running"], 1)
            self.assertEqual(data["max_running"], 1)
            self.assertEqual(data["sessions"], [])
            self.assertEqual(data["queued"], [dict(session_id="s2", agent="worker", prompt="next")])
        finally:
            waiter.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await waiter
            await self.registry.runs.release()

    async def test_startup_failure_releases_the_slot(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        session = self.cm.CodexSession("s1:agent")
        session.bridge.start = AsyncMock()
        session.start_turn = AsyncMock(side_effect=RuntimeError("spawn failed"))
        model = SimpleNamespace(cwd=lambda: self.temp.name)
        with self.assertRaisesRegex(RuntimeError, "spawn failed"):
            await session.call(model, [], [], None)
        self.assertFalse(session._holds_run)
        self.assertEqual(self.registry.runs.active, 0)
        await session.close()

    async def test_completed_turn_releases_slot_before_another_stop(self):
        session = self.cm.CodexSession("s1:agent")
        session.in_turn = session._holds_run = True
        await self.registry.runs.acquire("first", session.key)

        async def completed():
            session.in_turn = False
            yield "done"

        self.assertEqual([x async for x in session._finish_run(completed())], ["done"])
        self.assertEqual(self.registry.runs.active, 0)
        await self.registry.runs.acquire("next", "s2:worker")
        await session.close()
        self.assertEqual(self.registry.runs.active, 1)
        await self.registry.runs.release()

    async def test_cancelled_startup_stops_an_attached_process_before_release(self):
        import asyncio
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        session = self.cm.CodexSession("s1:agent")
        session.bridge.start = AsyncMock()
        entered = asyncio.Event()

        async def start(*args):
            session.proc = SimpleNamespace(returncode=None)
            entered.set()
            await asyncio.Event().wait()

        async def stop():
            self.assertEqual(self.registry.runs.active, 1)
            session.proc = None

        session.start_turn = start
        session.stop_process = AsyncMock(side_effect=stop)
        model = SimpleNamespace(cwd=lambda: self.temp.name)
        startup = asyncio.create_task(session.call(model, [], [], None))
        await asyncio.wait_for(entered.wait(), 1)
        startup.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await startup
        session.stop_process.assert_awaited_once()
        self.assertFalse(session.alive())
        self.assertFalse(session._holds_run)
        self.assertEqual(self.registry.runs.active, 0)

    async def test_service_cancels_chat_waiters_before_registry_close(self):
        import asyncio
        from contextlib import asynccontextmanager
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        from fastapi import FastAPI
        from agentscope_hub import service

        runs = self.registry.runs
        await runs.acquire("first", "s1:agent")
        started = []

        async def wait():
            await runs.acquire("next", "s2:worker")
            started.append("unexpected turn")

        @asynccontextmanager
        async def api_lifespan(_app):
            waiter = asyncio.create_task(wait())
            await asyncio.sleep(0)
            try:
                yield
            finally:
                waiter.cancel()
                await asyncio.gather(waiter, return_exceptions=True)

        api = FastAPI(lifespan=api_lifespan)

        async def close_active():
            await runs.release()
            await asyncio.sleep(0)

        self.registry.sessions = {
            "queued": SimpleNamespace(close=AsyncMock()),
            "active": SimpleNamespace(close=close_active),
        }
        with patch.object(service, "build_api", return_value=api), \
                patch.object(service, "STATE_DIR", Path(self.temp.name)), \
                patch.object(service, "REGISTRY", self.registry), \
                patch.object(service.knowledge, "refresh_loop", new=AsyncMock()), \
                patch.object(service.composer, "dispatch_loop", new=AsyncMock()), \
                patch.object(service.claude_accounts, "close_logins", new=AsyncMock()), \
                patch.object(service.claude_accounts, "migrate_legacy_key", return_value=None) as migrate:
            # The start moves the API key file; here it must not touch the real config.
            app = service.build_app()
            async with app.router.lifespan_context(app):
                self.assertEqual(len(runs.waiting()), 1)
            migrate.assert_called_once_with()
        self.assertEqual(started, [])
        self.assertEqual(runs.active, 0)

    async def test_cancellation_during_release_does_not_lose_the_slot(self):
        import asyncio

        session = self.cm.CodexSession("s1:agent")
        session._holds_run = True
        runs = self.registry.runs
        await runs.acquire("first", session.key)
        waiter = asyncio.create_task(runs.acquire("next", "s2:worker"))
        await asyncio.sleep(0)
        await runs._lock.acquire()
        release = asyncio.create_task(session._release_run())
        await asyncio.sleep(0)
        release.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await release
        runs._lock.release()
        await asyncio.wait_for(waiter, 1)
        self.assertEqual(runs.active, 1)
        await session.close()
        self.assertEqual(runs.active, 1)
        await runs.release()


if __name__ == "__main__":
    unittest.main()
