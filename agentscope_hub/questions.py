"""The hub ``AskUser`` tool: an agent asks the owner a question and waits.

Owner request (2026-12-02, the WhatsApp bridge): "Asks me for
clarifications when needed". The AgentScope app gives the hub sessions no
AskUser tool, and its web UI cannot answer a parked external call. So the
hub adds its own ``AskUser`` tool (``service.workflow_tools``):

- The call registers an open question with a short tag (``q7``) and waits.
- The first answer wins. Two sources can answer:
  - the web UI: a message that the owner sends to that session while the
    question is open (the Send now route, ``composer.py``);
  - WhatsApp: a quote-reply to the question, or a reply that starts with
    ``#q7`` (``whatsapp_bridge.py``).
- A later answer gets "already answered" and goes nowhere.
- With no answer in ``TIMEOUT`` seconds, the tool returns a note that tells
  the agent to continue with its best choice.

The tool is state-injected, so the tool offload middleware never moves it to
the background: the call blocks the turn, as a question must.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

LOG = logging.getLogger("agentscope_hub.questions")

TIMEOUT = 12 * 3600.0
MAX_TEXT = 8000  # a long post draft or diff summary stays whole


@dataclass
class Question:
    number: int
    session_id: str
    agent_id: str
    text: str
    options: list[str] = field(default_factory=list)
    context: str = ""
    created_at: float = field(default_factory=time.time)
    answer: str | None = None
    answered_by: str | None = None
    future: asyncio.Future | None = None
    notified: bool = False  # the WhatsApp bridge sent this question

    @property
    def tag(self) -> str:
        return f"q{self.number}"

    def open(self) -> bool:
        return self.answer is None

    def public(self) -> dict:
        return {"tag": self.tag, "session_id": self.session_id, "agent_id": self.agent_id,
                "open": self.open(), "answered_by": self.answered_by, "created_at": int(self.created_at)}


class QuestionBook:
    """The open and recent questions. The tag number survives a hub restart
    (``path``), so an old ``#q3`` never answers a new question."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path
        self.items: dict[int, Question] = {}
        self.listeners: list[Callable[[str, Question], Any]] = []
        self._next = 1
        if path is not None:
            with contextlib.suppress(OSError, ValueError, TypeError):
                self._next = max(1, int(json.loads(path.read_text()).get("next", 1)))

    def _take_number(self) -> int:
        number = self._next
        self._next += 1
        if self.path is not None:
            with contextlib.suppress(OSError):
                self.path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self.path.with_suffix(".tmp")
                tmp.write_text(json.dumps({"next": self._next}))
                os.replace(tmp, self.path)
        return number

    def _emit(self, kind: str, question: Question) -> None:
        for listener in list(self.listeners):
            try:
                listener(kind, question)
            except Exception as exc:  # noqa: BLE001 - a listener never breaks the question
                LOG.warning("questions: a listener failed (%s)", type(exc).__name__)

    def ask(self, session_id: str, agent_id: str, text: str, options: list[str] | None = None,
            context: str = "") -> Question:
        question = Question(self._take_number(), session_id, agent_id, text.strip()[:MAX_TEXT],
                            [str(o).strip()[:200] for o in (options or []) if str(o).strip()][:6],
                            context.strip()[:MAX_TEXT])
        with contextlib.suppress(RuntimeError):
            question.future = asyncio.get_running_loop().create_future()
        self.items[question.number] = question
        # Keep the open questions and the last 50 closed ones.
        closed = sorted(n for n, q in self.items.items() if not q.open())
        for number in closed[:-50]:
            del self.items[number]
        self._emit("asked", question)
        return question

    def get(self, tag: str | int) -> Question | None:
        text = str(tag).strip().lstrip("#").lower().removeprefix("q")
        return self.items.get(int(text)) if text.isdigit() else None

    def open_for_session(self, session_id: str) -> Question | None:
        """The oldest open question of a session."""
        rows = [q for q in self.items.values() if q.open() and q.session_id == session_id]
        return min(rows, key=lambda q: q.number) if rows else None

    def answer(self, tag: str | int, text: str, source: str) -> str:
        """``answered``, ``closed`` (an earlier answer won) or ``unknown``."""
        question = self.get(tag)
        if question is None:
            return "unknown"
        if not question.open():
            return "closed"
        question.answer = text.strip()[:MAX_TEXT]
        question.answered_by = source
        if question.future is not None and not question.future.done():
            question.future.set_result(question.answer)
        self._emit("answered", question)
        return "answered"

    def cancel(self, question: Question, reason: str) -> None:
        if question.open():
            question.answer = ""
            question.answered_by = reason
            self._emit("closed", question)

    def public(self) -> list[dict]:
        return [q.public() for q in sorted(self.items.values(), key=lambda q: q.number)]


BOOK = QuestionBook()


def install(path: Path) -> None:
    """Give the shared book a counter file (the hub calls this at start)."""
    global BOOK
    listeners = BOOK.listeners
    BOOK = QuestionBook(path)
    BOOK.listeners = listeners


def render(question: Question) -> str:
    lines = [question.text]
    if question.context:
        lines += ["", question.context]
    for index, option in enumerate(question.options, 1):
        lines.append(f"{index}. {option}")
    return "\n".join(lines)


def resolve_choice(question: Question, text: str) -> str:
    """A reply of only an option number becomes that option."""
    stripped = text.strip()
    if stripped.isdigit() and 1 <= int(stripped) <= len(question.options):
        return f"{question.options[int(stripped) - 1]} (option {stripped})"
    return stripped


def make_tool(agent_id: str, session_id: str, book: Callable[[], QuestionBook] = lambda: BOOK,
              timeout: float = TIMEOUT):
    """The ``AskUser`` tool of one session."""
    from agentscope.permission import PermissionBehavior, PermissionDecision
    from agentscope.tool import FunctionTool

    async def ask_user(question: str, options: list[str] | None = None, context: str = "",
                       _agent_state: Any = None) -> str:
        """Ask the owner one question and wait for the answer.

        Use it only when you cannot continue without a decision from the owner. The owner can
        answer in the web UI chat of this session or on WhatsApp. The call waits until the
        answer comes, at most 12 hours.

        Args:
            question: The question, in one or two short sentences. Keep it short.
            options: Optional answer choices (at most 6). Each option must be a full,
                self-contained answer that says what it does. Never refer to letters or numbers
                (A, B, C, 1, 2) that are defined elsewhere, in `context` or in earlier chat text.
                The owner can also answer in free text.
            context: The text the owner must see to decide. The owner card and the WhatsApp
                message show it in full under the question, with line breaks. Put the full
                text to approve here: the post draft, the diff summary, the error, the file
                paths. The owner cannot see your chat, so never leave it out. Do not put option
                definitions here.
        """
        if not str(question or "").strip():
            return "The question is empty. Nothing was asked."
        shelf = book()
        question, context = str(question), str(context or "").strip()
        if context:
            # The context joins the question, so every owner view shows it, with or without options.
            question, context = f"{question.strip()}\n\n{context}", ""
        item = shelf.ask(session_id, agent_id, question, options, context)
        if item.future is None:
            return "The question could not wait for an answer. Continue with your best choice."
        try:
            answer = await asyncio.wait_for(asyncio.shield(item.future), timeout)
        except asyncio.TimeoutError:
            shelf.cancel(item, "timeout")
            hours = round(timeout / 3600, 1)
            return (f"No answer came in {hours} hours (question #{item.tag}). Continue with your best "
                    "choice, and name that choice in your report.")
        except asyncio.CancelledError:
            shelf.cancel(item, "stopped")
            raise
        return f"The owner answered question #{item.tag} (in the {item.answered_by}):\n{resolve_choice(item, answer)}"

    return FunctionTool(ask_user, name="AskUser", is_read_only=True, is_state_injected=True,
                        is_concurrency_safe=False,
                        permission=PermissionDecision(behavior=PermissionBehavior.ALLOW,
                                                      message="AskUser only asks the owner."))
