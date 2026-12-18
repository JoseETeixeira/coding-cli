"""memory_query SQL safety (A4) and the read functions (search, read, list, describe)."""
from __future__ import annotations

import sqlite3

import pytest

from eventlog import query
from eventlog.query import QueryError, run_query


@pytest.fixture
def filled(writer, db, make_event):
    writer.append([
        make_event("please run the nav bake for map zero", ts="2026-12-01T10:00:00Z", agent="core", project="/p/a"),
        make_event("I edited eventlog/service.py and ran tests", kind="assistant_msg", ts="2026-12-01T10:01:00Z",
                   agent="core", project="/p/a"),
        make_event("ok", kind="tool_result", tool="Bash", ts="2026-12-01T10:02:00Z"),
        make_event("team ACK from manager", kind="team_msg", session="s2", host="hub", ts="2026-12-05T09:00:00Z",
                   agent="manager", team="t1"),
        make_event("old doc text about baking", kind="kb_doc", session="kb", key="kb:d:1",
                   meta={"kb": "game", "doc_key": "d"}),
        make_event("new doc text about baking", kind="kb_doc", session="kb", key="kb:d:2",
                   meta={"kb": "game", "doc_key": "d"}),
        make_event("hub reply v1 rev", kind="assistant_msg", session="h", key="h1",
                   meta={"msg_id": "m1", "revision": 1}),
        make_event("hub reply v2 rev", kind="assistant_msg", session="h", key="h2",
                   meta={"msg_id": "m1", "revision": 2}),
        make_event("100% done_now", kind="note", session="n"),
    ])
    return db


# --------------------------------------------------------------------------------------------- A4 refusals
ATTACKS = [
    ("attach", "ATTACH DATABASE '/tmp/x.db' AS x"),
    ("attach_in_select", "SELECT 1; ATTACH DATABASE '/tmp/x.db' AS x"),
    ("pragma", "PRAGMA writable_schema = ON"),
    ("pragma_function", "SELECT * FROM pragma_table_info('events')"),
    ("pragma_select", "SELECT * FROM pragma_database_list"),
    ("insert", "INSERT INTO events (ts) VALUES ('x')"),
    ("update", "UPDATE events SET content = 'x'"),
    ("delete", "DELETE FROM events"),
    ("create", "CREATE TABLE t (x)"),
    ("drop", "DROP TABLE events"),
    ("with_delete", "WITH x AS (SELECT 1) DELETE FROM events"),
    ("with_insert", "WITH x AS (SELECT 1) INSERT INTO sessions (session_id) SELECT * FROM x"),
    ("two_statements", "SELECT 1; SELECT 2"),
    ("two_statements_comment", "SELECT 1; /* c */ DELETE FROM events"),
    ("values", "VALUES (1)"),
    ("explain", "EXPLAIN SELECT 1"),
    ("vacuum", "VACUUM INTO '/tmp/copy.db'"),
    ("load_extension", "SELECT load_extension('/tmp/evil.so')"),
    ("readfile", "SELECT readfile('/etc/passwd')"),
    ("fts_insert", "INSERT INTO events_fts(events_fts) VALUES ('delete-all')"),
    ("ingest_state", "SELECT * FROM ingest_state"),
    ("prompt_shas", "SELECT * FROM prompt_shas"),
    ("blobs", "SELECT * FROM blobs"),
    ("blobs_subquery", "SELECT count(*) FROM (SELECT sha256 FROM blobs)"),
    ("blobs_cte", "WITH b AS (SELECT data FROM blobs) SELECT length(data) FROM b"),
    ("zeroblob", "SELECT zeroblob(500000000)"),
    ("randomblob", "SELECT randomblob(500000000)"),
    ("sqlite_compileoption", "SELECT sqlite_compileoption_used('ENABLE_FTS5')"),
    ("fts5_function", "SELECT fts5_source_id()"),
    ("comment_only", "-- just a comment"),
    ("empty", "   "),
]


@pytest.mark.parametrize("name,sql", ATTACKS, ids=[a[0] for a in ATTACKS])
def test_refused(filled, name, sql):
    with pytest.raises(QueryError):
        run_query(filled, sql)
    conn = sqlite3.connect(filled)
    assert conn.execute("SELECT count(*) FROM events").fetchone()[0] == 9
    assert conn.execute("SELECT count(*) FROM sqlite_master WHERE name = 't'").fetchone()[0] == 0
    conn.close()


def test_recursive_loop_stops_at_the_limit(filled):
    with pytest.raises(QueryError, match="interrupted"):
        run_query(filled, "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c) SELECT count(*) FROM c")


def test_cross_join_stops_at_the_limit(filled):
    sql = ("WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c WHERE x < 100000)"
           " SELECT count(*) FROM c a, c b")
    with pytest.raises(QueryError, match="interrupted"):
        run_query(filled, sql)


def test_sql_length_limit(filled):
    with pytest.raises(QueryError, match="longer"):
        run_query(filled, "SELECT 1 " + " " * 9000)


def test_expression_depth_and_compound_limits(filled):
    with pytest.raises(QueryError):
        run_query(filled, "SELECT " + "+".join(["1"] * 150))
    with pytest.raises(QueryError):
        run_query(filled, " UNION ALL ".join(["SELECT 1"] * 12))


def test_length_limit(filled):
    with pytest.raises(QueryError):
        run_query(filled, "WITH RECURSIVE c(s) AS (SELECT 'xxxxxxxxxx' UNION ALL SELECT s || s FROM c"
                          " WHERE length(s) < 4000000) SELECT max(length(s)) FROM c")


def test_row_and_byte_limits(filled):
    result = run_query(filled, "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c WHERE x < 500)"
                               " SELECT x FROM c")
    assert result["row_count"] == 100 and result["truncated"]
    result = run_query(filled, "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c WHERE x < 50)"
                               " SELECT printf('%.*c', 5000, 'y') FROM c")
    assert result["truncated"] and result["row_count"] < 15
    result = run_query(filled, "SELECT printf('%.*c', 20000, 'y')")
    assert result["cells_cut"] and len(result["rows"][0][0]) < 9000


def test_allowed_reads(filled):
    sql = """-- leading comment
    /* block */ SELECT e.id, bm25(events_fts) AS r, snippet(events_fts, 0, '[', ']', '…', 8) AS s,
      json_extract(e.meta, '$.kb') AS kb, e.meta ->> '$.doc_key' AS dk, upper(substr(e.ts, 1, 10)) AS day
    FROM events_fts JOIN events e ON e.id = events_fts.rowid WHERE events_fts MATCH 'baking' ORDER BY r;"""
    result = run_query(filled, sql)
    assert result["columns"] == ["id", "r", "s", "kb", "dk", "day"] and result["row_count"] == 3
    assert run_query(filled, "SELECT count(*) FROM kb_current")["rows"] == [[1]]
    assert run_query(filled, "SELECT rowid FROM events_tri WHERE content LIKE '%service.py%'")["rows"] == [[2]]
    assert run_query(filled, "SELECT value FROM json_each('[1,2]')")["rows"] == [[1], [2]]
    assert run_query(filled, "SELECT kind, count(*) FROM events GROUP BY kind ORDER BY 1")["row_count"] == 6
    assert run_query(filled, "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'events'")["rows"]
    assert run_query(filled, "SELECT x'0102'")["rows"] == [["<blob 2 bytes: 0102>"]]
    window = "SELECT id, row_number() OVER (PARTITION BY session_id ORDER BY seq) FROM events LIMIT 3"
    assert run_query(filled, window)["row_count"] == 3


def test_cte_names_are_allowed_but_not_hidden_tables(filled):
    assert run_query(filled, "WITH t AS (SELECT 2 AS x) SELECT count(*) FROM t")["rows"] == [[1]]
    with pytest.raises(QueryError):
        run_query(filled, "WITH t AS (SELECT * FROM ingest_state) SELECT count(*) FROM t")
    with pytest.raises(QueryError):
        run_query(filled, "SELECT * FROM (SELECT * FROM prompt_shas)")


def test_read_only_even_without_authorizer(filled):
    conn = query.connect_ro(filled)
    with pytest.raises(sqlite3.OperationalError):
        conn.execute("INSERT INTO sessions (session_id) VALUES ('x')")
    conn.close()


def test_missing_database_is_a_clear_error(tmp_path):
    with pytest.raises(QueryError, match="does not exist"):
        run_query(str(tmp_path / "none.sqlite"), "SELECT 1")


# ------------------------------------------------------------------------------------------ read functions
def test_search_words_filters_and_kb_current(filled):
    hits = query.search(filled, "bake")["hits"]
    kinds = sorted(h["kind"] for h in hits)
    assert kinds == ["kb_doc", "user_msg"]  # porter: bake ~ baking; only the current kb revision
    assert all("[" in h["snippet"] for h in hits)
    assert query.search(filled, "bake", kind="user_msg", agent="core")["hits"][0]["seq"] == 0
    assert query.search(filled, "bake", project="/p")["hits"][0]["kind"] == "user_msg"
    assert query.search(filled, "ACK", to="2026-12-02")["hits"] == []
    assert len(query.search(filled, "ACK", from_="2026-12-05")["hits"]) == 1


def test_search_words_fallbacks(filled):
    result = query.search(filled, "service.py")  # FTS5 syntax error -> quoted
    assert result["query_used"] == '"service.py"' and len(result["hits"]) == 1
    result = query.search(filled, "nav zebra")  # AND finds nothing -> OR
    assert result["query_used"] == '"nav" OR "zebra"' and len(result["hits"]) == 1
    assert query.search(filled, "zebra")["hits"] == []
    with pytest.raises(QueryError):
        query.search(filled, "x", kind="chat")


def test_search_substring(filled):
    result = query.search(filled, "VICE.PY", mode="substring")
    assert [h["id"] for h in result["hits"]] == [2] and "ser[vice.py]" in result["hits"][0]["snippet"]
    result = query.search(filled, "0% d", mode="substring")  # % is a LIKE wildcard: exact post-filter
    assert [h["kind"] for h in result["hits"]] == ["note"]
    assert query.search(filled, "e_n", mode="substring")["hits"][0]["kind"] == "note"
    with pytest.raises(QueryError, match="3 characters"):
        query.search(filled, "ab", mode="substring")


def test_read_window_revisions_and_around(filled):
    window = query.read(filled, "s1")
    assert [e["seq"] for e in window["events"]] == [0, 1, 2] and window["session"]["events"] == 3
    assert query.read(filled, "s1", from_seq=1, to_seq=1)["events"][0]["kind"] == "assistant_msg"
    assert [e["content"] for e in query.read(filled, "h")["events"]] == ["hub reply v2 rev"]
    assert len(query.read(filled, "h", revisions=True)["events"]) == 2
    around = query.read(filled, around_id=2)
    assert around["session"]["session_id"] == "s1" and 1 in [e["seq"] for e in around["events"]]


def test_read_output_limit_and_full(tmp_path, monkeypatch, make_event):
    from eventlog.writer import Writer
    origin = tmp_path / "t.jsonl"
    origin.write_text('{"a": 1}\n{"full": "' + "q" * 9000 + ' sk-abcdefghijklmnopqrstu"}\n')
    db = str(tmp_path / "events.sqlite")
    w = Writer(db)
    w.append([make_event("w" * 70000, kind="tool_result", session="big", meta={"origin": f"{origin}:9"})
              for _ in range(1)] + [make_event("v" * 4000, kind="assistant_msg", session="big") for _ in range(12)])
    w.close()
    window = query.read(db, "big")
    assert window["output_cut"] and sum(len(e["content"]) for e in window["events"]) < 33000
    full = query.read(db, "big", from_seq=0, to_seq=0, full=True)["events"][0]
    assert full["full_source"] == "origin_line" and full["origin_line"].startswith('{"full"')
    assert "[REDACTED]" in full["origin_line"]


def test_list_sessions_and_describe(filled):
    listed = query.list_sessions(filled, limit=2)
    assert len(listed["sessions"]) == 2 and listed["next_cursor"] == "2"
    rest = query.list_sessions(filled, cursor="2")
    assert len(rest["sessions"]) == 3 and rest["next_cursor"] is None
    assert [s["session_id"] for s in query.list_sessions(filled, host="hub")["sessions"]] == ["s2"]
    info = query.describe(filled)
    assert {"events", "sessions", "kb_current", "events_fts", "events_tri"} <= set(info["tables"])
    assert {k["kind"] for k in info["kinds"]} >= {"user_msg", "kb_doc", "note"}
    assert len(info["examples"]) == 6
    for example in info["examples"]:
        run_query(filled, example["sql"])  # every example query passes the safety rules
    assert query.session_count(filled, "h") == {"session_id": "h", "events": 2, "messages": 1,
                                                "last_ts": query.session_count(filled, "h")["last_ts"]}


CLAUDE_FULL = "/home/u/.claude/projects/p/0b1c/tool-results/toolu_01abc.txt"


def test_read_full_from_the_blob(writer, db, make_event):
    full = "".join(f"row {n:06d} of the full output\n" for n in range(12000))  # 360,000 bytes
    small = "head\n" + "m" * 70000 + "\ntail sk-abcdefghijklmnopqrstuvwx"
    writer.append([make_event("preview", kind="tool_result", session="c", meta={"full_path": CLAUDE_FULL},
                              full_text=full),
                   make_event("preview 2", kind="tool_result", session="c",
                              meta={"full_path": CLAUDE_FULL[:-5] + "2.txt"}, full_text=small)])
    plain = query.read(db, "c", from_seq=0, to_seq=0)["events"][0]
    assert plain["truncated"] == 1 and "full_source" not in plain and len(plain["content"]) < 32768 + 60
    first = query.read(db, "c", from_seq=0, to_seq=0, full=True)
    event = first["events"][0]
    assert event["full_source"] == "blob" and first["output_cut"]
    assert event["content"].startswith(full[:262144]) and event["content"].endswith("read from this seq]")
    second = query.read(db, "c", from_seq=1, to_seq=1, full=True)["events"][0]
    assert second["full_source"] == "blob" and second["content"] == small.replace("sk-abcdefghijklmnopqrstuvwx",
                                                                                  "[REDACTED]")


def test_search_ranks_tool_results_lower_without_a_kind_filter(monkeypatch, writer, db, make_event):
    writer.append([make_event("alpha beta gamma delta epsilon", kind="user_msg", session="r"),
                   make_event("alpha beta gamma", kind="tool_result", session="r")])
    monkeypatch.setenv("EVENTLOG_TOOL_RESULT_RANK_WEIGHT", "1")
    raw = query.search(db, "alpha beta")
    assert [h["kind"] for h in raw["hits"]] == ["tool_result", "user_msg"] and "kind_weight" not in raw
    monkeypatch.delenv("EVENTLOG_TOOL_RESULT_RANK_WEIGHT")
    weighted = query.search(db, "alpha beta")
    assert weighted["kind_weight"] == {"tool_result": 0.7}
    assert [h["kind"] for h in weighted["hits"]] == ["user_msg", "tool_result"]
    raw_tool = raw["hits"][0]["rank"]
    assert weighted["hits"][1]["rank"] == pytest.approx(raw_tool * 0.7)
    only_tools = query.search(db, "alpha beta", kind="tool_result")
    assert "kind_weight" not in only_tools and only_tools["hits"][0]["rank"] == pytest.approx(raw_tool)
    both = query.search(db, "alpha beta", kind="user_msg,tool_result")
    assert [h["kind"] for h in both["hits"]] == ["tool_result", "user_msg"]  # a kind filter: no weight
