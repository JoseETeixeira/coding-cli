"""AskUser questions and answers of the hub -> ``question`` and ``answer`` events (design item d).

The hub keeps its questions in memory (``agentscope_hub/questions.py``, ``QuestionBook.listeners``). Lane L3
registers the listener of this module once at hub start:

    from eventlog.sources import questions_spool
    questions.BOOK.listeners.append(questions_spool.listener)

``listener(kind, question)`` returns at once. A daemon thread posts the event to the writer (``POST /append``,
timeout 1 s). When the writer does not answer or refuses the event, the thread writes it to the spool
(``spool/*.jsonl``), which the writer service reads every 60 s. No error goes back to the hub (fail-open).

Events (``host='hub'``, ``session_id`` = the hub session of the question, ``agent`` = the hub agent id):

- ``asked`` -> ``question``: content = the question text, then the options and the context.
- ``answered`` -> ``answer``: content = the answer; ``meta.source`` = ``web`` or ``whatsapp`` (``answered_by``).
- ``closed`` -> ``answer`` with content ``[closed: <reason>]`` and ``meta.closed``.

``meta`` = ``tag`` (``q7``), ``number``, ``question`` (for answers, the first 500 characters). ``source_key`` =
``hubq:<number>:<kind>``. The question numbers survive a hub restart (``owner-questions.json``).
"""
from __future__ import annotations

import logging
import threading
from datetime import datetime, timezone

log = logging.getLogger("eventlog.sources.questions_spool")

KINDS = {"asked": "question", "answered": "answer", "closed": "answer"}
TIMEOUT = 1.0


def build_event(kind: str, question) -> dict | None:
    """The event for one ``QuestionBook`` emit, or ``None`` for an unknown kind."""
    event_kind = KINDS.get(kind)
    if event_kind is None:
        return None
    number = getattr(question, "number", None)
    text = getattr(question, "text", "") or ""
    meta = {"tag": f"q{number}", "number": number}
    if event_kind == "question":
        parts = [text]
        options = list(getattr(question, "options", None) or [])
        if options:
            parts.append("Options:\n" + "\n".join(f"- {o}" for o in options))
            meta["options"] = options
        context = getattr(question, "context", "") or ""
        if context:
            parts.append("Context:\n" + context)
        content = "\n\n".join(p for p in parts if p)
        created = getattr(question, "created_at", None)
        ts = datetime.fromtimestamp(created, timezone.utc).isoformat() if created else None
    else:
        meta["question"] = text[:500]
        source = getattr(question, "answered_by", None)
        if kind == "closed":
            content = f"[closed: {source or 'no reason'}]"
            meta["closed"] = source
        else:
            content = getattr(question, "answer", "") or ""
            meta["source"] = source
        ts = None  # now
    return {"host": "hub", "session_id": getattr(question, "session_id", None) or "hub-questions",
            "agent": getattr(question, "agent_id", None), "kind": event_kind, "role": "user"
            if event_kind == "answer" else "assistant", "ts": ts, "content": content or "(empty)",
            "meta": {k: v for k, v in meta.items() if v is not None},
            "source_key": f"hubq:{number}:{kind}"}


def deliver(events: list[dict], post=None, spool=None) -> str:
    """Post ``events``; on any failure write them to the spool. Return ``posted``, ``spooled`` or ``lost``."""
    from eventlog import writer as writer_module
    post = post or writer_module.post_append
    spool = spool or writer_module.spool_write
    try:
        post(events, timeout=TIMEOUT)
        return "posted"
    except Exception as exc:  # noqa: BLE001 - fail-open: every error goes to the spool
        log.info("eventlog: post failed (%s); spooling %d event(s)", type(exc).__name__, len(events))
    try:
        spool(events)
        return "spooled"
    except Exception as exc:  # noqa: BLE001
        log.warning("eventlog: spool write failed (%s); %d event(s) lost", type(exc).__name__, len(events))
        return "lost"


def listener(kind: str, question) -> None:
    """``QuestionBook`` listener: build the event now, deliver it in a daemon thread."""
    try:
        event = build_event(kind, question)
    except Exception as exc:  # noqa: BLE001 - a listener never breaks the question
        log.warning("eventlog: question event failed (%s)", type(exc).__name__)
        return
    if event is None:
        return
    threading.Thread(target=deliver, args=([event],), name="eventlog-question", daemon=True).start()
