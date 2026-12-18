"""Schema and writer: append-only (A1), seq, idempotency, caps, kb revisions, state, concurrent writers."""
from __future__ import annotations

import base64
import hashlib
import json
import lzma
import multiprocessing
import sqlite3
import threading

import pytest

from eventlog import load_config
from eventlog.writer import AppendError, RateLimited, Writer, cap_text, split_parts, strip_images, utc_ts


def rows(db, sql, params=()):
    conn = sqlite3.connect(db)
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def test_update_and_delete_fail_append_only(writer, db, make_event):
    writer.append([make_event("first"), make_event("second")])
    conn = sqlite3.connect(db)
    for sql in ("UPDATE events SET content = 'x' WHERE id = 1", "DELETE FROM events WHERE id = 1",
                "DELETE FROM events", "UPDATE events SET ts = ts"):
        with pytest.raises(sqlite3.DatabaseError, match="append-only"):
            conn.execute(sql)
    conn.close()
    assert rows(db, "SELECT count(*) FROM events") == [(2,)]


def test_seq_and_idempotent_source_key(writer, db, make_event):
    batch = [make_event(f"m{i}", key=f"k{i}") for i in range(5)] + [make_event("other", session="s2", key="o1")]
    first = writer.append(batch)
    assert first["inserted"] == 6 and first["skipped"] == 0 and None not in first["ids"]
    again = writer.append(batch)
    assert again == {"inserted": 0, "skipped": 6, "ids": [None] * 6, "redacted": 0}
    assert rows(db, "SELECT seq FROM events WHERE session_id='s1' ORDER BY id") == [(i,) for i in range(5)]
    assert rows(db, "SELECT seq FROM events WHERE session_id='s2'") == [(0,)]
    writer.append([make_event("later", key="k9")])
    assert rows(db, "SELECT max(seq) FROM events WHERE session_id='s1'") == [(5,)]


def test_sessions_projection(writer, db, make_event):
    writer.append([make_event("  the   first\nprompt " * 30, ts="2026-12-10T10:00:00Z", agent="core", project="/p"),
                   make_event("answer", kind="assistant_msg", ts="2026-12-10T10:05:00+00:00")])
    (row,) = rows(db, "SELECT host, agent, project, started, ended, events, preview FROM sessions")
    assert row[:6] == ("claude_code", "core", "/p", "2026-12-10T10:00:00.000Z", "2026-12-10T10:05:00.000Z", 2)
    assert row[6].startswith("the first prompt the first") and len(row[6]) == 160
    writer.update_session("s1", hub_session_id="hub-1", team="t")
    assert rows(db, "SELECT hub_session_id, team FROM sessions") == [("hub-1", "t")]


def test_utc_ts_forms():
    assert utc_ts("2026-12-10T10:00:00-03:00") == "2026-12-10T13:00:00.000Z"
    assert utc_ts(1_765_000_000) == utc_ts(1_765_000_000_000)
    with pytest.raises(AppendError):
        utc_ts("yesterday")


def test_tool_result_cap_head_tail_marker(writer, db, make_event):
    assert load_config()["tool_result_cap"] == 65536  # owner decision Q3: 32 KiB + marker + 32 KiB
    body = "H" * 30000 + "é" * 10000 + "T" * 30000
    small = "s" * 65000
    writer.append([make_event(body, kind="tool_result", tool="Bash", meta={"origin": "/x/a.jsonl:42"}),
                   make_event(small, kind="tool_result")])
    (content, meta, truncated), (small_content, small_truncated) = (
        rows(db, "SELECT content, meta, truncated FROM events WHERE id = 1")[0],
        rows(db, "SELECT content, truncated FROM events WHERE id = 2")[0])
    meta = json.loads(meta)
    assert truncated == 1 and meta["full_bytes"] == len(body.encode())
    head, _, tail = content.partition("\n[eventlog: cut ")
    assert len(head.encode()) == 32768 and head.startswith("H" * 30000) and content.endswith("T" * 30000)
    assert len(tail.encode()) > 32768 and "origin=/x/a.jsonl:42]" in content and meta["full_sha256"] in content
    assert len(content.encode()) < 65536 + 200
    assert small_truncated == 0 and small_content == small


def test_cap_keeps_utf8_and_short_text():
    text = "ü" * 5000
    out, truncated, size, _ = cap_text(text, 4096)
    assert truncated and size == 10000 and out.encode("utf-8")  # no split character
    assert cap_text("short", 4096)[:2] == ("short", False)


def test_cap_is_a_config_value(monkeypatch, db, make_event):
    monkeypatch.setenv("EVENTLOG_TOOL_RESULT_CAP", "16384")
    assert load_config()["tool_result_cap"] == 16384
    w = Writer(db)
    w.append([make_event("x" * 10000, kind="tool_result"), make_event("y" * 20000, kind="tool_result")])
    w.close()
    assert rows(db, "SELECT truncated FROM events ORDER BY id") == [(0,), (1,)]


def test_other_kinds_use_text_cap(monkeypatch, db, make_event):
    monkeypatch.setenv("EVENTLOG_TEXT_CAP", "1000")
    w = Writer(db)
    w.append([make_event("a" * 5000, kind="assistant_msg"), make_event("b" * 900, kind="tool_call")])
    w.close()
    assert rows(db, "SELECT truncated FROM events ORDER BY id") == [(1,), (0,)]


CLAUDE_FULL = "/home/u/.claude/projects/p/0b1c/tool-results/toolu_01abc.txt"


def _png(size: int) -> tuple[str, bytes]:
    raw = bytes(range(256)) * (size // 256) + bytes(size % 256)
    return base64.b64encode(raw).decode("ascii"), raw


def test_full_text_goes_to_an_lzma_blob(writer, db, make_event):
    image, raw = _png(3000)
    full = ("line of output\n" * 9000 + "token=" + "abc123def456ghi\n" + "data:image/png;base64," + image
            + "\n" + "end of output\n" * 9000)
    event = make_event("<persisted-output>preview</persisted-output>", kind="tool_result", tool="Bash",
                       meta={"full_path": CLAUDE_FULL}, full_text=full)
    again = dict(event, source_key="test:again")
    result = writer.append([event, again])
    assert result["inserted"] == 2
    content, meta, truncated, redacted = rows(db, "SELECT content, meta, truncated, redacted FROM events"
                                                  " WHERE id = 1")[0]
    meta = json.loads(meta)
    assert truncated == 1 and redacted == 1 and content.startswith("line of output")
    assert "preview" not in content and content.endswith("end of output\n")
    assert f"origin={CLAUDE_FULL}]" in content
    assert meta["blob_sha256"] == meta["full_sha256"] and meta["blob_bytes"] == meta["full_bytes"]
    assert meta["images"] == [{"sha256": hashlib.sha256(raw).hexdigest(), "media_type": "image/png",
                               "bytes": 3000}]
    ((sha, codec, data, size),) = rows(db, "SELECT sha256, codec, data, bytes FROM blobs")  # one blob for both
    text = lzma.decompress(data).decode("utf-8")
    assert sha == meta["blob_sha256"] == hashlib.sha256(text.encode()).hexdigest() and codec == "lzma"
    assert size == len(text.encode()) and len(data) < size // 20
    assert "abc123def456ghi" not in text and "token=[REDACTED]" in text
    assert image[:40] not in text and "[eventlog: image image/png, 3000 bytes, base64 removed; sha256=" in text
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        rows(db, "DELETE FROM blobs")
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        rows(db, "UPDATE blobs SET bytes = 0")


def test_short_full_text_is_not_cut_but_has_a_blob(writer, db, make_event):
    writer.append([make_event("preview", kind="tool_result", meta={"full_path": "tool-results/x.txt"},
                              full_text="whole output")])
    content, meta, truncated = rows(db, "SELECT content, meta, truncated FROM events")[0]
    assert (content, truncated) == ("whole output", 0) and json.loads(meta)["blob_bytes"] == 12
    assert rows(db, "SELECT count(*) FROM blobs") == [(1,)]


@pytest.mark.parametrize("kind, meta, full_text", [
    ("user_msg", {"full_path": CLAUDE_FULL}, "x"),
    ("tool_result", {}, "x"),
    ("tool_result", {"full_path": "/home/u/.codex/sessions/rollout.jsonl"}, "x"),
    ("tool_result", {"full_path": "/home/u/tool-results/x.png"}, "x"),
    ("tool_result", {"full_path": CLAUDE_FULL}, 42),
])
def test_full_text_is_only_for_claude_tool_results_files(writer, db, make_event, kind, meta, full_text):
    with pytest.raises(AppendError, match="full_text"):
        writer.append([make_event("preview", kind=kind, meta=meta, full_text=full_text)])
    assert rows(db, "SELECT count(*) FROM events") == [(0,)]


def test_blob_max_bytes(monkeypatch, db, make_event):
    monkeypatch.setenv("EVENTLOG_BLOB_MAX_BYTES", "1000")
    w = Writer(db)
    w.append([make_event("preview", kind="tool_result", meta={"full_path": CLAUDE_FULL}, full_text="r" * 2000)])
    w.close()
    meta = json.loads(rows(db, "SELECT meta FROM events")[0][0])
    assert meta["blob_skipped"] == "2000 bytes is above blob_max_bytes" and "blob_sha256" not in meta
    assert rows(db, "SELECT count(*) FROM blobs") == [(0,)]


def test_image_runs_become_markers(writer, db, make_event):
    image, raw = _png(70000)
    jpeg, raw_jpeg = _png(10)
    text = (f'{{"type":"input_image","image_url":"data:image/png;base64,{image}"}} and '
            f"data:image/JPEG;base64,{jpeg} end. Code: 'data:image/png;base64,' + value")
    writer.append([make_event(text, kind="tool_result", meta={"images": [{"sha256": "s", "media_type": "image/gif",
                                                                          "bytes": 5}]}),
                   make_event("data:image/png;base64,AAAAA", kind="assistant_msg")])
    content, meta, truncated = rows(db, "SELECT content, meta, truncated FROM events WHERE id = 1")[0]
    meta = json.loads(meta)
    assert truncated == 0 and image[:20] not in content and jpeg not in content
    assert content.startswith('{"type":"input_image","image_url":"[eventlog: image image/png, 70000 bytes,')
    assert content.endswith("end. Code: 'data:image/png;base64,' + value")
    assert meta["images"] == [
        {"sha256": "s", "media_type": "image/gif", "bytes": 5},
        {"sha256": hashlib.sha256(raw).hexdigest(), "media_type": "image/png", "bytes": 70000},
        {"sha256": hashlib.sha256(raw_jpeg).hexdigest(), "media_type": "image/jpeg", "bytes": 10}]
    broken, broken_meta = rows(db, "SELECT content, meta FROM events WHERE id = 2")[0]
    assert "AAAAA" not in broken and json.loads(broken_meta)["images"][0]["bytes"] == 3
    assert strip_images("no images here") == ("no images here", [])


def test_reme_context_is_stripped_from_user_messages(writer, db, make_event):
    text = '<reme-context source="auto-recall">old notes</reme-context>\nreal prompt'
    writer.append([make_event(text), make_event(text, kind="tool_result")])
    assert rows(db, "SELECT content FROM events ORDER BY id") == [("real prompt",), (text,)]


def test_system_prompt_stored_once_per_sha(writer, db, make_event):
    writer.append([make_event("You are a helper." * 10, kind="system_prompt", session="a"),
                   make_event("You are a helper." * 10, kind="system_prompt", session="b")])
    (first, meta1), (second, meta2) = rows(db, "SELECT content, meta FROM events ORDER BY id")
    sha = json.loads(meta1)["system_prompt_sha"]
    assert first.startswith("You are") and json.loads(meta2)["system_prompt_sha"] == sha
    assert second == f"[system prompt sha256={sha}; first stored in event 1]"


def test_kb_parts_and_current_revision(monkeypatch, db, make_event):
    monkeypatch.setenv("EVENTLOG_KB_PART_BYTES", "100")
    w = Writer(db)
    w.append([make_event("v1 " * 80, kind="kb_doc", session="kb", key="kb:a:1", meta={"kb": "game", "doc_key": "a"}),
              make_event("other doc", kind="kb_doc", session="kb", key="kb:b:1", meta={"kb": "game", "doc_key": "b"})])
    current = rows(db, "SELECT json_extract(meta,'$.doc_key'), json_extract(meta,'$.part') FROM kb_current ORDER BY id")
    assert current == [("a", 0), ("a", 1), ("a", 2), ("b", None)]
    w.append([make_event("v2 text", kind="kb_doc", session="kb", key="kb:a:2", meta={"kb": "game", "doc_key": "a"})])
    assert rows(db, "SELECT content FROM kb_current WHERE json_extract(meta,'$.doc_key')='a'") == [("v2 text",)]
    w.append([make_event("", kind="kb_removed", session="kb", key="kb:b:rm", meta={"doc_key": "b"})])
    assert rows(db, "SELECT json_extract(meta,'$.doc_key') FROM kb_current") == [("a",)]
    w.close()
    assert "".join(split_parts("ab€" * 50, 7)) == "ab€" * 50


def test_invalid_event_stores_nothing(writer, db, make_event):
    with pytest.raises(AppendError, match="kind"):
        writer.append([make_event("ok"), make_event("bad", kind="chat")])
    with pytest.raises(AppendError, match="doc_key"):
        writer.append([make_event("doc", kind="kb_doc")])
    with pytest.raises(AppendError, match="source_key"):
        writer.append([{"host": "h", "session_id": "s", "kind": "note", "content": "x"}])
    assert rows(db, "SELECT count(*) FROM events") == [(0,)]


def test_state_is_written_with_the_events(writer, db, make_event):
    writer.append([make_event("a")], state=[{"source": "claude", "path": "/f.jsonl", "inode": 7, "offset": 120,
                                             "size": 120, "mtime": 1.5, "extra": {"line": 3}}])
    assert writer.get_state("claude", "/f.jsonl") == {"source": "claude", "path": "/f.jsonl", "inode": 7,
                                                      "offset": 120, "size": 120, "mtime": 1.5,
                                                      "extra": '{"line": 3}'}
    with pytest.raises(AppendError):
        writer.append([make_event("b"), make_event("c", kind="nope")],
                      state=[{"source": "claude", "path": "/f.jsonl", "offset": 999}])
    assert writer.get_state("claude", "/f.jsonl")["offset"] == 120


def test_note_rate_limit(writer, make_event):
    for i in range(20):
        writer.append([make_event(f"note {i}", kind="note", session="n", meta={"via": "memory_note"})])
    with pytest.raises(RateLimited):
        writer.append([make_event("one more", kind="note", session="n", meta={"via": "memory_note"})])
    writer.append([make_event("dream note", kind="note", session="n", meta={"topic": "dream"})])  # not memory_note


def test_trigram_like_uses_the_index(writer, db, make_event):
    writer.append([make_event("edit eventlog/service.py now")])
    plan = rows(db, "EXPLAIN QUERY PLAN SELECT rowid FROM events_tri WHERE content LIKE '%service.py%'")
    assert any("VIRTUAL TABLE INDEX" in str(r[-1]) and ":L" in str(r[-1]) for r in plan), plan
    assert rows(db, "SELECT rowid FROM events_tri WHERE content LIKE '%SERVICE.py%'") == [(1,)]


def test_large_batch_splits_into_transactions(writer, db, make_event):
    result = writer.append([make_event(f"m{i}") for i in range(1203)])
    assert result["inserted"] == 1203
    assert rows(db, "SELECT count(DISTINCT seq), min(seq), max(seq) FROM events") == [(1203, 0, 1202)]


def _process_writer(db: str, worker: int, count: int) -> None:
    w = Writer(db)
    for i in range(count):
        w.append([{"host": "codex", "session_id": f"shared-{i % 3}", "kind": "tool_call",
                   "content": f"proc {worker} event {i}", "source_key": f"p{worker}:{i}"}])
    w.close()


def test_concurrent_writers_threads_and_processes(writer, db):
    def thread_writer(n):
        for i in range(40):
            writer.append([{"host": "hub", "session_id": f"shared-{i % 3}", "kind": "team_msg",
                            "content": f"thread {n} event {i}", "source_key": f"t{n}:{i}"}])

    threads = [threading.Thread(target=thread_writer, args=(n,)) for n in range(4)]
    ctx = multiprocessing.get_context("spawn")
    procs = [ctx.Process(target=_process_writer, args=(db, n, 40)) for n in range(3)]
    for t in threads:
        t.start()
    for p in procs:
        p.start()
    for t in threads:
        t.join()
    for p in procs:
        p.join(60)
        assert p.exitcode == 0
    assert rows(db, "SELECT count(*), count(DISTINCT source_key) FROM events") == [(280, 280)]
    for session, count, low, high, distinct in rows(
            db, "SELECT session_id, count(*), min(seq), max(seq), count(DISTINCT seq) FROM events GROUP BY 1"):
        assert (low, high, distinct) == (0, count - 1, count), session
    assert rows(db, "SELECT sum(events) FROM sessions") == [(280,)]
    assert rows(db, "SELECT count(*) FROM events_fts WHERE events_fts MATCH 'event'") == [(280,)]
