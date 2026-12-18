"""How many agent sessions may run, and when a run is too old.

The numbers come from the owner's Claude Code usage tips (2026-11-05)
and from how people handle the same three cases:

- A new task starts a fresh session (``/clear``). The same task continues.
- A session that has run for 14 hours is stopped (8 hours until 2026-11-22). The transcript stays.
  A task that is still at work writes a resume note and waits again.
- At most 14 sessions run at once (owner, 2026-11-26). The cap was 4 until
  2026-11-08, 8 until 2026-11-12 and 12 until 2026-11-26. 16 at once was too many.
"""
from __future__ import annotations

MAX_RUNNING = 14
MAX_RUN_SECONDS = 14 * 3600
AGED = (
    "This session ran for 14 hours. It was stopped. "
    "Start a new session for the next task. This session stays in the list."
)
AGED_RESUME = (
    "This session ran for 14 hours. It was stopped. "
    "A resume note was written. The same task waits in the queue."
)


def too_old(started: float | None, now: float) -> bool:
    return started is not None and now - started >= MAX_RUN_SECONDS


def resume_document(*, when: str, key: str, backend: str, native_id: str,
                    workdir: str, prompt: str, pending: list[str]) -> str:
    """The note a stopped task leaves before it waits for the next slot."""
    body = prompt.strip() or "The harness has no saved prompt for this turn."
    if len(body) > 4000:
        body = body[-4000:]
    tools = ", ".join(pending) if pending else "none"
    return (
        "# Resume\n\n"
        "This session was stopped after 14 hours. The same task continues when a run slot is free.\n\n"
        f"- Session: {key}\n"
        f"- Backend: {backend}\n"
        f"- Native id: {native_id or 'none'}\n"
        f"- Work directory: {workdir or 'unknown'}\n"
        f"- Stopped at: {when}\n\n"
        "## Last prompt\n\n"
        f"{body}\n\n"
        "## Open tool calls\n\n"
        f"{tools}\n\n"
        "Update this note with the task, the work already done, and the next step. "
        "Then continue the same task.\n"
    )


def resume_prompt(path: str) -> str:
    """The queued turn: read the note, update it, and continue the same task."""
    return (
        "This session ran for 14 hours and was stopped. The same task continues. "
        f"Read the resume note at {path}. "
        "Update that note with the task, the work already done, and the next step. "
        "Then continue the same task from that note. "
        + IDLE_AFTER_RESTART
    )


# Owner direction, 2026-11-13. A watchdog restart was starting a new audit
# after the member had already finished. Quota stays with the unfinished task.
IDLE_AFTER_RESTART = (
    "When your work is complete, stay idle. "
    "After a restart, including a restart from the session watchdog, "
    "do not start a new audit. Do not repeat checks. Do not open new work. "
    "Reply with one short line that the work is complete and that you stay idle. "
    "Resume only a task that was interrupted and is not complete."
)

_COMPLETE_PHRASES = (
    "work is complete",
    "scope is complete",
    "tasks are complete",
    "tasks are already complete",
    "marked this scope complete",
    "lane is idle",
    "stay idle",
    "keep this lane idle",
    "keeps this lane idle",
    "wait for a new task",
)


def work_is_complete(text: str) -> bool:
    """True when the latest reply already closed the task.

    A negation in front of the phrase does not count. An unfinished task
    still recovers.
    """
    if not isinstance(text, str):
        return False
    # Only the opening of the reply. A later skill paste can quote this rule.
    low = text.strip().lower()[:800]
    for phrase in _COMPLETE_PHRASES:
        start = 0
        while True:
            idx = low.find(phrase, start)
            if idx < 0:
                break
            window = low[max(0, idx - 16):idx]
            if not window.rstrip().endswith("not") and "not yet " not in window[-12:]:
                return True
            start = idx + len(phrase)
    return False


class RunQueue:
    """At most ``limit`` turns run. The rest wait in order, with their prompt.

    ``release`` gives the free slot to the oldest waiter. The waiter then
    starts the turn it already holds. A cancelled waiter leaves the queue.
    """

    def __init__(self, limit: int = MAX_RUNNING) -> None:
        import asyncio
        from collections import deque

        self.limit = limit
        self.active = 0
        self._waiters: deque[tuple[str, str, asyncio.Future]] = deque()
        self._lock = asyncio.Lock()

    def waiting(self) -> list[dict]:
        rows = []
        for prompt, key, fut in self._waiters:
            if fut.done():
                continue
            session_id, _, agent = key.partition(":")
            rows.append({"session_id": session_id, "agent": agent, "prompt": prompt})
        return rows

    async def acquire(self, prompt: str, key: str) -> None:
        import asyncio

        async with self._lock:
            if self.active < self.limit and not self._waiters:
                self.active += 1
                return
            fut = asyncio.get_running_loop().create_future()
            self._waiters.append((prompt, key, fut))
        try:
            await fut
        except asyncio.CancelledError:
            async with self._lock:
                queued = any(item[2] is fut for item in self._waiters)
                if queued:
                    self._waiters = type(self._waiters)(
                        item for item in self._waiters if item[2] is not fut)
                else:
                    # The slot was already given to this waiter.
                    self._hand_off()
            raise

    async def release(self) -> None:
        async with self._lock:
            self._hand_off()

    def _hand_off(self) -> None:
        while self._waiters:
            _prompt, _key, fut = self._waiters.popleft()
            if not fut.done():
                fut.set_result(None)
                return
        self.active = max(0, self.active - 1)


def fresh_ask(*, new_session: bool, continue_session: bool, has_session: bool) -> bool:
    """True when this ask must open a new session."""
    if new_session or not has_session:
        return True
    return not continue_session


def fresh_terminal(*, command: str, force_new: bool, continue_session: bool, has_session: bool) -> bool:
    """``ask`` is one task. ``chat`` stays on the same task."""
    if force_new or not has_session:
        return True
    if command == "chat":
        return False
    return not continue_session


def snapshot(sessions, runs: RunQueue, now: float | None = None) -> dict:
    """The reserved run slots and live CLI sessions, for the agent page."""
    import time

    now = time.time() if now is None else now
    rows = []
    for session in sessions:
        if not session.alive():
            continue
        started = getattr(session, "proc_started", None)
        sid, _, agent = str(getattr(session, "key", "")).partition(":")
        bridge = getattr(session, "bridge", None)
        unanswered = bridge.unanswered() if bridge is not None and hasattr(bridge, "unanswered") else []
        stranded = getattr(session, "stranded_seconds", None)
        rows.append({
            "session_id": sid,
            "agent": agent,
            "in_turn": bool(session.in_turn),
            "age_seconds": int(now - started) if started else 0,
            # The CLI runs a turn by its own events, also one that the hub did not send.
            "cli_busy": bool(getattr(session, "cli_busy", False)),
            "open_tool_calls": len(unanswered),
            # > 0: the CLI waits on AgentScope tool calls while no hub turn is
            # open (the 2026-12-03 manager hang). The hub queues a turn after
            # a few seconds; the watchdog stops and resumes the session later.
            "stranded_seconds": round(stranded(), 1) if callable(stranded) else 0.0,
        })
    return {
        "max_running": runs.limit,
        "max_run_seconds": MAX_RUN_SECONDS,
        "running": runs.active,
        "sessions": rows,
    }
