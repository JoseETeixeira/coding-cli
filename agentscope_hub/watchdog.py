"""Recover inactive CLI turns without a hub restart or a new session.

Run with the AgentScope Python environment: python -m agentscope_hub.watchdog.
The monitor uses public HTTP operations; SQLite is read only for session owners.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import fcntl
import json
import logging
import math
import os
import signal
import sqlite3
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path

import httpx

from . import background, session_policy
from .watchdog_events import Events
from .watchdog_resources import Process, Resources, Sample, apply_gpu, gpu_usage

LOG = logging.getLogger('agentscope.watchdog')
DEFAULT_STATE = Path.home() / '.local/share/agentscope'


@dataclass(frozen=True)
class Policy:
    enabled: bool = True
    timeout_seconds: float = 600
    sample_seconds: float = 15
    cpu_percent: float = .5
    max_recoveries_per_hour: int = 3
    stop_grace_seconds: float = 20

    @classmethod
    def read(cls, path: Path) -> Policy:
        data = json.loads(path.read_text())
        policy = cls(**data)
        if type(policy.enabled) is not bool:
            raise ValueError('enabled must be a boolean')
        for key, low, high in (('timeout_seconds', 60, 86400), ('sample_seconds', 2, 60),
                               ('cpu_percent', 0, 5), ('stop_grace_seconds', 5, 60)):
            value = getattr(policy, key)
            if type(value) not in (int, float) or not math.isfinite(value) or not low <= value <= high:
                raise ValueError(f'Invalid {key}')
        if policy.timeout_seconds < 3 * policy.sample_seconds:
            raise ValueError('timeout_seconds must cover at least three samples')
        if type(policy.max_recoveries_per_hour) is not int or not 1 <= policy.max_recoveries_per_hour <= 10:
            raise ValueError('Invalid max_recoveries_per_hour')
        return policy


def atomic_json(path: Path, value: object) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temp = path.with_name(path.name + '.tmp')
    with open(temp, 'w', opener=lambda p, f: os.open(p, f, 0o600)) as stream:
        json.dump(value, stream, indent=2)
        stream.write('\n')
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temp, path)
    fd = os.open(path.parent, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class Journal:
    def __init__(self, path: Path):
        self.path = path
        self.records: list[dict] = json.loads(path.read_text()) if path.exists() else []
        if not isinstance(self.records, list):
            raise ValueError('Invalid watchdog journal')
        # A crash during a mutation is ambiguous. Do not replay it automatically.
        for record in self.records:
            if record['stage'] in ('intent', 'interrupt_sent', 'stopped', 'resume_sent'):
                record['previous_stage'] = record['stage']
                record['stage'] = 'interrupted_monitor'
        self.save()

    def save(self) -> None:
        # Retain the entire rate-limit window, even on a large installation.
        cutoff = time.time() - 3600
        self.records = [r for i, r in enumerate(self.records)
                        if i >= len(self.records) - 1000 or r['time'] > cutoff]
        atomic_json(self.path, self.records)

    def count(self, session: str, now: float) -> int:
        return sum(r['session'] == session and r.get('interrupt_attempted', False)
                   and r['time'] > now - 3600 for r in self.records)

    def begin(self, session: Session, events: Events, sample: Sample, user_message: str) -> dict:
        record = {'id': uuid.uuid4().hex, 'session': session.id, 'agent': session.agent,
                  'time': time.time(), 'stage': 'intent', 'reply': events.reply,
                  'user_message': user_message, 'processes': [asdict(p) for p in sample.processes.values()]}
        self.records.append(record)
        self.save()
        return record

    def stage(self, record: dict, stage: str, **extra) -> None:
        record.update(stage=stage, **extra)
        self.save()
        LOG.info('session=%s recovery=%s stage=%s', record['session'], record['id'], stage)


@dataclass(frozen=True)
class Session:
    id: str
    agent: str
    user: str


def sessions(database: Path) -> dict[str, Session]:
    with sqlite3.connect(database.as_uri() + '?mode=ro', uri=True, timeout=2) as connection:
        return {sid: Session(sid, agent, user) for sid, agent, user in
                connection.execute('SELECT id, agent_id, user_id FROM sessions')}


class API:
    def __init__(self, client: httpx.AsyncClient):
        self.client = client

    async def request(self, method: str, session: Session, suffix: str, **kwargs) -> dict:
        response = await self.client.request(method, f'/api/sessions/{session.id}/{suffix}',
                                             params={'agent_id': session.agent},
                                             headers={'X-User-ID': session.user}, **kwargs)
        response.raise_for_status()
        return response.json()

    async def status(self, session: Session) -> str:
        return (await self.request('GET', session, 'status'))['status']

    async def latest_user(self, session: Session) -> str:
        # Keep prompts out of the journal. IDs are enough to detect owner input.
        before = None
        for _ in range(10):
            params = {'agent_id': session.agent, 'limit': 200}
            if before:
                params['before'] = before
            response = await self.client.get(f'/api/sessions/{session.id}/messages', params=params,
                                              headers={'X-User-ID': session.user})
            response.raise_for_status()
            data = response.json()
            messages = data['messages']
            users = [m for m in messages if m['role'] == 'user']
            if users:
                return max(users, key=lambda m: m['created_at'])['id']
            if not data.get('has_more') or not messages:
                return ''
            before = min(messages, key=lambda m: m['created_at'])['id']
        raise ValueError('Owner input exceeds the bounded history window')

    async def latest_assistant(self, session: Session) -> str:
        """Newest assistant text on the latest page. Empty when that page has none."""
        response = await self.client.get(f'/api/sessions/{session.id}/messages',
                                          params={'agent_id': session.agent, 'limit': 30},
                                          headers={'X-User-ID': session.user})
        response.raise_for_status()
        messages = response.json().get('messages') or []
        spoken = [m for m in messages if m.get('role') == 'assistant' and _message_text(m).strip()]
        if not spoken:
            return ''
        return _message_text(max(spoken, key=lambda m: m.get('created_at') or ''))

    async def waiting_for_slot(self) -> set[str]:
        """Sessions whose current turn waits in the hub run queue. A session
        that also shows a CLI in a turn is not in the set."""
        response = await self.client.get('/api/session-policy')
        response.raise_for_status()
        data = response.json()
        in_turn = {row['session_id'] for row in data['sessions'] if row['in_turn']}
        return {row['session_id'] for row in data['queued']} - in_turn

    async def interrupt(self, session: Session, recovery: str) -> None:
        response = await self.client.post(f'/api/sessions/{session.id}/interrupt',
            params={'agent_id': session.agent}, headers={'X-User-ID': session.user, 'X-Request-ID': recovery})
        response.raise_for_status()

    async def stranded(self) -> dict[str, float]:
        """Sessions whose live CLI waits on AgentScope tool calls while the
        hub shows no open turn, with the seconds of the wait."""
        response = await self.client.get('/api/session-policy')
        response.raise_for_status()
        return {row['session_id']: float(row.get('stranded_seconds') or 0)
                for row in response.json()['sessions'] if float(row.get('stranded_seconds') or 0) > 0}

    async def resume(self, session: Session, recovery: str, stranded: bool = False) -> None:
        first = (
            'The session watchdog stopped a CLI that waited for AgentScope tool results while '
            'the hub showed no open turn. Those tool calls (for example TeamSay) did not run. '
            if stranded else
            'The session watchdog stopped the previous turn after a long interval with no '
            'CPU, GPU, I/O, output, or tool progress. ')
        message = (
            first
            + 'Resume the existing tasks in this same '
            'session only when those tasks are not complete. First examine the task state and '
            'any interrupted operations before you repeat an action. Preserve completed work '
            'and the existing team. '
            + session_policy.IDLE_AFTER_RESTART
            + ' Do not bypass a permission request. '
            f'[watchdog-recovery:{recovery}]')
        response = await self.client.post('/api/chat/', headers={
            'X-User-ID': session.user, 'X-Request-ID': recovery}, json={
            'agent_id': session.agent, 'session_id': session.id,
            'input': {'id': f'watchdog-{recovery}', 'name': session.user, 'role': 'user',
                      'content': [{'type': 'text', 'text': message}]}})
        response.raise_for_status()
        if response.json().get('status') != 'started':
            raise ValueError('Unexpected resume response')


@dataclass
class Watch:
    session: Session
    events: Events = field(default_factory=Events)
    task: asyncio.Task | None = None
    previous: Sample | None = None
    sampled: float = 0
    quiet: float = field(default_factory=time.monotonic)
    reason: str = 'initial_sample'
    cpu: float = 0
    io: int = 0

    def observe(self, sample: Sample, status: str, policy: Policy, hz: int, now: float,
                queued: bool = False) -> bool:
        elapsed = now - self.sampled
        self.cpu, self.io = sample.rates(self.previous, elapsed, hz) if self.previous else (0, 0)
        reason = ''
        if not policy.enabled:
            reason = 'disabled'
        elif status != 'running':
            reason = status
        elif queued:
            reason = 'queued_for_slot'
        elif not sample.complete or sample.gpu == 'unknown':
            reason = 'unknown_resources'
        elif not self.events.connected or now - self.events.frame > 45:
            reason = 'unknown_events'
        elif self.events.protected:
            reason = 'explicit_wait'
        elif not self.events.reply or self.events.ended:
            reason = 'no_active_reply'
        elif self.previous is None or elapsed > policy.sample_seconds * 3:
            reason = 'initial_sample'
        elif self.cpu > policy.cpu_percent or self.io or sample.gpu == 'busy':
            reason = 'resource_progress'
        if reason:
            self.quiet = now
        self.quiet = max(self.quiet, self.events.progress)
        self.previous, self.sampled = sample, now
        self.reason = reason or ('timeout' if now - self.quiet >= policy.timeout_seconds else 'observe')
        return self.reason == 'timeout'

    def observe_orphan(self, status: str, policy: Policy, now: float, queued: bool = False) -> bool:
        """The session runs, but no CLI process belongs to it. Only a reply
        that waits in a model call for the full interval is stuck: between
        model calls an AgentScope tool can run with no CLI process."""
        reason = ''
        if not policy.enabled:
            reason = 'disabled'
        elif status != 'running':
            reason = status
        elif queued:
            reason = 'queued_for_slot'
        elif not self.events.connected or now - self.events.frame > 45:
            reason = 'unknown_events'
        elif self.events.protected:
            reason = 'explicit_wait'
        elif not self.events.reply or self.events.ended:
            reason = 'no_active_reply'
        elif not self.events.in_model:
            reason = 'not_in_model_call'
        if reason:
            self.quiet = now
        self.quiet = max(self.quiet, self.events.reply_progress)
        self.previous, self.sampled = None, now
        self.reason = reason or ('orphan_timeout' if now - self.quiet >= policy.timeout_seconds
                                 else 'orphan_observe')
        return self.reason == 'orphan_timeout'


# How often the monitor asks the status of the sessions that it does not
# watch, to find a session that is running with no CLI process.
ORPHAN_SCAN_SECONDS = 120
# A live CLI that waits this long on AgentScope tool calls while the hub
# shows the session idle is stranded (the frame-budget manager, 2026-12-03).
# The hub queues a turn for such calls after a few seconds; this is the backstop.
STRANDED_SECONDS = 120


class Monitor:
    def __init__(self, api: API, resources: Resources, journal: Journal, policy: Policy):
        self.api, self.resources, self.journal, self.policy = api, resources, journal, policy
        self.watches: dict[str, Watch] = {}
        self.scanned = 0.0

    def watch(self, session: Session) -> Watch:
        watch = self.watches.get(session.id)
        if watch is None:
            watch = self.watches[session.id] = Watch(session)
            watch.task = asyncio.create_task(watch.events.listen(self.api.client,
                f'/api/sessions/{session.id}/stream', {'agent_id': session.agent}, session.user))
        return watch

    async def forget(self, sid: str) -> None:
        watch = self.watches.pop(sid)
        if watch.task:
            watch.task.cancel()
            await asyncio.gather(watch.task, return_exceptions=True)

    async def sample(self) -> dict[str, Sample]:
        result = self.resources.scan()
        apply_gpu(result, await gpu_usage())
        return result

    def unchanged(self, watch: Watch, revision: int, reply: str) -> bool:
        events = watch.events
        return (events.connected and time.monotonic() - events.frame <= 45
                and events.revision == revision and events.reply == reply
                and not events.ended and not events.protected)

    async def holds_complete_work(self, watch: Watch) -> bool:
        """A finished member stays idle. The watchdog does not restart it."""
        try:
            text = await self.api.latest_assistant(watch.session)
        except (httpx.HTTPError, OSError, ValueError, KeyError):
            return False
        if not session_policy.work_is_complete(text):
            return False
        watch.reason = 'work_complete'
        watch.quiet = time.monotonic()
        return True

    async def recover(self, watch: Watch, sample: Sample) -> None:
        session, events = watch.session, watch.events
        if await self.holds_complete_work(watch):
            return
        if self.journal.count(session.id, time.time()) >= self.policy.max_recoveries_per_hour:
            watch.reason = 'hourly_limit'
            return
        revision, reply = events.revision, events.reply
        user = await self.api.latest_user(session)
        fresh = (await self.sample()).get(session.id)
        if not fresh or not fresh.complete or fresh.gpu != 'idle':
            watch.reason = 'resources_changed'
            return
        cpu, io = fresh.rates(sample, time.monotonic() - watch.sampled, self.resources.hz)
        if cpu > self.policy.cpu_percent or io or fresh.processes.keys() != sample.processes.keys():
            watch.reason = 'progress_before_stop'
            return
        if await self.api.status(session) != 'running' or not self.unchanged(watch, revision, reply):
            watch.reason = 'turn_changed'
            return
        record = self.journal.begin(session, events, fresh, user)
        # Persist before each mutation. A timeout never triggers a blind retry.
        self.journal.stage(record, 'interrupt_sent', interrupt_attempted=True)
        try:
            await self.api.interrupt(session, record['id'])
            deadline = time.monotonic() + self.policy.stop_grace_seconds
            while time.monotonic() < deadline and any(not self.resources.gone(p) for p in fresh.processes.values()):
                await asyncio.sleep(.25)
            # API cancellation normally stops the process group. Only signal
            # recorded kernel instances; a replacement process is never a target.
            for sig in (signal.SIGTERM, signal.SIGKILL):
                live = [p for p in fresh.processes.values() if self.resources.same(p)]
                if not live:
                    break
                for proc in reversed(live):
                    self.resources.signal(proc, sig)
                await asyncio.sleep(1)
            if any(not self.resources.gone(p) for p in fresh.processes.values()):
                self.journal.stage(record, 'stop_failed')
                return
            self.journal.stage(record, 'stopped')
            # Allow cancellation events and storage writes to reach their final
            # state. A completed turn or new input cancels the resume operation.
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                state = await self.api.status(session)
                if state != 'running':
                    break
                if events.reply != reply:
                    break
                await asyncio.sleep(.25)
            if state != 'idle' or events.reply != reply or events.ended != 'interrupted' or events.protected:
                self.journal.stage(record, 'resume_suppressed', reason='turn_changed')
                return
            if not events.connected or time.monotonic() - events.frame > 45:
                self.journal.stage(record, 'resume_suppressed', reason='unknown_events')
                return
            if await self.api.latest_user(session) != user:
                self.journal.stage(record, 'resume_suppressed', reason='owner_input')
                return
            # Do not replace a CLI that the hub started while cancellation ran.
            if (await self.sample()).get(session.id):
                self.journal.stage(record, 'resume_suppressed', reason='replacement_process')
                return
            if await self.api.status(session) != 'idle' or events.reply != reply or events.protected:
                self.journal.stage(record, 'resume_suppressed', reason='turn_changed')
                return
            self.journal.stage(record, 'resume_sent')
            await self.api.resume(session, record['id'])
            self.journal.stage(record, 'resumed')
        except (httpx.HTTPError, OSError, ValueError, KeyError) as exc:
            # Store the exception type only. URLs, credentials and prompts do not
            # belong in the audit journal. Ambiguous submissions stay explicit.
            self.journal.stage(record, 'uncertain', operation=record['stage'], error=type(exc).__name__)
        finally:
            watch.reason = record['stage']
            watch.quiet = time.monotonic()
            watch.previous = None

    async def recover_orphan(self, watch: Watch) -> None:
        """Interrupt a reply that waits in a model call with no CLI process.

        The cancel ends the waiting call. The run then continues with its next
        step, or ends as interrupted; only the second case needs a resume."""
        session, events = watch.session, watch.events
        if await self.holds_complete_work(watch):
            return
        if self.journal.count(session.id, time.time()) >= self.policy.max_recoveries_per_hour:
            watch.reason = 'hourly_limit'
            return
        revision, reply = events.revision, events.reply
        user = await self.api.latest_user(session)
        if (await self.sample()).get(session.id):
            watch.reason = 'process_returned'
            return
        if (await self.api.status(session) != 'running' or not self.unchanged(watch, revision, reply)
                or not events.in_model):
            watch.reason = 'turn_changed'
            return
        record = self.journal.begin(session, events, Sample(gpu='none'), user)
        self.journal.stage(record, 'interrupt_sent', interrupt_attempted=True, kind='orphan_model_call')
        try:
            await self.api.interrupt(session, record['id'])
            deadline = time.monotonic() + self.policy.stop_grace_seconds
            state = 'running'
            while time.monotonic() < deadline:
                state = await self.api.status(session)
                if state != 'running' or not self.unchanged(watch, revision, reply) or not events.in_model:
                    break
                await asyncio.sleep(.25)
            if state == 'running' and self.unchanged(watch, revision, reply) and events.in_model:
                self.journal.stage(record, 'stop_failed')
                return
            if state == 'running':
                self.journal.stage(record, 'continued')
                return
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and not events.ended and events.reply == reply:
                await asyncio.sleep(.25)
            if state != 'idle' or events.reply != reply or events.ended != 'interrupted' or events.protected:
                self.journal.stage(record, 'resume_suppressed', reason='turn_changed')
                return
            if await self.api.latest_user(session) != user:
                self.journal.stage(record, 'resume_suppressed', reason='owner_input')
                return
            if await self.api.status(session) != 'idle':
                self.journal.stage(record, 'resume_suppressed', reason='turn_changed')
                return
            self.journal.stage(record, 'resume_sent')
            await self.api.resume(session, record['id'])
            self.journal.stage(record, 'resumed')
        except (httpx.HTTPError, OSError, ValueError, KeyError) as exc:
            self.journal.stage(record, 'uncertain', operation=record['stage'], error=type(exc).__name__)
        finally:
            watch.reason = record['stage']
            watch.quiet = time.monotonic()
            watch.previous = None

    async def recover_stranded(self, watch: Watch, sample: Sample) -> None:
        """The hub shows the session idle, but its CLI still runs and waits on
        AgentScope tool calls that no turn reads. ``interrupt`` stops that CLI
        (the hub stops a busy CLI that no reply owns). Then the same session
        resumes once, with a note that the waiting calls did not run."""
        session = watch.session
        if self.journal.count(session.id, time.time()) >= self.policy.max_recoveries_per_hour:
            watch.reason = 'hourly_limit'
            return
        user = await self.api.latest_user(session)
        if await self.api.status(session) != 'idle':
            watch.reason = 'turn_changed'
            return
        record = self.journal.begin(session, watch.events, sample, user)
        self.journal.stage(record, 'interrupt_sent', interrupt_attempted=True, kind='stranded_cli')
        try:
            await self.api.interrupt(session, record['id'])
            deadline = time.monotonic() + self.policy.stop_grace_seconds
            while time.monotonic() < deadline and any(not self.resources.gone(p) for p in sample.processes.values()):
                await asyncio.sleep(.25)
            for sig in (signal.SIGTERM, signal.SIGKILL):
                live = [p for p in sample.processes.values() if self.resources.same(p)]
                if not live:
                    break
                for proc in reversed(live):
                    self.resources.signal(proc, sig)
                await asyncio.sleep(1)
            if any(not self.resources.gone(p) for p in sample.processes.values()):
                self.journal.stage(record, 'stop_failed')
                return
            self.journal.stage(record, 'stopped')
            if await self.api.latest_user(session) != user:
                self.journal.stage(record, 'resume_suppressed', reason='owner_input')
                return
            if await self.api.status(session) != 'idle':
                self.journal.stage(record, 'resume_suppressed', reason='turn_changed')
                return
            self.journal.stage(record, 'resume_sent')
            await self.api.resume(session, record['id'], stranded=True)
            self.journal.stage(record, 'resumed')
        except (httpx.HTTPError, OSError, ValueError, KeyError) as exc:
            self.journal.stage(record, 'uncertain', operation=record['stage'], error=type(exc).__name__)
        finally:
            watch.reason = record['stage']
            watch.quiet = time.monotonic()
            watch.previous = None

    async def tick(self, database: Path) -> list[dict]:
        owners = sessions(database)
        samples = await self.sample()
        for sid in list(self.watches):
            if sid not in owners:
                await self.forget(sid)
        if time.monotonic() - self.scanned >= ORPHAN_SCAN_SECONDS:
            self.scanned = time.monotonic()
            for sid, owner in owners.items():
                if sid in samples or sid in self.watches:
                    continue
                with contextlib.suppress(httpx.HTTPError, OSError, ValueError, KeyError):
                    if await self.api.status(owner) == 'running':
                        self.watch(owner)
        # A turn that waits in the hub run queue for a slot is not stalled.
        # Its interval starts when it gets the slot. With no queue state,
        # no session is exempt.
        try:
            queued = await self.api.waiting_for_slot()
        except (httpx.HTTPError, OSError, ValueError, KeyError, TypeError):
            queued = set()
        try:
            stranded = await self.api.stranded()
        except (httpx.HTTPError, OSError, ValueError, KeyError, TypeError):
            stranded = {}
        if not isinstance(stranded, dict):
            stranded = {}
        report = []
        # A watched session whose CLI process is gone stays watched while the
        # hub says that it runs: its reply can wait for a process that will
        # never answer (the stuck manager run of 2026-11-03).
        for sid in [sid for sid in self.watches if sid not in samples]:
            watch = self.watches[sid]
            try:
                state = await self.api.status(watch.session)
                if state != 'running':
                    await self.forget(sid)
                    continue
                if watch.observe_orphan(state, self.policy, time.monotonic(), sid in queued):
                    await self.recover_orphan(watch)
            except (httpx.HTTPError, OSError, ValueError, KeyError) as exc:
                watch.reason = 'unavailable_' + type(exc).__name__
                watch.quiet = time.monotonic()
                watch.previous = None
            report.append({'session': sid, 'status': watch.reason, 'cpu_percent': 0, 'io_bytes': 0,
                           'gpu': 'none', 'process_count': 0,
                           'quiet_seconds': round(max(0, time.monotonic() - watch.quiet), 1)})
        for sid, sample in samples.items():
            if sid not in owners:
                continue
            watch = self.watch(owners[sid])
            try:
                state = await self.api.status(watch.session)
                if state == 'idle' and self.policy.enabled and stranded.get(sid, 0) >= STRANDED_SECONDS:
                    await self.recover_stranded(watch, sample)
                elif watch.observe(sample, state, self.policy, self.resources.hz, time.monotonic(),
                                   sid in queued):
                    await self.recover(watch, sample)
            except (httpx.HTTPError, OSError, ValueError, KeyError) as exc:
                watch.reason = 'unavailable_' + type(exc).__name__
                watch.quiet = time.monotonic()
                watch.previous = None
            report.append({'session': sid, 'status': watch.reason, 'cpu_percent': round(watch.cpu, 3),
                           'io_bytes': watch.io, 'gpu': sample.gpu, 'process_count': len(sample.processes),
                           'quiet_seconds': round(max(0, time.monotonic() - watch.quiet), 1)})
        return report


async def run(state: Path, base_url: str) -> None:
    directory = state / 'watchdog'
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(directory, 0o700)
    lock = (directory / 'lock').open('w')
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    config = directory / 'config.json'
    if not config.exists():
        atomic_json(config, asdict(Policy()))
    journal = Journal(directory / 'journal.json')
    async with httpx.AsyncClient(base_url=base_url, timeout=10,
                                limits=httpx.Limits(max_connections=256)) as client:
        monitor = Monitor(API(client), Resources(), journal, Policy())
        tasks = background.Scanner(state)
        while True:
            started = time.monotonic()
            try:
                monitor.policy = Policy.read(config)
                report = await monitor.tick(state / 'agentscope.db')
                status = {'time': time.time(), 'healthy': True, 'policy': asdict(monitor.policy),
                          'sessions': report, 'recoveries': len(journal.records),
                          'recent_recoveries': [{k: r[k] for k in ('id', 'session', 'time', 'stage')}
                                                for r in journal.records[-10:]]}
            except (OSError, ValueError, TypeError, sqlite3.Error) as exc:
                for watch in monitor.watches.values():
                    watch.quiet = time.monotonic()
                    watch.previous = None
                status = {'time': time.time(), 'healthy': False, 'error': type(exc).__name__}
                LOG.warning('Monitor unavailable: %s', type(exc).__name__)
            atomic_json(directory / 'status.json', status)
            # The session list marker (background.py). It never stops the monitor.
            try:
                background.write(tasks)
            except Exception as exc:  # noqa: BLE001
                LOG.warning('Background list unavailable: %s', type(exc).__name__)
            await asyncio.sleep(max(1, monitor.policy.sample_seconds - (time.monotonic() - started)))


def _message_text(message: dict) -> str:
    content = message.get('content')
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ''
    parts = []
    for block in content:
        if isinstance(block, dict) and isinstance(block.get('text'), str):
            parts.append(block['text'])
    return '\n'.join(parts)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state', type=Path, default=DEFAULT_STATE)
    parser.add_argument('--base-url', default='http://127.0.0.1:8765')
    parser.add_argument('--status', action='store_true')
    args = parser.parse_args()
    if args.status:
        print((args.state / 'watchdog/status.json').read_text())
        return
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(message)s')
    logging.getLogger('httpx').setLevel(logging.WARNING)
    try:
        asyncio.run(run(args.state, args.base_url))
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    main()
