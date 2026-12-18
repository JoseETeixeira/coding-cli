"""Track progress and waits from the public AgentScope event stream."""
from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field

import httpx


# These tools explicitly wait for an owner or another task. Ordinary tools must
# still be eligible for recovery if their process stops making progress.
WAIT_TOOLS = {'askuser', 'askuserquestion', 'request_user_input',
              'request_user_input_async', 'wait', 'waitfortask', 'teamwait',
              'taskoutput', 'wait_agent', 'sleep'}


@dataclass
class Events:
    connected: bool = False
    revision: int = 0
    progress: float = field(default_factory=time.monotonic)
    frame: float = 0
    reply: str = ''
    ended: str = ''
    waiting: set[str] = field(default_factory=set)
    confirmations: set[str] = field(default_factory=set)
    projected: set[str] = field(default_factory=set)
    # A model call of the current reply is open (MODEL_CALL_START seen, no
    # MODEL_CALL_END yet), and the time of the last event of that reply.
    # Events of other sessions (the member notices of a leader) do not count:
    # a leader stays busy with them while its own reply makes no progress.
    in_model: bool = False
    reply_progress: float = field(default_factory=time.monotonic)

    @property
    def protected(self) -> bool:
        return bool(self.waiting or self.confirmations or self.projected)

    def feed(self, event: dict) -> None:
        self.revision += 1
        self.progress = time.monotonic()
        kind = event.get('type', '')
        reply = event.get('reply_id', '')
        if kind == 'REPLY_START' or (reply and reply != self.reply):
            self.reply, self.ended = reply, ''
            self.waiting.clear()
            self.confirmations.clear()
            self.in_model = False
        if reply and reply == self.reply:
            self.reply_progress = self.progress
        if kind == 'MODEL_CALL_START':
            self.in_model = True
        elif kind == 'MODEL_CALL_END':
            self.in_model = False
        if kind == 'REPLY_END':
            self.in_model = False
            self.ended = event.get('finished_reason', 'unknown')
            self.waiting.clear()
            self.confirmations.clear()
        elif kind == 'TOOL_CALL_START':
            name = event.get('tool_call_name', '').rsplit('__', 1)[-1].lower()
            if name in WAIT_TOOLS:
                self.waiting.add(event.get('tool_call_id', 'unknown'))
        elif kind == 'TOOL_RESULT_END':
            self.waiting.discard(event.get('tool_call_id', ''))
        elif kind in ('REQUIRE_USER_CONFIRM', 'REQUIRE_EXTERNAL_EXECUTION'):
            self.confirmations.add(reply)
        elif kind in ('USER_CONFIRM_RESULT', 'EXTERNAL_EXECUTION_RESULT'):
            self.confirmations.discard(reply)
        elif kind == 'USER_INTERRUPT':
            self.ended = 'interrupted'
        elif kind == 'CUSTOM':
            name = event.get('name', '').lower()
            value = event.get('value') or {}
            key = str(value.get('worker_session_id', 'unknown')) if isinstance(value, dict) else 'unknown'
            if name == 'subagent_require_user_confirm':
                self.projected.add(key)
            elif name == 'subagent_user_confirm_result':
                self.projected.discard(key)

    async def listen(self, client: httpx.AsyncClient, path: str, params: dict, user: str) -> None:
        while True:
            self.connected = False
            self.progress = time.monotonic()
            try:
                async with client.stream('GET', path, params=params, headers={'X-User-ID': user},
                                         timeout=httpx.Timeout(45, connect=5)) as response:
                    response.raise_for_status()
                    self.connected = True
                    self.frame = time.monotonic()
                    # Rebuild state from the replay on each connection. A fresh
                    # connection also grants the complete inactivity interval.
                    self.reply, self.ended = '', ''
                    self.in_model = False
                    self.waiting.clear()
                    self.confirmations.clear()
                    self.projected.clear()
                    data: list[str] = []
                    async for line in response.aiter_lines():
                        self.frame = time.monotonic()
                        if line.startswith('data:'):
                            data.append(line[5:].lstrip())
                        elif not line and data:
                            self.feed(json.loads('\n'.join(data)))
                            data.clear()
            except (httpx.HTTPError, ValueError, TypeError, AttributeError):
                pass
            finally:
                self.connected = False
                self.progress = time.monotonic()
            await asyncio.sleep(5)
