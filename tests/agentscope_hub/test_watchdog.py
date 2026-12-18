"""Stall policy, process identity, recovery races, and a real process fixture."""
import asyncio
import json
import os
import signal
import sqlite3
import sys
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx
from aiohttp import web

from agentscope_hub import session_policy
from agentscope_hub.watchdog import API, Journal, Monitor, Policy, Session, Watch, atomic_json
from agentscope_hub.watchdog_events import Events
from agentscope_hub.watchdog_resources import Process, Resources, Sample, apply_gpu, parse_gpu


def sample(ticks=0, io=0, pid=123, start=10):
    proc = Process(pid, start, 1, ticks, io, 'session')
    return Sample({proc.identity: proc}, gpu='idle')


def active_events():
    now = time.monotonic()
    return Events(connected=True, progress=now - 1000, frame=now, reply='reply')


class PolicyTests(unittest.TestCase):
    def setUp(self):
        self.policy = Policy(timeout_seconds=60, sample_seconds=15)
        self.now = time.monotonic()
        self.watch = Watch(Session('session', 'agent', 'owner'), events=active_events(),
                           previous=sample(), sampled=self.now - 15, quiet=self.now - 90)

    def test_idle_resources_trigger_after_full_interval(self):
        self.assertTrue(self.watch.observe(sample(), 'running', self.policy, 100, self.now))

    def test_first_sample_never_triggers(self):
        self.watch.previous = None
        self.assertFalse(self.watch.observe(sample(), 'running', self.policy, 100, self.now))

    def test_idle_completed_and_permission_sessions_stay_stopped(self):
        for status in ('idle', 'awaiting_permission', 'awaiting_external_result'):
            with self.subTest(status=status):
                self.assertFalse(self.watch.observe(sample(), status, self.policy, 100, self.now))

    def test_cpu_io_gpu_and_cpu_child_protect(self):
        child = sample()
        proc = Process(222, 20, 123, 800, 0, 'session')
        child.processes[proc.identity] = proc
        for current in (sample(ticks=100), sample(io=1), replace(sample(), gpu='busy'), child):
            with self.subTest(current=current):
                self.watch.quiet = self.now - 90
                self.watch.previous = sample()
                self.watch.sampled = self.now - 15
                self.assertFalse(self.watch.observe(current, 'running', self.policy, 100, self.now))
                self.assertEqual(self.watch.reason, 'resource_progress')

    def test_output_resets_the_timer(self):
        self.watch.events.feed({'type': 'TEXT_BLOCK_DELTA', 'reply_id': 'reply', 'delta': 'progress'})
        self.assertFalse(self.watch.observe(sample(), 'running', self.policy, 100, self.now))

    def test_unknown_telemetry_disconnection_and_sample_gap_protect(self):
        for field in ('incomplete', 'gpu', 'connection', 'heartbeat', 'gap'):
            with self.subTest(field=field):
                self.setUp()
                current = sample()
                if field == 'incomplete': current.complete = False
                if field == 'gpu': current.gpu = 'unknown'
                if field == 'connection': self.watch.events.connected = False
                if field == 'heartbeat': self.watch.events.frame -= 50
                if field == 'gap': self.watch.sampled -= 100
                self.assertFalse(self.watch.observe(current, 'running', self.policy, 100, self.now))

    def test_wait_tools_and_permission_requests_protect(self):
        for name in ('AskUserQuestion', 'WaitForTask', 'mcp__team__wait_agent'):
            events = active_events()
            events.feed({'type': 'TOOL_CALL_START', 'reply_id': 'reply', 'tool_call_id': 'call',
                         'tool_call_name': name})
            self.assertTrue(events.protected)
            events.feed({'type': 'TOOL_RESULT_END', 'reply_id': 'reply', 'tool_call_id': 'call'})
            self.assertFalse(events.protected)
        for kind in ('REQUIRE_USER_CONFIRM', 'REQUIRE_EXTERNAL_EXECUTION'):
            events.feed({'type': kind, 'reply_id': 'reply'})
            self.assertTrue(events.protected)
        events.feed({'type': 'REPLY_END', 'reply_id': 'reply', 'finished_reason': 'interrupted'})
        self.assertFalse(events.protected)

    def test_projected_worker_permission_protects_leader(self):
        events = active_events()
        events.feed({'type': 'CUSTOM', 'name': 'subagent_require_user_confirm',
                     'value': {'worker_session_id': 'worker'}})
        self.assertTrue(events.protected)
        events.feed({'type': 'CUSTOM', 'name': 'subagent_user_confirm_result',
                     'value': {'worker_session_id': 'worker'}})
        self.assertFalse(events.protected)

    def test_disabled_and_ended_turns_never_trigger(self):
        self.assertFalse(self.watch.observe(sample(), 'running', replace(self.policy, enabled=False), 100, self.now))
        self.watch.events.ended = 'completed'
        self.assertFalse(self.watch.observe(sample(), 'running', self.policy, 100, self.now))

    def test_config_rejects_unsafe_values(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'config.json'
            for data in ({'timeout_seconds': 0}, {'cpu_percent': float('nan')},
                         {'enabled': 'false'}, {'max_recoveries_per_hour': 0},
                         {'timeout_seconds': 60, 'sample_seconds': 30}):
                atomic_json(path, data)
                with self.assertRaises(ValueError): Policy.read(path)
            atomic_json(path, {'timeout_seconds': 900})
            self.assertEqual(Policy.read(path).timeout_seconds, 900)


class ResourceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.resources = Resources(self.root)

    def process(self, pid, parent=1, session='session', start=10, service='agentscope-hub.service'):
        folder = self.root / str(pid)
        folder.mkdir(exist_ok=True)
        fields = ['0'] * 22
        fields[0], fields[1], fields[19] = 'S', str(parent), str(start)
        (folder / 'stat').write_text(f'{pid} (some name) ' + ' '.join(fields))
        (folder / 'cgroup').write_text(f'0::/user.slice/{service}\n')
        (folder / 'environ').write_bytes(f'AGENTSCOPE_SESSION={session}:agent\0'.encode() if session else b'')
        (folder / 'io').write_text('rchar: 0\nwchar: 0\nread_bytes: 0\nwrite_bytes: 0\n')
        return folder

    def test_scope_and_unmarked_child(self):
        self.process(123)
        self.process(124, parent=123, session='')
        self.process(900, service='unrelated.service')
        result = self.resources.scan()
        self.assertEqual(set(result), {'session'})
        self.assertEqual({p.pid for p in result['session'].processes.values()}, {123, 124})

    def test_unreadable_live_child_marks_resources_unknown(self):
        self.process(123)
        (self.process(124, parent=123) / 'stat').write_text('malformed')
        self.assertFalse(self.resources.scan()['session'].complete)

    def test_missing_io_is_unknown(self):
        (self.process(123) / 'io').unlink()
        self.assertFalse(self.resources.scan()['session'].complete)

    def test_pid_reuse_never_signals_replacement(self):
        self.process(123, start=20)
        old = Process(123, 10, 1, 0, 0, 'session')
        with patch('os.pidfd_open', return_value=99), patch('os.close'), patch('signal.pidfd_send_signal') as send:
            self.assertFalse(self.resources.signal(old, signal.SIGKILL))
            send.assert_not_called()
        self.assertTrue(self.resources.gone(old))

    def test_unreadable_process_is_not_proof_of_exit(self):
        (self.process(123) / 'stat').write_text('malformed')
        self.assertFalse(self.resources.gone(Process(123, 10, 1, 0, 0, 'session')))

    def test_gpu_only_owned_process_usage_counts(self):
        gpu = parse_gpu('# gpu pid type sm mem enc dec jpg ofa fb ccpm command\n'
                        '0 900 G 90 50 - - - - 500 0 desktop\n'
                        '0 123 C 0 0 - - - - 800 0 cli\n')
        current = {'session': sample()}
        apply_gpu(current, gpu)
        self.assertEqual(current['session'].gpu, 'idle')
        gpu[123] = 'busy'
        apply_gpu(current, gpu)
        self.assertEqual(current['session'].gpu, 'busy')
        apply_gpu(current, None)
        self.assertEqual(current['session'].gpu, 'unknown')

    def test_gpu_child_prevents_idle_classification(self):
        current = {'session': sample()}
        child = Process(456, 30, 123, 0, 0, '')
        current['session'].processes[child.identity] = child
        apply_gpu(current, {456: 'busy'})
        self.assertEqual(current['session'].gpu, 'busy')

    def test_unknown_gpu_utilization_and_malformed_output(self):
        self.assertEqual(parse_gpu('# gpu pid type sm mem enc dec jpg ofa fb ccpm command\n'
                                   '0 123 C - - - - - - 800 0 cli\n'), {123: 'unknown'})
        with self.assertRaises(ValueError): parse_gpu('not supported')


class RecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.journal = Journal(Path(self.temp.name) / 'journal.json')
        self.api = AsyncMock()
        self.api.status.return_value = 'running'
        self.api.latest_user.return_value = 'user-message'
        self.resources = Resources()
        self.resources.same = lambda p: False
        self.resources.gone = lambda p: True
        self.watch = Watch(Session('session', 'agent', 'owner'), events=active_events(),
                           sampled=time.monotonic() - 1)
        self.monitor = Monitor(self.api, self.resources, self.journal, Policy(stop_grace_seconds=.01))
        self.monitor.sample = AsyncMock(side_effect=[{'session': sample()}, {}])

        async def interrupted(*args):
            self.api.status.return_value = 'idle'
            self.watch.events.feed({'type': 'REPLY_END', 'reply_id': 'reply', 'finished_reason': 'interrupted'})
        self.api.interrupt.side_effect = interrupted

    async def test_stop_then_single_same_session_resume(self):
        await self.monitor.recover(self.watch, sample())
        self.assertEqual(self.journal.records[-1]['stage'], 'resumed')
        self.api.interrupt.assert_awaited_once()
        self.api.resume.assert_awaited_once_with(self.watch.session, self.journal.records[-1]['id'])
        self.assertEqual([x[0] for x in self.api.mock_calls if x[0] in ('interrupt', 'resume')], ['interrupt', 'resume'])

    async def test_complete_work_is_not_restarted(self):
        self.api.latest_assistant.return_value = 'The work is complete. I will keep this lane idle.'
        await self.monitor.recover(self.watch, sample())
        self.api.interrupt.assert_not_awaited()
        self.api.resume.assert_not_awaited()
        self.assertEqual(self.watch.reason, 'work_complete')
        self.api.latest_assistant.return_value = 'I will keep this lane idle.'
        await self.monitor.recover_orphan(self.watch)
        self.api.interrupt.assert_not_awaited()

    def test_complete_reply_phrases(self):
        self.assertTrue(session_policy.work_is_complete(
            'The manager marked this scope complete, so I will wait for a new task.'))
        self.assertFalse(session_policy.work_is_complete('The work is not complete. I will trace the failures.'))
        self.assertFalse(session_policy.work_is_complete('Do not stay idle. I will trace the failures.'))
        self.assertFalse(session_policy.work_is_complete('I will read the project rules.'))
        pasted = 'I will read the rules.\n' + ('# skill\n' * 400) + 'When your work is complete, stay idle.'
        self.assertFalse(session_policy.work_is_complete(pasted))

    async def test_user_stop_before_recovery_is_not_resumed(self):
        self.api.status.return_value = 'idle'
        await self.monitor.recover(self.watch, sample())
        self.api.interrupt.assert_not_awaited()
        self.api.resume.assert_not_awaited()

    async def test_progress_during_revalidation_prevents_interrupt(self):
        async def progress(*args):
            self.watch.events.feed({'type': 'TEXT_BLOCK_DELTA', 'reply_id': 'reply'})
            return 'running'
        self.api.status.side_effect = progress
        await self.monitor.recover(self.watch, sample())
        self.api.interrupt.assert_not_awaited()

    async def test_new_owner_input_prevents_resume(self):
        self.api.latest_user.side_effect = ['old', 'new']
        await self.monitor.recover(self.watch, sample())
        self.api.resume.assert_not_awaited()
        self.assertEqual(self.journal.records[-1]['reason'], 'owner_input')

    async def test_completed_turn_prevents_resume(self):
        async def complete(*args):
            self.api.status.return_value = 'idle'
            self.watch.events.feed({'type': 'REPLY_END', 'reply_id': 'reply', 'finished_reason': 'completed'})
        self.api.interrupt.side_effect = complete
        await self.monitor.recover(self.watch, sample())
        self.api.resume.assert_not_awaited()

    async def test_new_reply_or_replacement_process_prevents_resume(self):
        self.monitor.sample.side_effect = [{'session': sample()}, {'session': sample(pid=999)}]
        await self.monitor.recover(self.watch, sample())
        self.api.resume.assert_not_awaited()
        self.assertEqual(self.journal.records[-1]['reason'], 'replacement_process')

    async def test_new_turn_after_interrupt_prevents_resume(self):
        async def next_turn(*args):
            self.watch.events.feed({'type': 'REPLY_START', 'reply_id': 'new-reply'})
        self.api.interrupt.side_effect = next_turn
        await self.monitor.recover(self.watch, sample())
        self.api.resume.assert_not_awaited()
        self.assertEqual(self.journal.records[-1]['reason'], 'turn_changed')

    async def test_disconnection_after_interrupt_prevents_resume(self):
        original = self.api.interrupt.side_effect
        async def disconnect(*args):
            await original(*args)
            self.watch.events.connected = False
        self.api.interrupt.side_effect = disconnect
        await self.monitor.recover(self.watch, sample())
        self.api.resume.assert_not_awaited()
        self.assertEqual(self.journal.records[-1]['reason'], 'unknown_events')

    async def test_unconfirmed_process_exit_prevents_resume(self):
        self.resources.gone = lambda p: False
        await self.monitor.recover(self.watch, sample())
        self.api.resume.assert_not_awaited()
        self.assertEqual(self.journal.records[-1]['stage'], 'stop_failed')

    async def test_service_loss_and_ambiguous_resume_are_not_retried(self):
        self.api.resume.side_effect = httpx.ReadTimeout('timeout')
        await self.monitor.recover(self.watch, sample())
        self.api.resume.assert_awaited_once()
        self.assertEqual(self.journal.records[-1]['stage'], 'uncertain')
        self.assertEqual(self.journal.records[-1]['operation'], 'resume_sent')
        Journal(self.journal.path)
        self.api.resume.assert_awaited_once()

    async def test_interrupt_failure_never_sends_resume(self):
        self.api.interrupt.side_effect = httpx.ConnectError('offline')
        await self.monitor.recover(self.watch, sample())
        self.api.resume.assert_not_awaited()
        self.assertEqual(self.journal.records[-1]['operation'], 'interrupt_sent')

    async def test_hourly_limit_survives_monitor_restart(self):
        for _ in range(3):
            record = self.journal.begin(self.watch.session, self.watch.events, sample(), 'user')
            self.journal.stage(record, 'resumed', interrupt_attempted=True)
        self.monitor.journal = Journal(self.journal.path)
        await self.monitor.recover(self.watch, sample())
        self.assertEqual(self.watch.reason, 'hourly_limit')
        self.api.interrupt.assert_not_awaited()

    async def test_crash_after_submit_does_not_replay(self):
        record = self.journal.begin(self.watch.session, self.watch.events, sample(), 'user')
        self.journal.stage(record, 'resume_sent', interrupt_attempted=True)
        recovered = Journal(self.journal.path)
        self.assertEqual(recovered.records[-1]['stage'], 'interrupted_monitor')
        self.assertEqual(recovered.records[-1]['previous_stage'], 'resume_sent')
        self.assertEqual(recovered.path.stat().st_mode & 0o777, 0o600)


def policy_body(queued=(), in_turn=()):
    return {'max_running': 12, 'running': 12,
            'sessions': [{'session_id': s, 'agent': 'agent', 'in_turn': True, 'age_seconds': 5} for s in in_turn],
            'queued': [{'session_id': s, 'agent': 'agent', 'prompt': ''} for s in queued]}


class QueueTests(unittest.IsolatedAsyncioTestCase):
    """A turn that waits in the hub run queue for a slot is not a stall."""

    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.database = self.root / 'agentscope.db'
        with sqlite3.connect(self.database) as connection:
            connection.execute('CREATE TABLE sessions (id TEXT, agent_id TEXT, user_id TEXT)')
            connection.execute("INSERT INTO sessions VALUES ('session', 'agent', 'owner')")
        self.api = AsyncMock()
        self.api.latest_user.return_value = 'user-message'
        self.api.latest_assistant.return_value = ''
        self.resources = Resources()
        self.resources.same = lambda p: False
        self.resources.gone = lambda p: True
        self.policy = Policy(timeout_seconds=60, stop_grace_seconds=.01)
        self.monitor = Monitor(self.api, self.resources, None, self.policy)
        self.monitor.scanned = time.monotonic()
        self.monitor.sample = AsyncMock()

        async def interrupted(*args):
            self.api.status.return_value = 'idle'
            self.watch.events.feed({'type': 'REPLY_END', 'reply_id': 'reply', 'finished_reason': 'interrupted'})
        self.api.interrupt.side_effect = interrupted
        self.stall({})

    def stall(self, samples):
        """A reply in a model call with no progress for 1000 seconds."""
        now = time.monotonic()
        events = Events(connected=True, progress=now - 1000, frame=now, reply='reply',
                        in_model=True, reply_progress=now - 1000)
        self.watch = self.monitor.watches['session'] = Watch(
            Session('session', 'agent', 'owner'), events=events, previous=sample(),
            sampled=now - 15, quiet=now - 1000)
        self.monitor.sample.return_value = samples
        self.monitor.journal = Journal(self.root / f'journal-{uuid4()}.json')
        self.api.status.return_value = 'running'
        self.api.interrupt.reset_mock()

    def queue(self, response):
        """Serve the queue state to the real parser of the API class."""
        def handler(request):
            self.assertEqual(request.url.path, '/api/session-policy')
            if isinstance(response, Exception):
                raise response
            return response
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url='http://hub')
        self.addAsyncCleanup(client.aclose)
        self.api.waiting_for_slot.side_effect = API(client).waiting_for_slot

    async def test_queued_turn_is_not_stopped(self):
        for samples in ({}, {'session': sample()}):
            with self.subTest(process=bool(samples)):
                self.stall(samples)
                self.queue(httpx.Response(200, json=policy_body(queued=['session'])))
                report = await self.monitor.tick(self.database)
                self.api.interrupt.assert_not_awaited()
                self.assertEqual(report[0]['status'], 'queued_for_slot')
                self.assertLess(report[0]['quiet_seconds'], 1)

    async def test_interval_starts_when_the_turn_gets_its_slot(self):
        self.queue(httpx.Response(200, json=policy_body(queued=['session'])))
        await self.monitor.tick(self.database)
        self.queue(httpx.Response(200, json=policy_body()))
        report = await self.monitor.tick(self.database)
        self.api.interrupt.assert_not_awaited()
        self.assertEqual(report[0]['status'], 'orphan_observe')
        start = self.watch.quiet
        for offset, expected in ((59, False), (60, True)):
            self.watch.events.frame = start + offset
            self.assertEqual(self.watch.observe_orphan('running', self.policy, start + offset), expected)

    async def test_running_orphan_that_is_not_queued_is_stopped(self):
        self.queue(httpx.Response(200, json=policy_body(queued=['other'])))
        await self.monitor.tick(self.database)
        self.api.interrupt.assert_awaited_once()

    async def test_queued_row_of_a_session_in_a_turn_is_stopped(self):
        for samples in ({}, {'session': sample()}):
            with self.subTest(process=bool(samples)):
                self.stall(samples)
                self.queue(httpx.Response(200, json=policy_body(queued=['session'], in_turn=['session'])))
                await self.monitor.tick(self.database)
                self.api.interrupt.assert_awaited_once()

    async def test_unreadable_queue_keeps_the_old_rule(self):
        for response in (httpx.Response(500), httpx.Response(200, content=b'not json'),
                         httpx.Response(200, json=[]), httpx.Response(200, json={'sessions': []}),
                         httpx.Response(200, json={'sessions': [], 'queued': ['session']}),
                         httpx.Response(200, json={'sessions': [{'session_id': 'x'}],
                                                   'queued': [{'session_id': 'session'}]}),
                         httpx.ConnectError('offline')):
            with self.subTest(response=response):
                self.stall({})
                self.queue(response)
                await self.monitor.tick(self.database)
                self.api.interrupt.assert_awaited_once()


class FixtureResources(Resources):
    """Select one test-owned process instead of the real hub cgroup."""
    def __init__(self, pid):
        super().__init__()
        self.pid = pid

    def owned(self, folder):
        return folder.name == str(self.pid)


class LiveFixtureTest(unittest.IsolatedAsyncioTestCase):
    async def test_stalled_process_http_sse_interrupt_kill_and_resume(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            proc = await asyncio.create_subprocess_exec(sys.executable, '-c',
                'import signal,time; signal.signal(signal.SIGTERM,signal.SIG_IGN); time.sleep(120)',
                env={**os.environ, 'AGENTSCOPE_SESSION': 'fixture:worker'})
            self.addAsyncCleanup(proc.wait)
            self.addCleanup(lambda: proc.kill() if proc.returncode is None else None)
            resources = FixtureResources(proc.pid)
            state, submissions, interruptions = {'status': 'running'}, [], []
            queue = asyncio.Queue()
            ready = asyncio.Event()
            before = None

            async def status(request):
                return web.json_response({'status': state['status']})

            async def messages(request):
                return web.json_response({'messages': [{'id': 'original', 'role': 'user', 'created_at': '2026-10-30'}]})

            async def stream(request):
                response = web.StreamResponse(headers={'Content-Type': 'text/event-stream'})
                await response.prepare(request)
                await response.write(b'data: {"type":"REPLY_START","reply_id":"reply"}\n\n')
                ready.set()
                try:
                    while True:
                        try:
                            event = await asyncio.wait_for(queue.get(), .05)
                            data = 'data: ' + json.dumps(event) + '\n\n'
                        except asyncio.TimeoutError:
                            data = ':\n\n'  # Heartbeats must not reset inactivity.
                        await response.write(data.encode())
                except (ConnectionResetError, asyncio.CancelledError):
                    return response

            async def interrupt(request):
                interruptions.append(request.headers.get('X-Request-ID'))
                state['status'] = 'idle'
                await queue.put({'type': 'REPLY_END', 'reply_id': 'reply', 'finished_reason': 'interrupted'})
                # Simulate a deadlocked CLI that does not stop after API cancel.
                return web.json_response({'session_id': 'fixture'}, status=202)

            async def resume(request):
                self.assertTrue(resources.gone(before), 'old process must stop before resume')
                submissions.append(await request.json())
                state['status'] = 'running'
                return web.json_response({'status': 'started', 'session_id': 'fixture'})

            app = web.Application()
            app.router.add_get('/api/sessions/fixture/status', status)
            app.router.add_get('/api/sessions/fixture/messages', messages)
            app.router.add_get('/api/sessions/fixture/stream', stream)
            app.router.add_post('/api/sessions/fixture/interrupt', interrupt)
            app.router.add_post('/api/chat/', resume)
            runner = web.AppRunner(app)
            await runner.setup()
            self.addAsyncCleanup(runner.cleanup)
            site = web.TCPSite(runner, '127.0.0.1', 0)
            await site.start()
            port = site._server.sockets[0].getsockname()[1]
            database = root / 'agentscope.db'
            with sqlite3.connect(database) as connection:
                connection.execute('CREATE TABLE sessions (id TEXT, agent_id TEXT, user_id TEXT)')
                connection.execute("INSERT INTO sessions VALUES ('fixture', 'agent', 'owner')")
            journal = Journal(root / 'journal.json')
            async with httpx.AsyncClient(base_url=f'http://127.0.0.1:{port}', timeout=2) as client:
                monitor = Monitor(API(client), resources, journal,
                    Policy(timeout_seconds=.3, sample_seconds=.1, stop_grace_seconds=.1))
                async def fixture_sample():
                    result = resources.scan()
                    apply_gpu(result, {})
                    return result
                monitor.sample = fixture_sample
                deadline = time.monotonic() + 8
                before = resources.read(Path('/proc') / str(proc.pid))
                while not submissions and time.monotonic() < deadline:
                    await monitor.tick(database)
                    await asyncio.sleep(.1)
                for watch in monitor.watches.values():
                    watch.task.cancel()
                    await asyncio.gather(watch.task, return_exceptions=True)
            self.assertEqual(len(interruptions), 1)
            self.assertEqual(len(submissions), 1)
            self.assertEqual(submissions[0]['session_id'], 'fixture')
            self.assertEqual(submissions[0]['agent_id'], 'agent')
            self.assertTrue(submissions[0]['input']['id'].startswith('watchdog-'))
            text = submissions[0]['input']['content'][0]['text']
            self.assertIn('Resume the existing tasks', text)
            self.assertIn('do not start a new audit', text)
            self.assertEqual(journal.records[-1]['stage'], 'resumed')
            self.assertTrue(ready.is_set())
            await proc.wait()


if __name__ == '__main__':
    unittest.main()
