"""The single writer of the event log (design items a and b).

Interface for the capture sources (lane L2) and the hub (lane L3). It is frozen: change it only with the
manager's approval.

    w = Writer(db_path)                 # or Writer() for the configured database
    result = w.append(events, state=[...])
    # result = {"inserted": int, "skipped": int, "ids": [int | None, ...], "redacted": int}

One event is a dict:

    required: host, session_id, kind (one of schema.KINDS), content (str), source_key (stable origin id)
    optional: ts (ISO-8601 or epoch seconds; default now), agent, team, role, project, tool,
              meta (dict; JSON-serializable),
              full_text (str; kind tool_result only, with meta.full_path set to a Claude Code
              ``.../tool-results/<name>.txt`` path: the full output that the transcript gives only as a preview)
    ignored:  id, seq, redacted, truncated (the writer sets them)

``full_text`` (owner decision Q3): the writer uses it in place of ``content`` (the preview), so the event indexes
the head + tail of the full output. It also keeps the whole redacted text lzma-compressed in the ``blobs`` side
table and sets ``meta.blob_sha256`` and ``meta.blob_bytes``. ``memory_read full=true`` reads it. A text above
config ``blob_max_bytes`` gets no blob (``meta.blob_skipped``). Give it to an in-process ``Writer``: the HTTP
``/append`` body limit is 32 MiB. No other source may use ``full_text``.

Images: before redaction, the writer replaces each base64 ``data:image/...;base64,...`` run in ``content`` (and
in ``full_text``) with ``[eventlog: image <media type>, <n> bytes, base64 removed; sha256=...]`` and appends
``{sha256, media_type, bytes}`` to ``meta.images``. Sources must also put image blocks in ``meta.images``, not
in ``content``.

Meta keys that the writer reads: ``origin`` ("path:offset", shown in the cut marker and used by
``memory_read full=true``), ``doc_key`` (required for kb_doc and kb_removed), ``sha256`` (kb revision),
``msg_id`` and ``revision`` (hub messages), ``via`` ("memory_note" turns on the note rate limit), ``full_path``
(with ``full_text``), ``images`` (the writer appends to it).
Meta keys that the writer sets: ``full_bytes``, ``full_sha256`` (cut events), ``rev``, ``part``, ``parts``
(kb_doc), ``system_prompt_sha`` (system_prompt), ``images``, ``blob_sha256``, ``blob_bytes``, ``blob_skipped``.

``state`` is a list of ``ingest_state`` rows (dicts with ``source``, ``path``, ``inode``, ``offset``,
``size``, ``mtime``, ``extra``). The writer stores them in the same transaction as the last batch of events,
so a watermark never moves past events that are not stored.

Lock wait: every writer connection waits ``busy_timeout_seconds`` (config, default 60 s) for the SQLite write
lock. If ``BEGIN IMMEDIATE`` still fails with "database is locked" or "busy" (another process, for example a
backfill beside the service, holds the lock), ``append`` tries again with backoff until ``lock_retry_seconds``
(default 120 s) is used, then raises ``sqlite3.OperationalError``. Batches that committed before the error stay;
a repeat of the same call skips them by ``source_key``, so a caller can safely retry a failed call.

A duplicate ``source_key`` is skipped (capture is idempotent). The writer assigns ``seq`` as the next number
in the session, inside the write transaction. It runs ``redact.scrub_text`` on ``content`` and on each string
in ``meta``, and it applies the caps of design item a.
"""
from __future__ import annotations

import binascii
import hashlib
import json
import lzma
import os
import re
import secrets
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from eventlog import load_config
from eventlog.redact import scrub_obj, scrub_text, strip_injected
from eventlog.schema import KINDS, ensure_schema

BATCH_EVENTS = 500
BATCH_BYTES = 4 * 1024 * 1024
NOTE_LIMIT_PER_HOUR = 20
NOTE_MAX_BYTES = 8192
PREVIEW_CHARS = 160
PREVIEW_KINDS = frozenset({"user_msg", "team_msg", "note", "question", "task"})
BLOB_CODEC = "lzma"
BLOB_LZMA_PRESET = 3  # measured on 20 MB of tool-results text: ratio 7.8, 4.6 MB/s in, 260 MB/s out
FULL_PATH = re.compile(r"(?:^|/)tool-results/[^/]+\.txt$")
IMAGE_RUN = re.compile(r"data:(image/[A-Za-z0-9.+-]+);base64,([A-Za-z0-9+/]+={0,2})")


def is_lock_error(exc: BaseException) -> bool:
    """True for the SQLite "database is locked" / "database is busy" errors that a retry can clear."""
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    text = str(exc).lower()
    return "locked" in text or "busy" in text


class AppendError(ValueError):
    """An event is not valid. Nothing of the call is stored."""


class RateLimited(AppendError):
    """Too many ``memory_note`` events for one session in the last hour."""


def utc_ts(value=None) -> str:
    """Return ``YYYY-MM-DDTHH:MM:SS.mmmZ`` (UTC) for an ISO-8601 text, epoch seconds or milliseconds, or now."""
    if value is None or value == "":
        dt = datetime.now(timezone.utc)
    elif isinstance(value, (int, float)):
        seconds = value / 1000 if value > 1e11 else value
        dt = datetime.fromtimestamp(seconds, timezone.utc)
    elif isinstance(value, str):
        try:
            dt = datetime.fromisoformat(value.strip())
        except ValueError as exc:
            raise AppendError(f"ts is not ISO-8601: {value!r}") from exc
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
    else:
        raise AppendError(f"ts has an unknown type: {type(value).__name__}")
    dt = dt.astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def _char_cut(data: bytes, limit: int) -> int:
    """Return a cut index <= limit that does not split a UTF-8 character."""
    cut = min(limit, len(data))
    while 0 < cut < len(data) and (data[cut] & 0xC0) == 0x80:
        cut -= 1
    return cut


def cap_text(text: str, limit: int, origin: str | None = None) -> tuple[str, bool, int, str]:
    """Cut ``text`` to about ``limit`` bytes: head + marker + tail. Return (text, truncated, bytes, sha256)."""
    data = text.encode("utf-8")
    sha = hashlib.sha256(data).hexdigest()
    if len(data) <= limit:
        return text, False, len(data), sha
    half = max(limit // 2, 1)
    head_end = _char_cut(data, half)
    tail_start = len(data) - half
    while tail_start < len(data) and (data[tail_start] & 0xC0) == 0x80:
        tail_start += 1
    cut = tail_start - head_end
    marker = f"\n[eventlog: cut {cut} bytes; sha256={sha}; origin={origin or 'unknown'}]\n"
    out = data[:head_end].decode("utf-8") + marker + data[tail_start:].decode("utf-8")
    return out, True, len(data), sha


def split_parts(text: str, part_bytes: int) -> list[str]:
    """Split ``text`` into parts of at most ``part_bytes`` bytes on character boundaries."""
    data = text.encode("utf-8")
    if len(data) <= part_bytes:
        return [text]
    parts, start = [], 0
    while start < len(data):
        end = start + _char_cut(data[start:], part_bytes) if len(data) - start > part_bytes else len(data)
        if end <= start:  # a part size below one character: take one character
            end = start + 1
            while end < len(data) and (data[end] & 0xC0) == 0x80:
                end += 1
        parts.append(data[start:end].decode("utf-8"))
        start = end
    return parts


def strip_images(text: str) -> tuple[str, list[dict]]:
    """Replace each base64 ``data:image`` run with a marker. Return the new text and one dict for each image."""
    images: list[dict] = []
    if "base64," not in text:
        return text, images

    def marker(match: re.Match) -> str:
        media_type, data = match.group(1).lower(), match.group(2)
        try:
            raw = binascii.a2b_base64(data)
            size, sha = len(raw), hashlib.sha256(raw).hexdigest()
        except binascii.Error:
            size, sha = len(data) * 3 // 4, hashlib.sha256(data.encode("ascii")).hexdigest()
        images.append({"sha256": sha, "media_type": media_type, "bytes": size})
        return f"[eventlog: image {media_type}, {size} bytes, base64 removed; sha256={sha}]"

    return IMAGE_RUN.sub(marker, text), images


def _preview(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()[:PREVIEW_CHARS]


class Writer:
    """The one writer connection. Thread-safe: calls are serialized with a lock."""

    def __init__(self, db: str | os.PathLike | None = None, config: dict | None = None):
        self.config = dict(config or load_config())
        self.db = str(Path(db or self.config["db"]).expanduser())
        Path(self.db).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.busy_timeout = max(float(self.config.get("busy_timeout_seconds", 60.0)), 0.0)
        self.lock_retry = max(float(self.config.get("lock_retry_seconds", 120.0)), 0.0)
        self.lock_retries = 0  # BEGIN IMMEDIATE attempts that failed on a lock and were tried again
        self.conn = sqlite3.connect(self.db, isolation_level=None, check_same_thread=False,
                                    timeout=self.busy_timeout)
        self._set_busy(self.busy_timeout)
        for pragma in ("journal_mode=WAL", "synchronous=NORMAL", "foreign_keys=ON"):
            self.conn.execute(f"PRAGMA {pragma}")
        with self._lock:
            ensure_schema(self.conn)

    # ------------------------------------------------------------------------------------------------- append
    def append(self, events: list[dict], state: list[dict] | None = None) -> dict:
        prepared = [self._prepare(i, ev) for i, ev in enumerate(events)]
        rows = [row for group in prepared for row in group]
        batches, current, size = [], [], 0
        for row in rows:
            row_size = len(row["content"].encode("utf-8"))
            if current and (len(current) >= BATCH_EVENTS or size + row_size > BATCH_BYTES):
                batches.append(current)
                current, size = [], 0
            current.append(row)
            size += row_size
        batches.append(current)
        ids: list[int | None] = [None] * len(events)
        inserted = skipped = 0
        with self._lock:
            for number, batch in enumerate(batches):
                last = number == len(batches) - 1
                self._begin_immediate()
                try:
                    seqs: dict[str, int] = {}
                    sessions: dict[str, dict] = {}
                    for row in batch:
                        new_id = self._insert(row, seqs, sessions)
                        if new_id is None:
                            skipped += 1
                        else:
                            inserted += 1
                            if row["part"] == 0:
                                ids[row["index"]] = new_id
                    self._upsert_sessions(sessions)
                    if last:
                        for item in state or []:
                            self._set_state(item)
                    self.conn.execute("COMMIT")
                except BaseException:
                    self.conn.execute("ROLLBACK")
                    raise
        return {"inserted": inserted, "skipped": skipped, "ids": ids,
                "redacted": sum(r["redacted"] for r in rows)}

    def _set_busy(self, seconds: float) -> None:
        self.conn.execute(f"PRAGMA busy_timeout={max(int(seconds * 1000), 0)}")

    def _begin_immediate(self) -> None:
        """``BEGIN IMMEDIATE`` with the busy wait, then a bounded retry with backoff (total <= ``lock_retry``)."""
        deadline = time.monotonic() + self.lock_retry
        delay = 0.05
        try:
            while True:
                try:
                    self.conn.execute("BEGIN IMMEDIATE")
                    return
                except sqlite3.OperationalError as exc:
                    if not is_lock_error(exc):
                        raise
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise sqlite3.OperationalError(
                            f"{exc} (eventlog writer: no write lock after {self.lock_retry:g} s)") from exc
                    self.lock_retries += 1
                    pause = min(delay * (0.5 + secrets.randbelow(1000) / 1000), remaining)
                    time.sleep(pause)
                    delay = min(delay * 2, 2.0)
                    # The next busy wait must not pass the deadline.
                    self._set_busy(min(self.busy_timeout, max(deadline - time.monotonic(), 0.0)))
        finally:
            self._set_busy(self.busy_timeout)

    def _prepare(self, index: int, ev: dict) -> list[dict]:
        if not isinstance(ev, dict):
            raise AppendError(f"event {index}: not an object")
        for key in ("host", "session_id", "kind", "source_key"):
            if not isinstance(ev.get(key), str) or not ev[key].strip():
                raise AppendError(f"event {index}: {key} is required (non-empty text)")
        kind = ev["kind"]
        if kind not in KINDS:
            raise AppendError(f"event {index}: kind {kind!r} is not one of {', '.join(KINDS)}")
        content = ev.get("content")
        if not isinstance(content, str):
            raise AppendError(f"event {index}: content must be text")
        meta = ev.get("meta") or {}
        if isinstance(meta, str):
            try:
                meta = json.loads(meta)
            except ValueError as exc:
                raise AppendError(f"event {index}: meta is not JSON") from exc
        if not isinstance(meta, dict):
            raise AppendError(f"event {index}: meta must be an object")
        if kind in ("kb_doc", "kb_removed") and not meta.get("doc_key"):
            raise AppendError(f"event {index}: {kind} needs meta.doc_key")
        if kind == "note" and meta.get("via") == "memory_note" and len(content.encode("utf-8")) > NOTE_MAX_BYTES:
            raise AppendError(f"event {index}: a note is limited to {NOTE_MAX_BYTES} bytes")
        full_text = ev.get("full_text")
        if full_text is not None:
            if kind != "tool_result" or not isinstance(full_text, str):
                raise AppendError(f"event {index}: full_text must be text, and only a tool_result can have it")
            if not isinstance(meta.get("full_path"), str) or not FULL_PATH.search(meta["full_path"]):
                raise AppendError(f"event {index}: full_text needs meta.full_path = a Claude tool-results/*.txt path")
            content = full_text
        if kind == "user_msg":
            content = strip_injected(content)
        content, images = strip_images(content)
        if images:
            old = meta.get("images")
            meta["images"] = (old if isinstance(old, list) else []) + images
        content, redacted = scrub_text(content)
        meta, n = scrub_obj(meta)
        redacted += n
        base = {
            "index": index, "ts": utc_ts(ev.get("ts")), "host": ev["host"], "agent": ev.get("agent"),
            "team": ev.get("team"), "session_id": ev["session_id"], "kind": kind, "role": ev.get("role"),
            "project": ev.get("project"), "tool": ev.get("tool"), "redacted": redacted, "blob": None,
            "source_key": ev["source_key"], "part": 0, "prompt_sha": None,
        }
        origin = meta.get("origin") if isinstance(meta.get("origin"), str) else None
        if kind == "kb_doc":
            full = content.encode("utf-8")
            meta.setdefault("rev", meta.get("sha256") or hashlib.sha256(full).hexdigest())
            parts = split_parts(content, int(self.config["kb_part_bytes"]))
            rows = []
            for number, part in enumerate(parts):
                part_meta = dict(meta, part=number, parts=len(parts)) if len(parts) > 1 else meta
                key = ev["source_key"] if number == 0 else f"{ev['source_key']}#part{number}"
                rows.append(dict(base, content=part, meta=part_meta, truncated=0, source_key=key, part=number,
                                 redacted=redacted if number == 0 else 0))
            return rows
        if kind == "system_prompt":
            base["prompt_sha"] = hashlib.sha256(content.encode("utf-8")).hexdigest()
            meta["system_prompt_sha"] = base["prompt_sha"]
        limit = int(self.config["tool_result_cap"] if kind == "tool_result" else self.config["text_cap"])
        capped, truncated, full_bytes, sha = cap_text(content, limit, origin or meta.get("full_path"))
        if truncated:
            meta["full_bytes"], meta["full_sha256"] = full_bytes, sha
        if full_text is not None:
            if full_bytes <= int(self.config["blob_max_bytes"]):
                data = lzma.compress(content.encode("utf-8"), preset=BLOB_LZMA_PRESET)
                base["blob"] = (sha, BLOB_CODEC, data, full_bytes)
                meta["blob_sha256"], meta["blob_bytes"] = sha, full_bytes
            else:
                meta["blob_skipped"] = f"{full_bytes} bytes is above blob_max_bytes"
        return [dict(base, content=capped, meta=meta, truncated=int(truncated))]

    def _insert(self, row: dict, seqs: dict, sessions: dict) -> int | None:
        """Insert one row inside the open transaction. ``seqs`` and ``sessions`` live for one transaction."""
        c = self.conn
        meta = row["meta"]
        if meta.get("via") == "memory_note" and row["kind"] == "note":
            since = utc_ts(time.time() - 3600)
            count = c.execute("SELECT count(*) FROM events WHERE session_id = ? AND kind = 'note' AND ts >= ?",
                              (row["session_id"], since)).fetchone()[0]
            if count >= NOTE_LIMIT_PER_HOUR:
                raise RateLimited(f"session {row['session_id']} has {count} notes in the last hour "
                                  f"(limit {NOTE_LIMIT_PER_HOUR})")
        content = row["content"]
        if row["prompt_sha"]:
            first = c.execute("SELECT event_id FROM prompt_shas WHERE sha = ?", (row["prompt_sha"],)).fetchone()
            if first:
                content = f"[system prompt sha256={row['prompt_sha']}; first stored in event {first[0]}]"
        session_id = row["session_id"]
        seq = seqs.get(session_id)
        if seq is None:
            seq = c.execute("SELECT coalesce(max(seq), -1) + 1 FROM events WHERE session_id = ?",
                            (session_id,)).fetchone()[0]
        cur = c.execute(
            "INSERT INTO events (ts, host, agent, team, session_id, seq, kind, role, project, tool, content, meta,"
            " redacted, truncated, source_key) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
            " ON CONFLICT(source_key) DO NOTHING",
            (row["ts"], row["host"], row["agent"], row["team"], session_id, seq, row["kind"], row["role"],
             row["project"], row["tool"], content, json.dumps(meta, ensure_ascii=False) if meta else None,
             row["redacted"], row["truncated"], row["source_key"]))
        seqs[session_id] = seq
        if cur.rowcount != 1:
            return None
        seqs[session_id] = seq + 1
        new_id = cur.lastrowid
        if row["prompt_sha"] and not content.startswith("[system prompt sha256="):
            c.execute("INSERT OR IGNORE INTO prompt_shas (sha, event_id) VALUES (?, ?)", (row["prompt_sha"], new_id))
        if row["blob"] is not None:
            c.execute("INSERT OR IGNORE INTO blobs (sha256, codec, data, bytes) VALUES (?, ?, ?, ?)", row["blob"])
        item = sessions.get(session_id)
        if item is None:
            item = sessions[session_id] = {"host": row["host"], "agent": None, "team": None, "project": None,
                                           "started": row["ts"], "ended": row["ts"], "events": 0, "preview": None}
        for key in ("agent", "team", "project"):
            item[key] = item[key] or row[key]
        item["started"] = min(item["started"], row["ts"])
        item["ended"] = max(item["ended"], row["ts"])
        item["events"] += 1
        if item["preview"] is None and row["kind"] in PREVIEW_KINDS and row["part"] == 0:
            item["preview"] = _preview(content) or None
        return new_id

    def _upsert_sessions(self, sessions: dict) -> None:
        self.conn.executemany(
            "INSERT INTO sessions (session_id, host, agent, team, project, started, ended, events, preview)"
            " VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(session_id) DO UPDATE SET"
            " host = coalesce(sessions.host, excluded.host), agent = coalesce(sessions.agent, excluded.agent),"
            " team = coalesce(sessions.team, excluded.team), project = coalesce(sessions.project, excluded.project),"
            " started = min(coalesce(sessions.started, excluded.started), excluded.started),"
            " ended = max(coalesce(sessions.ended, excluded.ended), excluded.ended),"
            " events = sessions.events + excluded.events, preview = coalesce(sessions.preview, excluded.preview)",
            [(sid, i["host"], i["agent"], i["team"], i["project"], i["started"], i["ended"], i["events"],
              i["preview"]) for sid, i in sessions.items()])

    # ------------------------------------------------------------------------------------- writer projections
    def get_state(self, source: str, path: str) -> dict | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT source, path, inode, offset, size, mtime, extra FROM ingest_state WHERE source=? AND path=?",
                (source, path)).fetchone()
        if not row:
            return None
        return dict(zip(("source", "path", "inode", "offset", "size", "mtime", "extra"), row, strict=True))

    def set_state(self, item: dict) -> None:
        with self._lock:
            self._set_state(item)

    def _set_state(self, item: dict) -> None:
        extra = item.get("extra")
        if extra is not None and not isinstance(extra, str):
            extra = json.dumps(extra)
        self.conn.execute(
            "INSERT OR REPLACE INTO ingest_state (source, path, inode, offset, size, mtime, extra)"
            " VALUES (?,?,?,?,?,?,?)",
            (item["source"], item["path"], item.get("inode"), item.get("offset"), item.get("size"),
             item.get("mtime"), extra))

    def update_session(self, session_id: str, **fields) -> None:
        """Set ``hub_session_id``, ``agent``, ``team`` or ``project`` of a session (for the CLI-session map)."""
        allowed = {k: v for k, v in fields.items() if k in ("hub_session_id", "agent", "team", "project")}
        if not allowed:
            return
        with self._lock:
            self.conn.execute("INSERT OR IGNORE INTO sessions (session_id) VALUES (?)", (session_id,))
            sets = ", ".join(f"{k} = ?" for k in allowed)
            self.conn.execute(f"UPDATE sessions SET {sets} WHERE session_id = ?", (*allowed.values(), session_id))

    # -------------------------------------------------------------------------------------------- maintenance
    def checkpoint(self) -> tuple:
        with self._lock:
            return tuple(self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone())

    def optimize(self) -> None:
        with self._lock:
            for table in ("events_fts", "events_tri"):
                self.conn.execute(f"INSERT INTO {table}({table}) VALUES ('optimize')")

    def close(self) -> None:
        with self._lock:
            self.conn.close()


# ------------------------------------------------------------------------------------- clients of the service
def ensure_token(path: str | os.PathLike) -> str:
    """Return the write token. Create it (mode 0600) when it is missing."""
    path = Path(path).expanduser()
    if path.is_file():
        return path.read_text(encoding="utf-8").strip()
    path.parent.mkdir(parents=True, exist_ok=True)
    token = secrets.token_hex(32)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(token + "\n")
    return token


def read_token(path: str | os.PathLike | None = None) -> str | None:
    path = Path(path or load_config()["token_file"]).expanduser()
    try:
        return path.read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


def post_append(events: list[dict], url: str | None = None, token: str | None = None,
                timeout: float = 1.0) -> dict:
    """POST events to the writer service. Raise ``OSError`` when the service does not answer."""
    config = load_config()
    token = token or read_token(config["token_file"])
    if not token:
        raise OSError(f"no write token in {config['token_file']}")
    request = urllib.request.Request(
        (url or config["url"]).rstrip("/") + "/append", data=json.dumps({"events": events}).encode("utf-8"),
        method="POST", headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read())
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        try:
            message = json.loads(body).get("error", body)
        except ValueError:
            message = body
        raise AppendError(f"writer refused the events ({exc.code}): {message}") from exc


def spool_write(events: list[dict], spool: str | os.PathLike | None = None) -> Path:
    """Write events that a client could not post to a new ``spool/*.jsonl`` file. The service reads it later."""
    folder = Path(spool or load_config()["spool"]).expanduser()
    folder.mkdir(parents=True, exist_ok=True)
    name = f"{time.time_ns()}-{os.getpid()}-{secrets.token_hex(4)}"
    tmp = folder / f".{name}.tmp"
    tmp.write_text("".join(json.dumps(ev, ensure_ascii=False) + "\n" for ev in events), encoding="utf-8")
    final = folder / f"{name}.jsonl"
    tmp.rename(final)
    return final
