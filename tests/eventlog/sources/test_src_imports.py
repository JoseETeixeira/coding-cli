"""Knowledge-base import, the questions listener, and the ``sources(writer)`` factory."""
from __future__ import annotations

import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from srcutil import count, rows  # noqa: E402


# ---------------------------------------------------------------------------------------------------------- kb
@dataclass
class Doc:
    name: str
    data: bytes
    content_type: str = "text/markdown"


def test_kb_revisions_and_removal(writer, db):
    from eventlog.sources.kb import KbSource
    docs = {"game": [Doc("OpenMU-Godot/a.md", b"# A\nfirst"), Doc("OpenMU-Godot/b.md", b"# B")],
            "engine": [Doc("HCdot/x.md", b"engine note")]}
    source = KbSource(writer, providers={kb: (lambda kb=kb: list(docs[kb])) for kb in docs})
    first = source.poll()
    assert first["added"] == 3 and first["game"]["changed_or_new"] == 2
    assert source.poll()["added"] == 0  # same text: nothing
    docs["game"] = [Doc("OpenMU-Godot/a.md", b"# A\nsecond")]  # a.md changed, b.md gone
    third = source.poll()
    assert third["game"]["changed_or_new"] == 1 and third["game"]["removed"] == 1
    current = rows(db, "SELECT content, json_extract(meta, '$.doc_key') AS k FROM kb_current ORDER BY k")
    assert [(r["k"], r["content"]) for r in current] == [("engine:HCdot/x.md", "engine note"),
                                                         ("game:OpenMU-Godot/a.md", "# A\nsecond")]
    docs["game"] = [Doc("OpenMU-Godot/a.md", b"# A\nfirst")]  # back to the first text: a new revision
    source.poll()
    current = rows(db, "SELECT content FROM kb_current WHERE json_extract(meta, '$.doc_key') = ?",
                   ("game:OpenMU-Godot/a.md",))
    assert [r["content"] for r in current] == ["# A\nfirst"]
    assert source.poll()["added"] == 0


def test_kb_failed_provider_removes_nothing(writer, db):
    from eventlog.sources.kb import KbSource
    state = {"fail": False}

    def game():
        if state["fail"]:
            raise RuntimeError("git fetch failed")
        return [Doc("OpenMU-Godot/a.md", b"text")]

    source = KbSource(writer, providers={"game": game})
    source.poll()
    state["fail"] = True
    result = source.poll()
    assert "error" in result["game"]
    assert rows(db, "SELECT count(*) AS n FROM events WHERE kind = 'kb_removed'")[0]["n"] == 0


def test_kb_large_document_parts(writer, db):
    from eventlog.sources.kb import KbSource
    writer.config["kb_part_bytes"] = 1000
    text = "".join(f"line {i}\n" for i in range(500)).encode()
    source = KbSource(writer, providers={"game": lambda: [Doc("big.md", text)]})
    source.poll()
    parts = rows(db, "SELECT json_extract(meta, '$.part') AS p FROM events WHERE kind = 'kb_doc' ORDER BY id")
    assert len(parts) > 1
    assert source.poll()["added"] == 0  # the part rows do not look like a change


# -------------------------------------------------------------------------------------------------- questions
@dataclass
class Question:
    number: int
    session_id: str
    agent_id: str
    text: str
    options: list = field(default_factory=list)
    context: str = ""
    created_at: float = 1796000000.0
    answer: str | None = None
    answered_by: str | None = None


def test_questions_events_and_spool(writer, db, isolated):
    from eventlog.sources import questions_spool
    q = Question(7, "hub-s1", "ag1", "Approve the design?", ["yes", "no"], "Design v2")
    asked = questions_spool.build_event("asked", q)
    assert asked["kind"] == "question" and asked["source_key"] == "hubq:7:asked"
    assert "Options:\n- yes\n- no" in asked["content"] and asked["meta"]["tag"] == "q7"
    q.answer, q.answered_by = "yes", "whatsapp"
    answered = questions_spool.build_event("answered", q)
    assert answered["kind"] == "answer" and answered["content"] == "yes"
    assert answered["meta"]["source"] == "whatsapp" and answered["meta"]["question"] == "Approve the design?"
    q2 = Question(8, "hub-s1", "ag1", "Restart now?")
    q2.answer, q2.answered_by = "", "timeout"
    closed = questions_spool.build_event("closed", q2)
    assert closed["content"] == "[closed: timeout]"
    assert questions_spool.build_event("other", q) is None

    def refuse(events, timeout):
        raise OSError("writer down")

    assert questions_spool.deliver([asked, answered, closed], post=refuse) == "spooled"
    spool = list((isolated / "spool").glob("*.jsonl"))
    assert len(spool) == 1
    from eventlog.service import Service
    service = Service(db, load_sources=False)
    try:
        assert service.drain_spool() == {"files": 1, "failed": 0}
    finally:
        service.stop()
    got = rows(db, "SELECT kind, source_key FROM events ORDER BY id")
    assert [g["source_key"] for g in got] == ["hubq:7:asked", "hubq:7:answered", "hubq:8:closed"]


def test_questions_listener_never_raises(monkeypatch):
    from eventlog.sources import questions_spool
    done = threading.Event()
    calls = []

    def fake_deliver(events, post=None, spool=None):
        calls.append(events)
        done.set()
        return "posted"

    monkeypatch.setattr(questions_spool, "deliver", fake_deliver)
    questions_spool.listener("asked", Question(1, "s", "a", "Q?"))
    assert done.wait(2) and calls[0][0]["kind"] == "question"
    questions_spool.listener("asked", object())  # a broken question object: no error to the hub


# ---------------------------------------------------------------------------------------------------- factory
def test_factory_contract(writer, monkeypatch):
    from eventlog.sources import ALL, selected, sources
    items = sources(writer)
    assert [s.name for s in items] == list(ALL)
    for item in items:
        assert callable(item.poll) and callable(item.backfill) and float(item.interval) > 0
    monkeypatch.setenv("EVENTLOG_SOURCES", "claude,codex")
    monkeypatch.setenv("EVENTLOG_SOURCES_DISABLE", "codex")
    assert selected() == ["claude"]
    monkeypatch.setenv("EVENTLOG_SOURCES", "nope")
    with pytest.raises(ValueError):
        selected()


def test_backfill_driver_runs_sources(db, fx, monkeypatch, capsys):
    """``python -m eventlog.backfill --source claude`` with the fixture root (no real home data)."""
    from eventlog import backfill
    from eventlog.sources import _common, claude
    monkeypatch.setattr(claude, "ROOT", fx / "claude/projects")
    monkeypatch.setattr(_common, "CLI_SESSIONS", fx / "no-cli-sessions")
    monkeypatch.setattr(_common, "HUB_DB", fx / "no-hub.db")
    backfill.main(["--source", "claude", "--db", db])
    out = capsys.readouterr().out
    assert '"source": "claude"' in out
    first = count(db)
    assert first > 0
    backfill.main(["--source", "claude", "--db", db])
    assert count(db) == first
