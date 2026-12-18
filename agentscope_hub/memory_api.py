"""The hub side of the event-log memory (``~/coding-cli/eventlog``).

Owner decision (2026-12-10): ReMe goes; an append-only SQLite event log with
FTS5 and read-only SQL replaces it (design ``reports/design-eventlog-memory.md``
of team folder ``20261209_reme-to-eventlog``, items c, d, g and h).

This module gives the hub three parts:

- Read routes on the ``api`` app (the web UI Memory page uses them):
  ``POST /memory/search``, ``/memory/read``, ``/memory/query`` and
  ``GET /memory/describe``, ``/memory/sessions``, ``/memory/health``. They
  import ``eventlog.query`` and read the database in this process with
  ``mode=ro`` and the limits of the query module. Thus they work also when
  the writer service is stopped. The bodies are the same as the routes of
  the writer service on 127.0.0.1:2334.
- The Dream gate (``dream_gate``): Dream removes a session only when the
  event log has all of its hub messages.
- The ``AskUser`` listener (``install_question_listener``): each question,
  answer and close goes to the writer as a ``question`` or ``answer`` event.

Writes go only to the writer service (``POST /append``, token in
``~/.config/eventlog/token``). A write never blocks a turn: the listener posts
in a thread with a 1 second timeout, and an event that the writer did not
take goes to the spool folder (``eventlog.writer.spool_write``).
"""
from __future__ import annotations

import json
import logging
import threading
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

from fastapi import Request
from fastapi.responses import JSONResponse

LOG = logging.getLogger("agentscope_hub.memory_api")

# The reason that the Dream route gives for a session that it keeps.
NOT_IN_LOG = "event log has not got this session"
WRITER_DOWN = "event log writer did not answer"
LISTENER_TIMEOUT = 1.0
FLUSH_TIMEOUT = 30.0
HEALTH_TIMEOUT = 1.0


def _config() -> dict:
    from eventlog import load_config
    return load_config()


def _db() -> str:
    return _config()["db"]


def _pick(data: dict, *names: str, default=None):
    for name in names:
        value = data.get(name)
        if value not in (None, ""):
            return value
    return default


# ---------------------------------------------------------------------------
# Writes to the writer service
# ---------------------------------------------------------------------------
def append_events(events: list[dict], timeout: float = LISTENER_TIMEOUT) -> dict:
    """POST events to the writer. When the writer does not answer, spool them.

    Returns ``{"ids": [...]}`` and the writer counts, ``{"spooled": path}``, or
    ``{"error": text}`` when the writer refused the events (a spool would not help)."""
    from eventlog.writer import AppendError, post_append, spool_write

    try:
        return post_append(events, timeout=timeout)
    except AppendError as exc:
        LOG.warning("memory: the writer refused %d events: %s", len(events), exc)
        return {"error": str(exc)}
    except OSError as exc:
        try:
            path = spool_write(events)
        except OSError as spool_exc:
            LOG.warning("memory: %d events are lost (writer: %s; spool: %s)", len(events),
                        type(exc).__name__, type(spool_exc).__name__)
            return {"error": f"{WRITER_DOWN}; the spool failed: {spool_exc}"}
        return {"spooled": str(path), "reason": f"{WRITER_DOWN}: {exc}"}


def append_in_thread(events: list[dict], timeout: float = LISTENER_TIMEOUT) -> threading.Thread:
    """``append_events`` in a daemon thread: the caller never waits."""
    thread = threading.Thread(target=append_events, args=(events, timeout), name="eventlog-append", daemon=True)
    thread.start()
    return thread


def flush(source: str = "hub", timeout: float = FLUSH_TIMEOUT) -> dict:
    """Make the writer run one pass of a capture source now (``POST /flush``).

    Raise ``OSError`` when the writer does not answer or refuses."""
    from eventlog.writer import read_token

    config = _config()
    token = read_token(config["token_file"])
    if not token:
        raise OSError(f"no write token in {config['token_file']}")
    request = urllib.request.Request(
        config["url"].rstrip("/") + "/flush", data=json.dumps({"source": source}).encode("utf-8"), method="POST",
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read())
    except urllib.error.HTTPError as exc:
        raise OSError(f"flush refused ({exc.code}): {exc.read().decode('utf-8', 'replace')[:300]}") from exc
    except ValueError as exc:
        raise OSError(f"flush answer is not JSON: {exc}") from exc


# ---------------------------------------------------------------------------
# The Dream gate (design item g)
# ---------------------------------------------------------------------------
def dream_gate(hub_counts: dict[str, int], *, flush_fn: Callable[[], Any] | None = None,
               count_fn: Callable[[str], dict] | None = None) -> tuple[list[str], dict[str, str]]:
    """Split the sessions that Dream wants to remove into (removable, kept with a reason).

    ``hub_counts`` maps each session id to the number of its rows in the hub
    database. A session is removable only when the event log has at least as
    many distinct hub messages (``meta.msg_id``) for it. When the writer does
    not answer the flush, no session is removable."""
    if not hub_counts:
        return [], {}
    flush_fn = flush_fn or flush
    if count_fn is None:
        from eventlog import query

        def count_fn(session_id: str) -> dict:
            return query.session_count(_db(), session_id)
    try:
        result = flush_fn()
    except Exception as exc:  # noqa: BLE001 - any failure keeps every session
        reason = f"{WRITER_DOWN} ({type(exc).__name__}: {str(exc)[:200]})"
        return [], {session_id: reason for session_id in hub_counts}
    error = _flush_error(result)
    if error:
        return [], {session_id: f"{WRITER_DOWN} ({error})" for session_id in hub_counts}
    removable, kept = [], {}
    for session_id, wanted in hub_counts.items():
        try:
            row = count_fn(session_id)
            have = int(row.get("messages") or 0)
        except Exception as exc:  # noqa: BLE001
            kept[session_id] = f"{NOT_IN_LOG} ({type(exc).__name__}: {str(exc)[:200]})"
            continue
        if have >= int(wanted):
            removable.append(session_id)
        else:
            kept[session_id] = f"{NOT_IN_LOG} ({have} of {wanted} messages)"
    return removable, kept


def _flush_error(result: Any) -> str:
    """The error of a flush answer, or an empty text."""
    if not isinstance(result, dict):
        return "no flush result"
    if result.get("error"):
        return str(result["error"])[:200]
    inner = result.get("result")
    if isinstance(inner, dict) and inner.get("error"):
        return str(inner["error"])[:200]
    return ""


DREAM_PART_BYTES = 200 * 1024


def _split_lines(text: str, limit: int) -> list[str]:
    """Split ``text`` at line ends into parts of about ``limit`` bytes (one longer line stays whole)."""
    parts, current, size = [], [], 0
    for line in text.splitlines(keepends=True):
        length = len(line.encode("utf-8"))
        if current and size + length > limit:
            parts.append("".join(current))
            current, size = [], 0
        current.append(line)
        size += length
    if current:
        parts.append("".join(current))
    return parts or [text]


def dream_note_event(agent_name: str, agent_id: str, note_path, text: str) -> list[dict]:
    """The ``note`` events of one Dream note (``meta.topic='dream'``).

    A note above ``DREAM_PART_BYTES`` is split at line ends, so the writer text cap does not cut it.
    Part 0 keeps the plain key; part N has the key suffix ``#partN`` and ``meta.part``, ``meta.parts``.
    """
    from pathlib import Path

    name = Path(note_path).name
    chunks = _split_lines(text, DREAM_PART_BYTES)
    events = []
    for number, chunk in enumerate(chunks):
        meta = {"topic": "dream", "origin": str(note_path), "agent_id": agent_id}
        if len(chunks) > 1:
            meta.update(part=number, parts=len(chunks))
        key = f"dream:{agent_name}:{name}" + (f"#part{number}" if number else "")
        events.append({"host": "hub", "session_id": f"dream:{agent_id}", "agent": agent_name, "kind": "note",
                       "role": "system", "content": chunk, "source_key": key, "meta": meta})
    return events


# ---------------------------------------------------------------------------
# AskUser questions and answers (design item d)
# ---------------------------------------------------------------------------
def question_events(kind: str, question) -> list[dict]:
    """The events of one QuestionBook change: ``asked``, ``answered`` or ``closed``."""
    meta = {"tag": question.tag, "agent_id": question.agent_id}
    if kind == "asked":
        lines = [question.text]
        if question.context:
            lines += ["", question.context]
        lines += [f"{index}. {option}" for index, option in enumerate(question.options, 1)]
        meta["options"] = list(question.options) or None
        event_kind, role, content = "question", "assistant", "\n".join(lines)
    elif kind == "answered":
        meta["source"] = question.answered_by
        event_kind, role, content = "answer", "user", question.answer or ""
    elif kind == "closed":
        meta["closed"] = question.answered_by
        event_kind, role, content = "answer", "system", f"No answer ({question.answered_by})."
    else:
        return []
    event = {"host": "hub", "session_id": question.session_id, "kind": event_kind, "role": role,
             "content": content, "source_key": f"hubq:{question.number}:{kind}",
             "meta": {k: v for k, v in meta.items() if v is not None}}
    if kind == "asked":
        event["ts"] = question.created_at
    return [event]


def question_listener(kind: str, question, post: Callable[[list[dict]], Any] = append_in_thread) -> None:
    """A ``QuestionBook`` listener. It never raises and never waits."""
    try:
        events = question_events(kind, question)
        if events:
            post(events)
    except Exception as exc:  # noqa: BLE001
        LOG.warning("memory: the question listener failed (%s)", type(exc).__name__)


def install_question_listener(book=None) -> None:
    """Add the listener to the shared ``QuestionBook`` once."""
    if book is None:
        from agentscope_hub import questions
        book = questions.BOOK
    if question_listener not in book.listeners:
        book.listeners.append(question_listener)


# ---------------------------------------------------------------------------
# Read routes (design item h)
# ---------------------------------------------------------------------------
def _health(db: str) -> dict:
    """The writer ``/health`` (lag of each source) when it answers, and the database facts."""
    from eventlog import query

    result: dict = {}
    try:
        result["database"] = query.health(db)
    except Exception as exc:  # noqa: BLE001
        result["database"] = {"error": f"{type(exc).__name__}: {exc}"}
    try:
        with urllib.request.urlopen(_config()["url"].rstrip("/") + "/health", timeout=HEALTH_TIMEOUT) as response:
            result["writer"] = json.loads(response.read())
    except (OSError, ValueError) as exc:
        result["writer"] = {"error": f"{WRITER_DOWN}: {type(exc).__name__}"}
    return result


def add_routes(api, db: str | None = None) -> None:
    """Add the ``/memory/*`` read routes to the AgentScope ``api`` app."""
    import asyncio

    def database() -> str:
        return db or _db()

    async def run(fn, data: dict) -> JSONResponse:
        from eventlog import query

        try:
            result = await asyncio.to_thread(fn, data)
        except (query.QueryError, TypeError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except Exception as exc:  # noqa: BLE001 - a missing database or a SQLite fault
            LOG.warning("memory: route failed: %s: %s", type(exc).__name__, exc)
            return JSONResponse({"error": f"{type(exc).__name__}: {exc}"}, status_code=500)
        return JSONResponse(result)

    async def body(request: Request) -> dict:
        try:
            data = await request.json()
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}

    def do_search(d: dict) -> dict:
        from eventlog import query
        return query.search(database(), _pick(d, "query", "q", default=""), mode=_pick(d, "mode", default="words"),
                            kind=d.get("kind"), host=d.get("host"), agent=d.get("agent"), team=d.get("team"),
                            project=d.get("project"), from_=_pick(d, "from", "since", "from_"),
                            to=_pick(d, "to", "until"), session_id=d.get("session_id"),
                            limit=_pick(d, "limit", "top_k", "max_results"))

    def do_read(d: dict) -> dict:
        from eventlog import query
        return query.read(database(), d.get("session_id"), from_seq=d.get("from_seq"), to_seq=d.get("to_seq"),
                          around_id=d.get("around_id"), revisions=bool(d.get("revisions")),
                          full=bool(d.get("full")), limit=d.get("limit"))

    def do_query(d: dict) -> dict:
        from eventlog import query
        return query.run_query(database(), d.get("sql", ""))

    def do_describe(_d: dict) -> dict:
        from eventlog import query
        return query.describe(database())

    def do_sessions(d: dict) -> dict:
        from eventlog import query
        return query.list_sessions(database(), from_=_pick(d, "from", "since"), to=_pick(d, "to", "until"),
                                   host=d.get("host"), agent=d.get("agent"), team=d.get("team"),
                                   project=d.get("project"), cursor=d.get("cursor"), limit=d.get("limit"))

    @api.post("/memory/search")
    async def memory_search(request: Request) -> JSONResponse:
        return await run(do_search, await body(request))

    @api.post("/memory/read")
    async def memory_read(request: Request) -> JSONResponse:
        return await run(do_read, await body(request))

    @api.post("/memory/query")
    async def memory_query(request: Request) -> JSONResponse:
        return await run(do_query, await body(request))

    @api.get("/memory/describe")
    async def memory_describe() -> JSONResponse:
        return await run(do_describe, {})

    @api.get("/memory/sessions")
    async def memory_sessions(request: Request) -> JSONResponse:
        return await run(do_sessions, dict(request.query_params))

    @api.get("/memory/health")
    async def memory_health() -> JSONResponse:
        return await run(lambda _d: _health(database()), {})
