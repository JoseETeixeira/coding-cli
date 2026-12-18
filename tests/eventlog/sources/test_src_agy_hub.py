"""agy conversation DBs (protobuf steps) and the hub DB tailer (messages, revisions, tasks)."""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from srcutil import count, rows  # noqa: E402


# ------------------------------------------------------------------------------------- a tiny protobuf encoder
def _varint(value: int) -> bytes:
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        out.append(byte | (0x80 if value else 0))
        if not value:
            return bytes(out)


def field(number: int, value) -> bytes:
    if isinstance(value, int):
        return _varint(number << 3) + _varint(value)
    data = value.encode("utf-8") if isinstance(value, str) else value
    return _varint(number << 3 | 2) + _varint(len(data)) + data


def msg(*fields: bytes) -> bytes:
    return b"".join(fields)


def step(step_type: int, seconds: int, body_field: int, body: bytes) -> bytes:
    meta = field(5, msg(field(1, msg(field(1, seconds), field(2, 500_000_000)))))
    return msg(field(1, step_type), field(4, 3), meta, field(body_field, body))


T0 = 1796000000  # 2026-11-29T...Z


def make_agy_db(path: Path, statuses=(3, 3, 3, 3, 3, 3)) -> None:
    steps = [
        step(14, T0, 19, msg(field(2, "Make an icon."), field(12, "file:///home/u/proj"))),
        step(15, T0 + 1, 20, msg(field(3, "thinking text, not stored"),
                                 field(7, msg(field(1, "call_1"), field(2, "run_command"),
                                              field(3, '{"CommandLine":"ls"}'))),
                                 field(7, msg(field(1, "call_2"), field(2, "view_file"),
                                              field(3, '{"AbsolutePath":"/a"}'))))),
        step(132, T0 + 2, 140, msg(field(1, msg(field(1, "CommandLine"), field(2, "ls"))),
                                   field(2, msg(field(1, "a.txt\nb.txt"))))),
        step(132, T0 + 3, 140, msg(field(2, msg(field(1, "contents of /a"))))),
        step(101, T0 + 4, 114, msg(field(1, "[Message] sender=x content=Image ready."), field(3, "agent_message"))),
        step(15, T0 + 5, 20, msg(field(1, "The icon is ready."), field(3, "more thinking"))),
    ]
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE steps (idx integer PRIMARY KEY, step_type integer NOT NULL DEFAULT 0, status integer"
                 " NOT NULL DEFAULT 0, step_payload blob, step_format integer NOT NULL DEFAULT 0)")
    for idx, (payload, status) in enumerate(zip(steps, statuses, strict=True)):
        stype = [14, 15, 132, 132, 101, 15][idx]
        conn.execute("INSERT INTO steps (idx, step_type, status, step_payload) VALUES (?,?,?,?)",
                     (idx, stype, status, payload))
    conn.commit()
    conn.close()


def test_agy_decode_and_mapping(writer, db, tmp_path, no_map):
    from eventlog.sources.agy import AgySource
    root = tmp_path / "conversations"
    root.mkdir()
    make_agy_db(root / "conv-1.db")
    result = AgySource(writer, no_map, root=root).poll()
    assert result["files_read"] == 1
    events = rows(db, "SELECT * FROM events WHERE session_id = 'conv-1' ORDER BY seq")
    assert [(e["kind"], e["tool"]) for e in events] == [
        ("user_msg", None), ("tool_call", "run_command"), ("tool_call", "view_file"),
        ("tool_result", "run_command"), ("tool_result", "view_file"), ("team_msg", None), ("assistant_msg", None)]
    assert events[0]["content"] == "Make an icon." and events[0]["project"] == "/home/u/proj"
    assert events[3]["content"] == "a.txt\nb.txt"
    assert events[6]["content"] == "The icon is ready."
    assert not rows(db, "SELECT id FROM events WHERE content LIKE '%thinking%'")
    assert events[0]["ts"].startswith("2026-") and events[0]["host"] == "agy"
    assert events[1]["source_key"] == "agy:conv-1:1" and events[2]["source_key"] == "agy:conv-1:1:1"


def test_agy_waits_for_running_step_and_is_idempotent(writer, db, tmp_path, no_map):
    from eventlog.sources.agy import AgySource
    root = tmp_path / "conversations"
    root.mkdir()
    path = root / "conv-2.db"
    make_agy_db(path, statuses=(3, 3, 3, 1, 3, 3))  # step 3 still runs
    source = AgySource(writer, no_map, root=root)
    source.poll()
    assert count(db) == 4  # steps 0..2
    conn = sqlite3.connect(path)
    conn.execute("UPDATE steps SET status = 3 WHERE idx = 3")
    conn.commit()
    conn.close()
    source.poll()
    assert count(db) == 7
    assert source.poll()["added"] == 0
    writer.conn.execute("DELETE FROM ingest_state")
    again = AgySource(writer, no_map, root=root).poll()
    assert again["added"] == 0 and count(db) == 7


def test_agy_stale_conversation_reads_all_steps(writer, db, tmp_path, no_map):
    from eventlog.sources.agy import AgySource
    root = tmp_path / "conversations"
    root.mkdir()
    path = root / "conv-3.db"
    make_agy_db(path, statuses=(3, 3, 3, 1, 3, 3))
    old = time.time() - 3600
    os.utime(path, (old, old))
    AgySource(writer, no_map, root=root).poll()
    assert count(db) == 7


def test_agy_real_payload_shape_is_tolerated(writer, tmp_path, no_map):
    from eventlog.sources.agy import decode, map_step
    assert map_step("c", 0, 15, b"\xff\xff\xff", []) == []  # not protobuf: no event, no error
    assert decode(field(1, 7) + field(2, "x")) == [(1, 0, 7), (2, 2, b"x")]


# ------------------------------------------------------------------------------------------------------ hub DB
def make_hub_db(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE messages (session_id TEXT NOT NULL, msg_id TEXT NOT NULL, created_at DATETIME NOT NULL,
          payload JSON NOT NULL, PRIMARY KEY (session_id, msg_id));
        CREATE TABLE sessions (user_id TEXT, agent_id TEXT, source TEXT, source_schedule_id TEXT, team_id TEXT,
          id TEXT PRIMARY KEY, created_at DATETIME, updated_at DATETIME, payload JSON NOT NULL);
        CREATE TABLE agents (user_id TEXT, source TEXT, id TEXT PRIMARY KEY, created_at DATETIME,
          updated_at DATETIME, payload JSON NOT NULL);
        CREATE TABLE teams (user_id TEXT, session_id TEXT, id TEXT PRIMARY KEY, created_at DATETIME,
          updated_at DATETIME, payload JSON NOT NULL);
    """)
    conn.execute("INSERT INTO agents VALUES ('owner','x','ag1','t','t',?)",
                 (json.dumps({"data": {"id": "ag1", "name": "batman"}}),))
    conn.execute("INSERT INTO teams VALUES ('owner','lead','team1','t','t',?)",
                 (json.dumps({"data": {"name": "reme-to-eventlog"}}),))
    tasks = {"state": {"tasks_context": {"tasks": [
        {"id": "1", "subject": "Write the tailers", "description": "Lane L2", "state": "pending", "owner": None,
         "created_at": "2026-12-10T04:00:00"}]}}}
    conn.execute("INSERT INTO sessions VALUES ('owner','ag1','team',NULL,'team1','s1','t','u1',?)",
                 (json.dumps(tasks),))
    conn.commit()
    return conn


def add_message(conn, mid: str, payload: dict, created="2026-12-10 07:00:00.000000") -> None:
    conn.execute("INSERT OR REPLACE INTO messages VALUES ('s1', ?, ?, ?)", (mid, created, json.dumps(payload)))
    conn.commit()


TEAMSAY = {"name": "sources", "role": "user", "created_at": "2026-12-10T04:00:00",
           "content": [{"type": "hint", "hint": "<team-message from=\"manager\">\nDo lane L2.\n</team-message>"}]}
OWNER = {"name": "owner", "role": "user", "created_at": "2026-12-10T04:01:00",
         "content": [{"type": "text", "text": "Approve the design."},
                     {"type": "hint",
                      "hint": [{"type": "text", "text": "<system-notification>done</system-notification>"}]}]}
REPLY = {"name": "sources", "role": "assistant", "created_at": "2026-12-10T04:02:00",
         "content": [{"type": "thinking", "thinking": "hidden"}, {"type": "text", "text": "Working."},
                     {"type": "tool_call", "id": "c1", "name": "TeamSay", "input": "{\"content\": \"ack\"}"},
                     {"type": "tool_result", "id": "c1", "name": "TeamSay",
                      "output": [{"type": "text", "text": "sent"}]}]}


def test_hub_messages_need_two_equal_polls(writer, db, tmp_path):
    from eventlog.sources.hub import HubSource
    conn = make_hub_db(tmp_path / "agentscope.db")
    add_message(conn, "m1", TEAMSAY)
    add_message(conn, "m2", OWNER)
    add_message(conn, "m3", dict(REPLY, content=REPLY["content"][:2]))  # a running reply
    source = HubSource(writer, db=tmp_path / "agentscope.db")
    first = source.poll()
    assert first["added"] == 1  # only the task: messages need a second equal poll
    add_message(conn, "m3", REPLY)  # the reply grew
    second = source.poll()
    assert second["added"] == 2  # m1 and m2; m3 changed
    third = source.poll()
    assert third["added"] == 1  # m3 is stable now
    events = rows(db, "SELECT * FROM events WHERE session_id = 's1' AND kind != 'task' ORDER BY seq")
    by_msg = {json.loads(e["meta"])["msg_id"]: e for e in events}
    assert by_msg["m1"]["kind"] == "team_msg" and json.loads(by_msg["m1"]["meta"])["from"] == "manager"
    assert by_msg["m1"]["host"] == "hub"
    assert by_msg["m2"]["kind"] == "user_msg" and by_msg["m2"]["host"] == "web"
    assert by_msg["m2"]["content"] == "Approve the design.\n<system-notification>done</system-notification>"
    reply = by_msg["m3"]
    assert reply["kind"] == "assistant_msg" and "hidden" not in reply["content"]
    assert "[tool_call TeamSay]" in reply["content"] and "[tool_result TeamSay] sent" in reply["content"]
    assert reply["agent"] == "sources" and reply["team"] == "reme-to-eventlog"
    assert json.loads(reply["meta"])["team_id"] == "team1"
    # Payload times are local: 04:02 local -> UTC by the machine zone.
    assert reply["ts"].endswith("Z")
    assert source.poll()["added"] == 0


def test_hub_revision_and_restart_idempotent(writer, db, tmp_path):
    from eventlog.sources.hub import HubSource
    conn = make_hub_db(tmp_path / "agentscope.db")
    add_message(conn, "m1", OWNER)
    source = HubSource(writer, db=tmp_path / "agentscope.db")
    source.poll()
    source.poll()
    add_message(conn, "m1", dict(OWNER, content=[{"type": "text", "text": "Approve the design, with Q3 = 64 KiB."}]))
    source.poll()
    source.poll()
    revisions = rows(db, "SELECT content, meta FROM events WHERE kind = 'user_msg' ORDER BY id")
    assert len(revisions) == 2
    assert {json.loads(r["meta"])["msg_id"] for r in revisions} == {"m1"}
    before = count(db)
    fresh = HubSource(writer, db=tmp_path / "agentscope.db")  # a service restart: memory state is gone
    assert fresh.backfill()["added"] == 0 and count(db) == before


def test_hub_task_changes(writer, db, tmp_path):
    from eventlog.sources.hub import HubSource
    conn = make_hub_db(tmp_path / "agentscope.db")
    source = HubSource(writer, db=tmp_path / "agentscope.db")
    source.poll()
    task = rows(db, "SELECT * FROM events WHERE kind = 'task'")
    assert len(task) == 1 and task[0]["content"].startswith("[pending] Write the tailers")
    assert task[0]["agent"] == "batman" and task[0]["team"] == "reme-to-eventlog"
    tasks = {"state": {"tasks_context": {"tasks": [
        {"id": "1", "subject": "Write the tailers", "description": "Lane L2", "state": "completed",
         "owner": "sources", "created_at": "2026-12-10T04:00:00"}]}}}
    conn.execute("UPDATE sessions SET payload = ?, updated_at = 'u2' WHERE id = 's1'", (json.dumps(tasks),))
    conn.commit()
    source.poll()
    assert [r["content"].split("\n")[0] for r in rows(db, "SELECT content FROM events WHERE kind = 'task'"
                                                       " ORDER BY id")] == ["[pending] Write the tailers",
                                                                            "[completed] Write the tailers"]
    assert source.poll()["added"] == 0


EMPTY = {"name": "sources", "role": "assistant", "created_at": "2026-12-10T04:03:00", "content": []}


def test_hub_empty_message_gets_marker_event(writer, db, tmp_path):
    from eventlog.sources.hub import HubSource
    conn = make_hub_db(tmp_path / "agentscope.db")
    add_message(conn, "m1", OWNER)
    add_message(conn, "m2", EMPTY)  # "content": [] (no text)
    add_message(conn, "m3", dict(EMPTY, content=[{"type": "thinking", "thinking": "hidden"}]))  # no visible text
    source = HubSource(writer, db=tmp_path / "agentscope.db")
    source.poll()
    source.poll()
    events = rows(db, "SELECT * FROM events WHERE session_id = 's1' AND kind != 'task' ORDER BY seq")
    by_msg = {json.loads(e["meta"])["msg_id"]: e for e in events}
    assert set(by_msg) == {"m1", "m2", "m3"}  # one event for each hub message row
    for mid in ("m2", "m3"):
        event, meta = by_msg[mid], json.loads(by_msg[mid]["meta"])
        assert event["content"] == "[empty message]" and event["kind"] == "assistant_msg"
        assert meta["empty"] is True and meta["revision"] and event["source_key"].startswith(f"hub:s1:{mid}:")
        assert event["agent"] == "sources" and event["team"] == "reme-to-eventlog"
    assert "hidden" not in by_msg["m3"]["content"]
    assert "empty" not in json.loads(by_msg["m1"]["meta"])
    # The Dream gate count: distinct msg_id = hub message rows.
    from eventlog import query
    assert query.session_count(db, "s1")["messages"] == 3


def test_hub_empty_message_idempotent_and_revised(writer, db, tmp_path):
    from eventlog.sources.hub import HubSource
    conn = make_hub_db(tmp_path / "agentscope.db")
    add_message(conn, "m1", EMPTY)
    source = HubSource(writer, db=tmp_path / "agentscope.db")
    source.poll()
    source.poll()
    assert source.poll()["added"] == 0
    before = count(db)
    fresh = HubSource(writer, db=tmp_path / "agentscope.db")  # a service restart: memory state is gone
    assert fresh.backfill()["added"] == 0 and count(db) == before
    # The empty reply gets text later: a new revision with the text and no empty flag.
    add_message(conn, "m1", dict(EMPTY, content=[{"type": "text", "text": "Done."}]))
    source.poll()
    source.poll()
    revisions = rows(db, "SELECT content, meta FROM events WHERE kind = 'assistant_msg' ORDER BY id")
    assert [r["content"] for r in revisions] == ["[empty message]", "Done."]
    assert [json.loads(r["meta"]).get("empty") for r in revisions] == [True, None]


def test_hub_agent_senders_are_not_owner_text(writer, db, tmp_path):
    """agents_ask, agents_run_sop and legacy_import post under their own names, so the
    event log keeps them out of host 'web' (the owner's words that skill mining reads)."""
    from eventlog.sources.hub import HubSource
    conn = make_hub_db(tmp_path / "agentscope.db")
    senders = {"m1": "agent-ask", "m2": "agent-sop", "m3": "legacy-import", "m4": "owner", "m5": "user"}
    for mid, name in senders.items():
        add_message(conn, mid, dict(OWNER, name=name))
    source = HubSource(writer, db=tmp_path / "agentscope.db")
    source.poll()
    source.poll()
    events = rows(db, "SELECT host, meta FROM events WHERE kind = 'user_msg'")
    hosts = {json.loads(e["meta"])["name"]: e["host"] for e in events}
    assert hosts == {"agent-ask": "hub", "agent-sop": "hub", "legacy-import": "hub", "owner": "web", "user": "web"}
