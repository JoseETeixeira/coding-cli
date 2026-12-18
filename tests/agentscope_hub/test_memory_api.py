"""The hub side of the event-log memory: Dream gate, AskUser listener, note event and /memory routes."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from agentscope_hub import memory_api
from agentscope_hub.questions import QuestionBook


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    """Each test gets its own scratch database, token, spool and a writer URL with no service."""
    for name in ("EVENTLOG_TOOL_RESULT_CAP", "EVENTLOG_TEXT_CAP", "EVENTLOG_AGENT", "EVENTLOG_HOST",
                 "EVENTLOG_SESSION"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("EVENTLOG_CONFIG", str(tmp_path / "no-config.json"))
    monkeypatch.setenv("EVENTLOG_DB", str(tmp_path / "events.sqlite"))
    monkeypatch.setenv("EVENTLOG_TOKEN_FILE", str(tmp_path / "token"))
    monkeypatch.setenv("EVENTLOG_SPOOL", str(tmp_path / "spool"))
    # Port 9 (discard) on loopback: nothing listens, so a post fails at once.
    monkeypatch.setenv("EVENTLOG_URL", "http://127.0.0.1:9")
    return tmp_path


@pytest.fixture
def writer(isolated):
    from eventlog.writer import Writer
    w = Writer(str(isolated / "events.sqlite"))
    yield w
    w.close()


def _hub_messages(writer, session_id: str, count: int) -> None:
    writer.append([{"host": "hub", "session_id": session_id, "kind": "user_msg", "content": f"message {n}",
                    "source_key": f"hub:{session_id}:m{n}:0", "meta": {"msg_id": f"m{n}"}}
                   for n in range(count)])


def _ok_flush():
    return {"source": "hub", "result": {"inserted": 0}}


# ---------------------------------------------------------------------------
# Dream gate
# ---------------------------------------------------------------------------
def test_gate_keeps_every_session_when_the_writer_does_not_answer(writer):
    _hub_messages(writer, "s1", 2)

    def down():
        raise OSError("connection refused")

    removable, kept = memory_api.dream_gate({"s1": 2, "s2": 0}, flush_fn=down)
    assert removable == []
    assert set(kept) == {"s1", "s2"}
    assert all(reason.startswith(memory_api.WRITER_DOWN) for reason in kept.values())


def test_gate_keeps_every_session_when_the_flush_reports_an_error(writer):
    _hub_messages(writer, "s1", 2)
    removable, kept = memory_api.dream_gate(
        {"s1": 2}, flush_fn=lambda: {"source": "hub", "result": {"error": "hub DB locked"}})
    assert removable == []
    assert "hub DB locked" in kept["s1"]


def test_gate_removes_only_sessions_that_the_log_has_complete(writer):
    _hub_messages(writer, "s1", 3)
    _hub_messages(writer, "s2", 1)
    removable, kept = memory_api.dream_gate({"s1": 3, "s2": 2, "s3": 1}, flush_fn=_ok_flush)
    assert removable == ["s1"]
    assert kept["s2"] == f"{memory_api.NOT_IN_LOG} (1 of 2 messages)"
    assert kept["s3"] == f"{memory_api.NOT_IN_LOG} (0 of 1 messages)"


def test_gate_counts_distinct_message_ids_not_revisions(writer):
    # Two revisions of one hub message are one message.
    writer.append([{"host": "hub", "session_id": "s1", "kind": "assistant_msg", "content": text,
                    "source_key": f"hub:s1:m0:{n}", "meta": {"msg_id": "m0", "revision": n}}
                   for n, text in enumerate(("draft", "final"))])
    removable, kept = memory_api.dream_gate({"s1": 2}, flush_fn=_ok_flush)
    assert removable == []
    assert "1 of 2" in kept["s1"]


def test_gate_with_no_sessions_does_not_flush():
    def never():
        raise AssertionError("no flush expected")

    assert memory_api.dream_gate({}, flush_fn=never) == ([], {})


def test_gate_keeps_a_session_when_the_database_is_missing():
    removable, kept = memory_api.dream_gate({"s1": 0}, flush_fn=_ok_flush)
    assert removable == []
    assert kept["s1"].startswith(memory_api.NOT_IN_LOG)


def test_gate_allows_an_empty_session(writer):
    _hub_messages(writer, "other", 1)
    assert memory_api.dream_gate({"empty": 0}, flush_fn=_ok_flush) == (["empty"], {})


def test_flush_without_a_token_raises_oserror():
    with pytest.raises(OSError):
        memory_api.flush()


# ---------------------------------------------------------------------------
# Writes: spool when the writer does not answer
# ---------------------------------------------------------------------------
def test_append_spools_when_the_writer_does_not_answer(isolated):
    (isolated / "token").write_text("secret\n")
    event = {"host": "hub", "session_id": "s1", "kind": "note", "content": "x", "source_key": "k1"}
    result = memory_api.append_events([event], timeout=0.5)
    assert "spooled" in result
    lines = Path(result["spooled"]).read_text().splitlines()
    assert json.loads(lines[0])["source_key"] == "k1"


def test_append_spools_when_there_is_no_token(isolated):
    event = {"host": "hub", "session_id": "s1", "kind": "note", "content": "x", "source_key": "k2"}
    result = memory_api.append_events([event], timeout=0.5)
    assert "spooled" in result
    assert "no write token" in result["reason"]


def test_append_reports_a_refusal_and_does_not_spool(isolated, monkeypatch):
    from eventlog import writer as writer_module

    def refuse(events, timeout=1.0):
        raise writer_module.AppendError("writer refused the events (400): bad kind")

    monkeypatch.setattr(writer_module, "post_append", refuse)
    result = memory_api.append_events([{"kind": "bad"}])
    assert result == {"error": "writer refused the events (400): bad kind"}
    assert not (isolated / "spool").exists()


def test_dream_note_event_is_stored_once(writer, tmp_path):
    note = tmp_path / "dreams" / "batman-20261210T120000Z.md"
    (event,) = memory_api.dream_note_event("batman", "agent-1", note, "# Dream\n\nlesson text\n")
    assert event["kind"] == "note" and event["meta"]["topic"] == "dream"
    assert event["source_key"] == "dream:batman:batman-20261210T120000Z.md"
    first = writer.append([event])
    second = writer.append([event])
    assert first["inserted"] == 1
    assert second["inserted"] == 0 and second["skipped"] == 1


def test_large_dream_note_is_split_and_stored_whole(writer, tmp_path):
    note = tmp_path / "dreams" / "batman-20261210T120000Z.md"
    text = "".join(f"Dream line {i} " + "x" * 80 + "\n" for i in range(4000))
    events = memory_api.dream_note_event("batman", "agent-1", note, text)
    assert len(events) > 1 and "".join(e["content"] for e in events) == text
    assert events[0]["source_key"] == "dream:batman:batman-20261210T120000Z.md"
    assert events[1]["source_key"].endswith("#part1") and events[1]["meta"]["parts"] == len(events)
    assert all(len(e["content"].encode()) <= memory_api.DREAM_PART_BYTES for e in events)
    writer.append(events)
    import sqlite3
    rows = sqlite3.connect(writer.db).execute(
        "SELECT content, truncated FROM events WHERE source_key LIKE 'dream:batman:%' ORDER BY id").fetchall()
    assert "".join(r[0] for r in rows) == text and not any(r[1] for r in rows)


# ---------------------------------------------------------------------------
# AskUser listener
# ---------------------------------------------------------------------------
def _book_with_listener():
    posted: list[list[dict]] = []
    book = QuestionBook()
    book.listeners.append(lambda kind, q: memory_api.question_listener(kind, q, post=posted.append))
    return book, posted


def test_question_answer_and_close_become_events(writer):
    book, posted = _book_with_listener()
    first = book.ask("sess-1", "agent-1", "Ship it?", ["yes", "no"], "draft ready")
    book.answer(first.tag, "yes", "whatsapp")
    second = book.ask("sess-1", "agent-1", "Restart now?")
    book.cancel(second, "timeout")
    events = [event for batch in posted for event in batch]
    assert [e["kind"] for e in events] == ["question", "answer", "question", "answer"]
    assert events[0]["content"] == "Ship it?\n\ndraft ready\n1. yes\n2. no"
    assert events[0]["meta"]["options"] == ["yes", "no"]
    assert events[1]["meta"]["source"] == "whatsapp" and events[1]["content"] == "yes"
    assert events[3]["meta"]["closed"] == "timeout"
    assert events[1]["source_key"] == f"hubq:{first.number}:answered"
    result = writer.append(events)
    assert result["inserted"] == 4


def test_a_failing_post_never_breaks_the_question():
    book = QuestionBook()

    def broken(_events):
        raise RuntimeError("boom")

    book.listeners.append(lambda kind, q: memory_api.question_listener(kind, q, post=broken))
    question = book.ask("s", "a", "Question?")
    assert book.answer(question.tag, "ok", "web") == "answered"


def test_install_question_listener_once():
    book = QuestionBook()
    memory_api.install_question_listener(book)
    memory_api.install_question_listener(book)
    assert book.listeners.count(memory_api.question_listener) == 1


def test_the_listener_posts_in_a_thread_and_spools(isolated):
    book = QuestionBook()
    memory_api.install_question_listener(book)
    book.ask("s", "a", "Question?")
    # The thread posts to a closed port, then writes the spool.
    import threading
    for thread in threading.enumerate():
        if thread.name == "eventlog-append":
            thread.join(5)
    spooled = list((isolated / "spool").glob("*.jsonl"))
    assert spooled and "hubq:" in spooled[0].read_text()


# ---------------------------------------------------------------------------
# /memory routes
# ---------------------------------------------------------------------------
@pytest.fixture
def client(writer, isolated):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    writer.append([
        {"host": "claude_code", "session_id": "cli-1", "kind": "user_msg", "content": "fix the ember shader",
         "source_key": "c:1", "project": "~/Desktop/OpenMU-Godot"},
        {"host": "hub", "session_id": "hub-1", "kind": "note", "content": "dream lesson about ember",
         "source_key": "c:2"},
    ])
    app = FastAPI()
    memory_api.add_routes(app, db=str(isolated / "events.sqlite"))
    return TestClient(app)


def test_search_route(client):
    data = client.post("/memory/search", json={"query": "ember", "limit": 5}).json()
    assert {hit["session_id"] for hit in data["hits"]} == {"cli-1", "hub-1"}


def test_search_route_rejects_an_empty_query(client):
    response = client.post("/memory/search", json={"query": ""})
    assert response.status_code == 400 and "empty" in response.json()["error"]


def test_read_route(client):
    data = client.post("/memory/read", json={"session_id": "cli-1"}).json()
    assert data["events"][0]["content"] == "fix the ember shader"


def test_query_route_is_read_only(client):
    ok = client.post("/memory/query", json={"sql": "SELECT count(*) AS n FROM events"}).json()
    assert ok["columns"] == ["n"] and ok["rows"] == [[2]]
    refused = client.post("/memory/query", json={"sql": "DELETE FROM events"})
    assert refused.status_code == 400


def test_describe_sessions_and_health_routes(client):
    assert "events" in json.dumps(client.get("/memory/describe").json())
    sessions = client.get("/memory/sessions", params={"host": "hub"}).json()
    assert [row["session_id"] for row in sessions["sessions"]] == ["hub-1"]
    health = client.get("/memory/health").json()
    assert health["database"]["events"] == 2
    assert memory_api.WRITER_DOWN in health["writer"]["error"]
