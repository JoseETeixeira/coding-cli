"""Read side of the event log (design item c): list, search, read, safe SQL, describe, health.

Every function opens its own read-only connection (``mode=ro``, ``query_only``, ``trusted_schema=OFF``,
``SQLITE_DBCONFIG_DEFENSIVE``) and closes it at the end. Thus reads work also when the writer is stopped.
The hub (lane L3) imports this module for its ``/memory/*`` routes. The signatures are frozen.
"""
from __future__ import annotations

import json
import lzma
import os
import re
import sqlite3
import time
from pathlib import Path

from eventlog import load_config
from eventlog.redact import scrub_text
from eventlog.schema import KB_LATEST_REV, KINDS, READABLE, has_table

LIST_LIMIT = 50
SEARCH_LIMIT = 25
READ_LIMIT = 60
READ_CHARS = 32768
READ_FULL_CHARS = 262144
ORIGIN_LINE_BYTES = 4 * 1024 * 1024
QUERY_ROWS = 100
QUERY_BYTES = 65536
QUERY_SECONDS = 2.0
QUERY_STEPS = 10_000_000
QUERY_SQL_CHARS = 8192
QUERY_CELL_CHARS = 8192
READ_SECONDS = 10.0
SUBSTRING_SCAN = 5000
SUBSTRING_CANDIDATES = 20000
DESCRIBE_SECONDS = 30.0
DESCRIBE_CACHE_SECONDS = 600
SNIPPET_CHARS = 120


class QueryError(ValueError):
    """The request is not valid or SQLite refused it. The message is safe to show to the caller."""


def _db(db=None) -> str:
    return str(Path(db or load_config()["db"]).expanduser())


def connect_ro(db=None, timeout: float = READ_SECONDS) -> sqlite3.Connection:
    path = _db(db)
    if not os.path.exists(path):
        raise QueryError(f"the event log database does not exist: {path}")
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5.0, check_same_thread=False)
    conn.execute("PRAGMA query_only=ON")
    conn.execute("PRAGMA trusted_schema=OFF")
    conn.setconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE, True)
    deadline = time.monotonic() + timeout
    conn.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 100_000)
    return conn


def _ts_bound(value: str | None, end: bool) -> str | None:
    """Accept ``YYYY-MM-DD`` or ISO-8601. A date as ``to`` means the end of that day."""
    if not value:
        return None
    value = value.strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return value + ("T23:59:59.999Z" if end else "T00:00:00.000Z")
    from eventlog.writer import AppendError, utc_ts
    try:
        return utc_ts(value)
    except AppendError as exc:
        raise QueryError(str(exc)) from exc


def _filters(alias: str, *, kind=None, host=None, agent=None, team=None, project=None, from_=None, to=None,
             session_id=None) -> tuple[str, list]:
    where, params = [], []
    for column, value in (("kind", kind), ("host", host), ("agent", agent), ("team", team),
                          ("session_id", session_id)):
        if value:
            values = [v.strip() for v in value.split(",") if v.strip()] if isinstance(value, str) else list(value)
            if column == "kind":
                bad = [v for v in values if v not in KINDS]
                if bad:
                    raise QueryError(f"unknown kind {bad[0]!r}; kinds: {', '.join(KINDS)}")
            where.append(f"{alias}.{column} IN ({','.join('?' * len(values))})")
            params += values
    if project:
        where.append(f"({alias}.project = ? OR {alias}.project LIKE ?)")
        params += [project.rstrip("/"), project.rstrip("/") + "/%"]
    start, end = _ts_bound(from_, False), _ts_bound(to, True)
    if start:
        where.append(f"{alias}.ts >= ?")
        params.append(start)
    if end:
        where.append(f"{alias}.ts <= ?")
        params.append(end)
    return "".join(f" AND {w}" for w in where), params


def _limit(value, maximum: int) -> int:
    try:
        value = int(value) if value not in (None, "") else maximum
    except (TypeError, ValueError) as exc:
        raise QueryError("limit must be a number") from exc
    return max(1, min(value, maximum))


def _rows(cursor) -> list[dict]:
    names = [d[0] for d in cursor.description]
    return [dict(zip(names, row, strict=True)) for row in cursor.fetchall()]


def _meta(value):
    if not value:
        return None
    try:
        return json.loads(value)
    except ValueError:
        return value


# ------------------------------------------------------------------------------------------------ memory_list
def list_sessions(db=None, *, from_=None, to=None, host=None, agent=None, team=None, project=None, cursor=None,
                  limit=None) -> dict:
    """Sessions, newest first (by the last event), with a 160-character preview."""
    limit = _limit(limit, LIST_LIMIT)
    offset = int(cursor) if cursor and str(cursor).isdigit() else 0
    where, params = [], []
    for column, value in (("host", host), ("agent", agent), ("team", team)):
        if value:
            where.append(f"{column} = ?")
            params.append(value)
    if project:
        where.append("(project = ? OR project LIKE ?)")
        params += [project.rstrip("/"), project.rstrip("/") + "/%"]
    start, end = _ts_bound(from_, False), _ts_bound(to, True)
    if start:
        where.append("ended >= ?")
        params.append(start)
    if end:
        where.append("started <= ?")
        params.append(end)
    sql = ("SELECT session_id, host, agent, team, project, hub_session_id, started, ended, events, preview"
           " FROM sessions WHERE events > 0" + "".join(f" AND {w}" for w in where) +
           " ORDER BY ended DESC, session_id LIMIT ? OFFSET ?")
    conn = connect_ro(db)
    try:
        rows = _rows(conn.execute(sql, (*params, limit + 1, offset)))
    finally:
        conn.close()
    more = len(rows) > limit
    return {"sessions": rows[:limit], "next_cursor": str(offset + limit) if more else None}


# ---------------------------------------------------------------------------------------------- memory_search
_KB_FILTER = f" AND (e.kind != 'kb_doc' OR ({KB_LATEST_REV}) = json_extract(e.meta, '$.rev'))"
_HIT_COLUMNS = "e.id, e.ts, e.session_id, e.seq, e.kind, e.host, e.agent, e.team, e.project, e.tool"


def _quoted(query: str, joiner: str) -> str:
    tokens = re.findall(r"[^\s\"]+", query)
    return f" {joiner} ".join('"' + t.replace('"', '""') + '"' for t in tokens)


def _substring_snippet(content: str, needle: str) -> str:
    position = content.casefold().find(needle.casefold())
    if position < 0:
        return content[:2 * SNIPPET_CHARS]
    start = max(0, position - SNIPPET_CHARS)
    end = min(len(content), position + len(needle) + SNIPPET_CHARS)
    return (("…" if start else "") + content[start:position] + "[" + content[position:position + len(needle)] + "]"
            + content[position + len(needle):end] + ("…" if end < len(content) else ""))


def search(db=None, query: str = "", *, mode: str = "words", kind=None, host=None, agent=None, team=None,
           project=None, from_=None, to=None, session_id=None, limit=None) -> dict:
    """Full-text search. ``words``: porter FTS5 MATCH, bm25 order. ``substring``: trigram LIKE, newest first.

    In ``words`` mode with no ``kind`` filter, the bm25 rank of ``tool_result`` rows is multiplied by config
    ``tool_result_rank_weight`` (0.7; owner decision Q3). bm25 is negative, so a weight below 1 moves tool output
    down and gives the message recall back. The result has ``kind_weight`` when the weight applied.
    """
    query = (query or "").strip()
    if not query:
        raise QueryError("query is empty")
    limit = _limit(limit, SEARCH_LIMIT)
    filters, params = _filters("e", kind=kind, host=host, agent=agent, team=team, project=project, from_=from_,
                               to=to, session_id=session_id)
    conn = connect_ro(db)
    try:
        if mode == "substring":
            if len(query) < 3:
                raise QueryError("substring mode needs at least 3 characters")
            # The newest SUBSTRING_CANDIDATES trigram matches only; then the filters. Thus a filter that matches
            # nothing cannot make a scan of all matches.
            sql = (f"SELECT {_HIT_COLUMNS}, e.content FROM events e WHERE e.id IN (SELECT rowid FROM events_tri"
                   f" WHERE events_tri.content LIKE ? ORDER BY rowid DESC LIMIT {SUBSTRING_CANDIDATES})"
                   f"{filters}{_KB_FILTER} ORDER BY e.id DESC")
            try:
                cursor = conn.execute(sql, ("%" + query + "%", *params))
            except sqlite3.OperationalError as exc:
                raise QueryError(f"substring search failed: {exc}") from exc
            hits, scanned, folded = [], 0, query.casefold()
            names = [d[0] for d in cursor.description]
            while len(hits) < limit and scanned < SUBSTRING_SCAN:
                try:
                    batch = cursor.fetchmany(50)
                except sqlite3.OperationalError as exc:
                    raise QueryError(f"substring search stopped: {exc}; add filters") from exc
                if not batch:
                    break
                for row in batch:
                    scanned += 1
                    record = dict(zip(names, row, strict=True))
                    content = record.pop("content")
                    if folded in content.casefold():  # LIKE treats % and _ as wildcards; keep exact hits only
                        record["snippet"] = _substring_snippet(content, query)
                        hits.append(record)
                        if len(hits) >= limit:
                            break
            return {"mode": "substring", "query_used": query, "hits": hits,
                    "scan_limit_reached": scanned >= SUBSTRING_SCAN,
                    "note": f"the filters apply to the newest {SUBSTRING_CANDIDATES} text matches;"
                            " use more exact text to reach older events"}
        if mode != "words":
            raise QueryError("mode must be 'words' or 'substring'")
        weight = None if kind else float(load_config()["tool_result_rank_weight"])
        rank = "bm25(events_fts)" if weight in (None, 1.0) else (
            f"bm25(events_fts) * (CASE WHEN e.kind = 'tool_result' THEN {weight!r} ELSE 1.0 END)")
        extra = {"kind_weight": {"tool_result": weight}} if rank != "bm25(events_fts)" else {}
        sql = (f"SELECT {_HIT_COLUMNS}, {rank} AS rank,"
               f" snippet(events_fts, 0, '[', ']', '…', 32) AS snippet"
               f" FROM events_fts JOIN events e ON e.id = events_fts.rowid"
               f" WHERE events_fts MATCH ?{filters}{_KB_FILTER} ORDER BY rank LIMIT ?")
        attempts = [query, _quoted(query, "AND")]
        if len(re.findall(r"[^\s\"]+", query)) > 1:
            attempts.append(_quoted(query, "OR"))
        last_error, ran = None, None
        for attempt in dict.fromkeys(a for a in attempts if a):
            try:
                hits = _rows(conn.execute(sql, (attempt, *params, limit)))
            except sqlite3.OperationalError as exc:
                if "interrupted" in str(exc):
                    raise QueryError("search stopped at the time limit; add filters") from exc
                last_error = exc
                continue
            ran = attempt
            if hits:
                return {"mode": "words", "query_used": attempt, "hits": hits, **extra}
        if ran is None:
            raise QueryError(f"FTS5 query error: {last_error}")
        return {"mode": "words", "query_used": ran, "hits": [], **extra}
    finally:
        conn.close()


# ------------------------------------------------------------------------------------------------ memory_read
def _origin_line(origin: str) -> str | None:
    path, _, offset = origin.rpartition(":")
    if not path or not offset.isdigit() or not os.path.isfile(path):
        return None
    with open(path, "rb") as handle:
        handle.seek(int(offset))
        data = handle.readline(ORIGIN_LINE_BYTES)
    return scrub_text(data.decode("utf-8", "replace"))[0]


def _blob_text(conn: sqlite3.Connection, sha: str, chars: int) -> str | None:
    """The first ``chars`` characters (or a little less) of a blob. Only that part is decompressed."""
    row = conn.execute("SELECT codec, data FROM blobs WHERE sha256 = ?", (sha,)).fetchone()
    if not row or row[0] != "lzma":
        return None
    decompressor = lzma.LZMADecompressor()
    data = decompressor.decompress(row[1], max_length=chars * 4)
    if decompressor.eof or len(data) < chars * 4:
        return data.decode("utf-8", "replace")
    return data.decode("utf-8", "ignore")[:chars]


def read(db=None, session_id: str | None = None, *, from_seq=None, to_seq=None, around_id=None, revisions=False,
         full=False, limit=None) -> dict:
    """A verbatim window of one session in ``seq`` order.

    ``full=true``: a cut event (``truncated=1``) with ``meta.blob_sha256`` gets its full text from ``blobs``
    (``full_source`` "blob"). Other cut events get the original line at ``meta.origin`` when the file still
    exists (``full_source`` "origin_line"), else ``full_source`` "missing".
    """
    limit = _limit(limit, READ_LIMIT)
    conn = connect_ro(db)
    try:
        if around_id not in (None, ""):
            row = conn.execute("SELECT session_id, seq FROM events WHERE id = ?", (int(around_id),)).fetchone()
            if not row:
                raise QueryError(f"no event with id {around_id}")
            session_id = row[0]
            low = max(0, row[1] - limit // 2)
            high = low + limit - 1
        else:
            if not session_id:
                raise QueryError("give session_id or around_id")
            low = int(from_seq) if from_seq not in (None, "") else 0
            high = int(to_seq) if to_seq not in (None, "") else low + limit - 1
        revision_filter = "" if revisions else (
            " AND NOT (json_extract(e.meta, '$.msg_id') IS NOT NULL AND EXISTS (SELECT 1 FROM events x"
            " WHERE x.session_id = e.session_id AND x.seq > e.seq"
            " AND json_extract(x.meta, '$.msg_id') = json_extract(e.meta, '$.msg_id')))")
        events = _rows(conn.execute(
            "SELECT e.id, e.ts, e.seq, e.kind, e.role, e.host, e.agent, e.team, e.project, e.tool, e.content,"
            " e.meta, e.redacted, e.truncated FROM events e WHERE e.session_id = ? AND e.seq BETWEEN ? AND ?"
            f"{revision_filter} ORDER BY e.seq LIMIT ?", (session_id, low, high, limit)))
        session = _rows(conn.execute("SELECT * FROM sessions WHERE session_id = ?", (session_id,)))
        blob_table = full and has_table(conn, "blobs")
        budget = READ_FULL_CHARS if full else READ_CHARS
        used, cut, out = 0, False, []
        for event in events:
            event["meta"] = _meta(event["meta"])
            if full and event["truncated"]:
                text = None
                sha = event["meta"].get("blob_sha256") if isinstance(event["meta"], dict) else None
                if blob_table and isinstance(sha, str):
                    text = _blob_text(conn, sha, max(1, budget - used) + 1)
                if text is not None:
                    event["content"], event["full_source"] = text, "blob"
                else:
                    origin = (event["meta"] or {}).get("origin") if isinstance(event["meta"], dict) else None
                    line = _origin_line(origin) if isinstance(origin, str) else None
                    event["full_source"] = "origin_line" if line is not None else "missing"
                    if line is not None:
                        event["origin_line"] = line
            size = len(event["content"]) + len(event.get("origin_line", ""))
            if used + size > budget:
                room = max(0, budget - used)
                event["content"] = event["content"][:room] + "\n[memory_read: output limit; read from this seq]"
                event.pop("origin_line", None)
                out.append(event)
                cut = True
                break
            used += size
            out.append(event)
        next_seq = out[-1]["seq"] + (0 if cut else 1) if out else None
        return {"session": session[0] if session else None, "events": out, "output_cut": cut,
                "next_seq": next_seq}
    finally:
        conn.close()


# ----------------------------------------------------------------------------------------------- memory_query
SAFE_FUNCTIONS = frozenset("""
abs avg char coalesce concat concat_ws count format glob group_concat hex if ifnull iif instr length like
likelihood likely lower ltrim max min nullif octet_length printf quote random replace round rtrim sign
string_agg substr substring sum total trim typeof unhex unicode unlikely upper
date time datetime julianday unixepoch strftime timediff
json json_array json_array_length json_extract json_insert json_object json_patch json_quote json_remove
json_replace json_set json_type json_valid json_group_array json_group_object json_each json_tree
jsonb jsonb_array jsonb_extract jsonb_object -> ->>
row_number rank dense_rank percent_rank cume_dist ntile lag lead first_value last_value nth_value
median percentile percentile_cont percentile_disc
bm25 snippet highlight match
""".split())
_ALLOWED_PRAGMAS = frozenset({"data_version"})  # FTS5 reads it on its own when a MATCH runs


def _authorizer(blocked: frozenset):
    """Allow SELECT, reads of the readable tables (and of CTE and subquery names) and the safe functions.

    SQLite also reports a READ for a CTE name, so the read rule blocks names, not allows them: every real table or
    view that is not in ``READABLE``, every ``pragma_*`` table-valued function and every ``sqlite_*`` table except
    the schema table.
    """
    def check(action, arg1, arg2, database, trigger):
        if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_RECURSIVE):
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_READ:
            name = (arg1 or "").lower()
            if name in READABLE:
                return sqlite3.SQLITE_OK
            if name in blocked or name.startswith(("pragma_", "sqlite_")):
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_FUNCTION:
            return sqlite3.SQLITE_OK if (arg2 or "").lower() in SAFE_FUNCTIONS else sqlite3.SQLITE_DENY
        if action == sqlite3.SQLITE_PRAGMA and arg1 in _ALLOWED_PRAGMAS and arg2 is None:
            return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY
    return check


_LEADING = re.compile(r"\A(?:\s+|--[^\n]*(?:\n|\Z)|/\*.*?\*/)*", re.DOTALL)


def _cell(value):
    if isinstance(value, bytes):
        return f"<blob {len(value)} bytes: {value[:32].hex()}>"
    if isinstance(value, str) and len(value) > QUERY_CELL_CHARS:
        return value[:QUERY_CELL_CHARS] + f"…[cut {len(value) - QUERY_CELL_CHARS} chars]", True
    return value


def run_query(db=None, sql: str = "") -> dict:
    """Run one read-only SELECT or WITH statement with the limits of design item c."""
    if not isinstance(sql, str) or not sql.strip():
        raise QueryError("sql is empty")
    if len(sql) > QUERY_SQL_CHARS:
        raise QueryError(f"sql is longer than {QUERY_SQL_CHARS} characters")
    body = sql[_LEADING.match(sql).end():]
    if not re.match(r"(?i)(SELECT|WITH)\b", body):
        raise QueryError("only one SELECT or WITH statement is allowed")
    conn = connect_ro(db, timeout=QUERY_SECONDS)
    for limit, value in ((sqlite3.SQLITE_LIMIT_SQL_LENGTH, QUERY_SQL_CHARS),
                         (sqlite3.SQLITE_LIMIT_LENGTH, 1_000_000), (sqlite3.SQLITE_LIMIT_EXPR_DEPTH, 100),
                         (sqlite3.SQLITE_LIMIT_COMPOUND_SELECT, 8), (sqlite3.SQLITE_LIMIT_ATTACHED, 0),
                         (sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 32)):
        conn.setlimit(limit, value)
    started = time.monotonic()
    steps = [0]

    def progress():
        steps[0] += 10_000
        return 1 if steps[0] >= QUERY_STEPS or time.monotonic() - started > QUERY_SECONDS else 0

    blocked = frozenset(name.lower() for (name,) in conn.execute(
        "SELECT name FROM sqlite_master WHERE type IN ('table', 'view')")) - READABLE
    conn.set_progress_handler(progress, 10_000)
    conn.set_authorizer(_authorizer(blocked))
    try:
        cursor = conn.execute(sql)
        if cursor.description is None:
            raise QueryError("the statement returns no rows")
        columns = [d[0] for d in cursor.description]
        rows, size, truncated, cells_cut = [], 2, False, False
        while not truncated:
            batch = cursor.fetchmany(50)
            if not batch:
                break
            for raw in batch:
                row = []
                for value in raw:
                    value = _cell(value)
                    if isinstance(value, tuple):
                        value, cells_cut = value[0], True
                    row.append(value)
                encoded = len(json.dumps(row, ensure_ascii=False).encode("utf-8")) + 1
                if len(rows) >= QUERY_ROWS or size + encoded > QUERY_BYTES:
                    truncated = True
                    break
                rows.append(row)
                size += encoded
        return {"columns": columns, "rows": rows, "row_count": len(rows), "truncated": truncated,
                "cells_cut": cells_cut, "elapsed_ms": round((time.monotonic() - started) * 1000, 1)}
    except sqlite3.DatabaseError as exc:
        message = str(exc)
        if message == "interrupted":
            message = f"interrupted: the query passed the limit ({QUERY_SECONDS:g} s or {QUERY_STEPS} steps)"
        raise QueryError(message) from exc
    except sqlite3.ProgrammingError as exc:
        raise QueryError(str(exc)) from exc
    finally:
        conn.close()


# -------------------------------------------------------------------------------------------- memory_describe
EXAMPLES = [
    ("Last 20 events of one session",
     "SELECT seq, ts, kind, substr(content, 1, 200) FROM events WHERE session_id = 'SID' ORDER BY seq DESC LIMIT 20"),
    ("Word search with rank and snippet",
     "SELECT e.id, e.session_id, e.ts, snippet(events_fts, 0, '[', ']', '…', 16) FROM events_fts"
     " JOIN events e ON e.id = events_fts.rowid WHERE events_fts MATCH 'nav AND bake'"
     " ORDER BY bm25(events_fts) LIMIT 10"),
    ("Substring search for a path or an identifier (at least 3 characters)",
     "SELECT e.id, e.ts, e.session_id FROM events_tri JOIN events e ON e.id = events_tri.rowid"
     " WHERE events_tri.content LIKE '%service.py%' ORDER BY events_tri.rowid DESC LIMIT 20"),
    ("Events of each kind in each day of the last 7 days",
     "SELECT substr(ts, 1, 10) AS day, kind, count(*) FROM events WHERE ts >= date('now', '-7 days')"
     " GROUP BY day, kind ORDER BY day"),
    ("Latest notes, newest first", "SELECT id, ts, agent, json_extract(meta, '$.topic') AS topic,"
     " substr(content, 1, 300) FROM events WHERE kind = 'note' ORDER BY id DESC LIMIT 20"),
    ("Sessions of one agent, newest first",
     "SELECT session_id, host, started, ended, events, preview FROM sessions WHERE agent = 'manager'"
     " ORDER BY ended DESC LIMIT 20"),
]

_describe_cache: dict = {}


def describe(db=None) -> dict:
    """Tables, columns, kind and host values with counts, 2 samples of each kind, and 6 example queries."""
    path = _db(db)
    cached = _describe_cache.get(path)
    if cached and time.monotonic() - cached[0] < DESCRIBE_CACHE_SECONDS:
        return cached[1]
    conn = connect_ro(path, timeout=DESCRIBE_SECONDS)
    try:
        tables = {}
        for name in ("events", "sessions", "kb_current"):
            if has_table(conn, name):
                tables[name] = [f"{r[1]} {r[2]}".strip() for r in conn.execute(f"PRAGMA table_info({name})")]
        tables["events_fts"] = ["content (FTS5 porter unicode61; use MATCH, bm25(), snippet())"]
        tables["events_tri"] = ["content (FTS5 trigram, detail=none; use content LIKE '%text%'; no phrase MATCH)"]
        kinds = []
        for kind, count in conn.execute("SELECT kind, count(*) FROM events GROUP BY kind ORDER BY 2 DESC"):
            samples = _rows(conn.execute(
                "SELECT id, ts, session_id, host, agent, substr(content, 1, 200) AS content FROM events"
                " WHERE kind = ? ORDER BY ts DESC LIMIT 2", (kind,)))
            kinds.append({"kind": kind, "events": count, "samples": samples})
        hosts = _rows(conn.execute("SELECT host, count(*) AS sessions, sum(events) AS events FROM sessions"
                                   " WHERE events > 0 GROUP BY host ORDER BY 3 DESC"))
    finally:
        conn.close()
    result = {
        "tables": tables, "kinds": kinds, "hosts": hosts,
        "notes": [
            "ts is UTC text 'YYYY-MM-DDTHH:MM:SS.mmmZ'; compare it as text or with date functions.",
            "meta is JSON text: use json_extract(meta, '$.key') or meta ->> '$.key'.",
            "truncated = 1: the content is a head + tail cut; meta.full_bytes and meta.full_sha256 give the original.",
            "memory_read full=true gives the full text of a cut Claude tool result (meta.blob_sha256).",
            "meta.images lists images (sha256, media_type, bytes); the content has a marker, not the image data.",
            "memory_search ranks tool_result rows with weight 0.7 when it has no kind filter.",
            "kb_current holds the current revision of each knowledge document (kind kb_doc).",
            "events is append-only: a later event can change an earlier fact. Look for later events.",
            f"memory_query limits: {QUERY_ROWS} rows, {QUERY_BYTES} bytes of JSON, {QUERY_SECONDS:g} s, one statement.",
        ],
        "examples": [{"title": t, "sql": s} for t, s in EXAMPLES],
    }
    _describe_cache[path] = (time.monotonic(), result)
    return result


# ---------------------------------------------------------------------------------------------- health, gate
def health(db=None) -> dict:
    path = _db(db)
    sizes = {suffix or "db": os.path.getsize(path + suffix) for suffix in ("", "-wal", "-shm")
             if os.path.exists(path + suffix)}
    result = {"db": path, "bytes": sum(sizes.values()), "files": sizes}
    conn = connect_ro(path)
    try:
        last = conn.execute("SELECT id, ts FROM events ORDER BY id DESC LIMIT 1").fetchone()
        result["events"] = last[0] if last else 0
        result["last_ts"] = last[1] if last else None
        result["sessions"] = conn.execute("SELECT count(*) FROM sessions").fetchone()[0]
    finally:
        conn.close()
    return result


def session_count(db=None, session_id: str = "") -> dict:
    """Event count, distinct hub message ids and the last ``ts`` of one session (the Dream gate)."""
    if not session_id:
        raise QueryError("session_id is required")
    conn = connect_ro(db)
    try:
        events, messages, last = conn.execute(
            "SELECT count(*), count(DISTINCT json_extract(meta, '$.msg_id')), max(ts) FROM events"
            " WHERE session_id = ?", (session_id,)).fetchone()
    finally:
        conn.close()
    return {"session_id": session_id, "events": events, "messages": messages, "last_ts": last}
