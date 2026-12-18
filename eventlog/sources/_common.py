"""Shared parts of the capture sources (lane L2): state, batches, the JSONL tailer and the CLI-session map.

Every source writes through an in-process ``eventlog.writer.Writer``. It keeps its watermark in ``ingest_state``
(one row for each source and path) and gives the row to ``Writer.append(events, state=[row])``, so a watermark never
moves past events that are not stored. A second run adds 0 events: each event has a stable ``source_key``.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import re
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path

HOME = Path.home()
STATE_DIR = Path(os.environ.get("AGENTSCOPE_HUB_STATE", "~/.local/share/agentscope")).expanduser()
HUB_DB = STATE_DIR / "agentscope.db"
CLI_SESSIONS = STATE_DIR / "cli-sessions"

BATCH_EVENTS = 500
BATCH_BYTES = 4 * 1024 * 1024
# A file that has not changed for this time is complete: its last line can lack the final newline.
STALE_SECONDS = 600
# The tool-name map (call id -> tool name) that a tailer keeps for each file, in ``ingest_state.extra``.
CALL_MAP_SIZE = 256

# ``Batch.flush`` calls ``Writer.append`` again after a SQLite lock error (the writer itself waits up to its
# ``lock_retry_seconds`` first). A retry is idempotent: ``source_key`` skips the events that are already stored.
FLUSH_ATTEMPTS = 3
FLUSH_RETRY_PAUSE = 5.0

DATA_URL = re.compile(r"^data:([\w.+-]+/[\w.+-]+);base64,(.*)$", re.S)


# ------------------------------------------------------------------------------------------------ small helpers
def _is_lock_error(exc: BaseException) -> bool:
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    text = str(exc).lower()
    return "locked" in text or "busy" in text


def sha16(value) -> str:
    data = value if isinstance(value, bytes) else str(value).encode("utf-8", "surrogatepass")
    return hashlib.sha256(data).hexdigest()[:16]


def as_text(value) -> str:
    """Text of a value: a string as is, anything else as compact JSON."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def image_info(data: str | bytes, media_type: str | None) -> dict:
    """``{sha256, media_type, bytes}`` of a base64 image (the writer's ``meta.images`` form)."""
    raw = data.encode("ascii", "ignore") if isinstance(data, str) else data
    try:
        decoded = base64.b64decode(raw, validate=False)
    except (binascii.Error, ValueError):
        decoded = raw
    return {"sha256": hashlib.sha256(decoded).hexdigest(), "media_type": media_type or "application/octet-stream",
            "bytes": len(decoded)}


def data_url_info(url: str) -> dict | None:
    match = DATA_URL.match(url or "")
    return image_info(match.group(2), match.group(1)) if match else None


def image_marker(info: dict, kind: str = "image") -> str:
    return f"[{kind} {info.get('media_type')}, {info.get('bytes')} bytes]"


def local_to_utc(value: str | None) -> str | None:
    """A naive local time text (the AgentScope payload times) as UTC ISO-8601."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).strip())
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.astimezone()  # naive = local time of this machine
    return dt.astimezone(timezone.utc).isoformat()


def utc_from_naive(value: str | None) -> str | None:
    """A naive UTC time text (the AgentScope table columns) as UTC ISO-8601."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).strip())
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


def remember(mapping: dict, key: str, value, size: int = CALL_MAP_SIZE) -> None:
    """Put ``key`` in a small insertion-ordered map and drop the oldest keys over ``size``."""
    mapping.pop(key, None)
    mapping[key] = value
    while len(mapping) > size:
        mapping.pop(next(iter(mapping)))


def connect_ro(path: str | os.PathLike, timeout: float = 5.0) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{Path(path)}?mode=ro", uri=True, timeout=timeout)
    conn.execute("PRAGMA query_only=ON")
    return conn


def load_states(writer, source: str) -> dict[str, dict]:
    """All ``ingest_state`` rows of one source, by path (one read-only query)."""
    try:
        conn = connect_ro(writer.db)
    except sqlite3.Error:
        return {}
    try:
        rows = conn.execute("SELECT path, inode, offset, size, mtime, extra FROM ingest_state WHERE source = ?",
                            (source,)).fetchall()
    except sqlite3.Error:
        return {}
    finally:
        conn.close()
    out = {}
    for path, inode, offset, size, mtime, extra in rows:
        try:
            extra = json.loads(extra) if extra else {}
        except ValueError:
            extra = {}
        out[path] = {"inode": inode, "offset": offset or 0, "size": size, "mtime": mtime, "extra": extra}
    return out


class Batch:
    """Collect events and write them in writer-sized batches, each with the watermark row of its end."""

    def __init__(self, writer):
        self.writer = writer
        self.events: list[dict] = []
        self.bytes = 0
        self.inserted = 0
        self.skipped = 0

    def add(self, event: dict) -> None:
        self.events.append(event)
        self.bytes += len(event.get("content") or "") + len(event.get("full_text") or "")

    def full(self) -> bool:
        return len(self.events) >= BATCH_EVENTS or self.bytes >= BATCH_BYTES

    def flush(self, state: dict | None = None) -> None:
        """Write the events and the watermark row. Retry the whole call on a SQLite lock error.

        A retry is safe: batches that committed before the error are skipped by ``source_key``, and the watermark
        row goes in the same transaction as the last batch. The events stay in the batch until a call succeeds.
        """
        if not self.events and state is None:
            return
        attempt = 0
        while True:
            try:
                result = self.writer.append(self.events, state=[state] if state else None)
                break
            except sqlite3.OperationalError as exc:
                attempt += 1
                if not _is_lock_error(exc) or attempt >= FLUSH_ATTEMPTS:
                    raise
                time.sleep(FLUSH_RETRY_PAUSE * attempt)
        self.inserted += result["inserted"]
        self.skipped += result["skipped"]
        self.events, self.bytes = [], 0


# ------------------------------------------------------------------------------------------ CLI session -> hub
class HubMap:
    """Map a CLI-native session id to the hub session, member name and team.

    The hub keeps one ``cli-sessions/<backend>-<digest>.json`` for each CLI worker: ``key`` is
    ``<hub session id>:<member or agent name>`` and ``native_id`` is the CLI session id. The team comes from the hub
    DB (``sessions.team_id`` -> ``teams.payload.data.name``), read-only.
    """

    RELOAD_SECONDS = 60

    def __init__(self, cli_dir: str | os.PathLike | None = None, hub_db: str | os.PathLike | None = None):
        self.cli_dir = Path(cli_dir) if cli_dir else CLI_SESSIONS
        self.hub_db = Path(hub_db) if hub_db else HUB_DB
        self._native: dict[str, dict] = {}
        self._teams: dict[str, str | None] = {}
        self._loaded_mtime = None
        self._checked = 0.0
        self.updated: set[str] = set()

    def _reload(self) -> None:
        now = time.monotonic()
        if now - self._checked < self.RELOAD_SECONDS and self._loaded_mtime is not None:
            return
        self._checked = now
        try:
            mtime = self.cli_dir.stat().st_mtime
        except OSError:
            return
        if mtime == self._loaded_mtime:
            return
        native: dict[str, dict] = {}
        for path in self.cli_dir.glob("*.json"):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            key, nid = data.get("key"), data.get("native_id")
            if not (isinstance(key, str) and isinstance(nid, str) and nid):
                continue
            hub_session, _, member = key.partition(":")
            native[nid] = {"hub_session_id": hub_session, "agent": member or None,
                           "backend": data.get("backend"), "updated": data.get("updated") or 0}
        # Two files can name one native id (a re-key); keep the newest.
        self._native = native
        self._loaded_mtime = mtime

    def team(self, hub_session_id: str) -> str | None:
        if hub_session_id in self._teams:
            return self._teams[hub_session_id]
        name = None
        try:
            conn = connect_ro(self.hub_db)
            try:
                row = conn.execute("SELECT s.team_id, json_extract(t.payload, '$.data.name') FROM sessions s"
                                   " LEFT JOIN teams t ON t.id = s.team_id WHERE s.id = ?",
                                   (hub_session_id,)).fetchone()
            finally:
                conn.close()
            if row and row[0]:
                name = row[1] or row[0]
        except sqlite3.Error:
            return None  # do not cache a read error
        self._teams[hub_session_id] = name
        return name

    def lookup(self, native_id: str | None) -> dict | None:
        if not native_id:
            return None
        self._reload()
        item = self._native.get(native_id)
        if item is None:
            return None
        if "team" not in item:
            item["team"] = self.team(item["hub_session_id"])
        return item

    def apply(self, writer, session_id: str, native_id: str | None) -> dict:
        """Return ``{agent, team}`` for events of ``session_id``; fill ``sessions.hub_session_id`` once."""
        item = self.lookup(native_id)
        if not item:
            return {}
        if session_id not in self.updated:
            self.updated.add(session_id)
            try:
                writer.update_session(session_id, hub_session_id=item["hub_session_id"], agent=item.get("agent"),
                                      team=item.get("team"))
            except sqlite3.Error:
                self.updated.discard(session_id)
        return {"agent": item.get("agent"), "team": item.get("team")}


class NoHubMap(HubMap):
    """A map that knows no sessions (tests, or a machine with no hub)."""

    def lookup(self, native_id):  # noqa: D401
        return None


# ------------------------------------------------------------------------------------------------ JSONL tailer
class JsonlTailer:
    """Read new complete lines of many JSONL files from a byte-offset watermark.

    A subclass gives ``files()``, ``new_context(path)`` (a small JSON-serializable dict that lives in
    ``ingest_state.extra`` between polls) and ``map_record(path, ctx, line_no, record) -> list[event]``.
    The watermark of a file restarts at 0 when its inode changes or it becomes shorter than the offset; the
    ``source_key`` values make that re-read add nothing that is already stored.
    """

    name = ""
    host = ""
    interval = 15

    def __init__(self, writer, hub_map: HubMap | None = None):
        self.writer = writer
        self.hub_map = hub_map if hub_map is not None else HubMap()
        self.errors = 0
        self.last_error: str | None = None

    # subclass API
    def files(self) -> list[Path]:
        raise NotImplementedError

    def new_context(self, path: Path) -> dict:
        return {}

    def map_record(self, path: Path, ctx: dict, line_no: int, record) -> list[dict]:
        raise NotImplementedError

    # driver
    def poll(self) -> dict:
        return self.run()

    def backfill(self, progress=None) -> dict:
        return self.run(progress)

    def run(self, progress=None) -> dict:
        states = load_states(self.writer, self.name)
        result = {"added": 0, "skipped": 0, "files": 0, "files_read": 0, "bad_lines": 0}
        files = self.files()
        result["files"] = len(files)
        started = time.monotonic()
        for number, path in enumerate(files, 1):
            try:
                st = path.stat()
            except OSError:
                continue
            prev = states.get(str(path))
            if self._unchanged(prev, st):
                continue
            try:
                inserted, skipped, bad = self.ingest_file(path, st, prev)
            except (OSError, UnicodeError) as exc:
                self.errors += 1
                self.last_error = f"{path}: {type(exc).__name__}: {exc}"
                continue
            result["added"] += inserted
            result["skipped"] += skipped
            result["bad_lines"] += bad
            result["files_read"] += 1
            if progress and result["files_read"] % 100 == 0:
                progress({"files_done": number, "files": len(files), "added": result["added"],
                          "seconds": round(time.monotonic() - started, 1)})
        if self.last_error:
            result["last_error"] = self.last_error
        return result

    @staticmethod
    def _unchanged(prev: dict | None, st: os.stat_result) -> bool:
        if not prev:
            return False
        same = prev.get("inode") == st.st_ino and prev.get("size") == st.st_size and prev.get("mtime") == st.st_mtime
        if not same:
            return False
        if (prev.get("offset") or 0) >= st.st_size:
            return True
        # A partial last line: read it again only when the file is complete (stale).
        return time.time() - st.st_mtime <= STALE_SECONDS

    def state_row(self, path: Path, st: os.stat_result, offset: int, line_no: int, ctx: dict) -> dict:
        return {"source": self.name, "path": str(path), "inode": st.st_ino, "offset": offset, "size": st.st_size,
                "mtime": st.st_mtime, "extra": {"line": line_no, "ctx": ctx}}

    def ingest_file(self, path: Path, st: os.stat_result, prev: dict | None) -> tuple[int, int, int]:
        offset, line_no, ctx = 0, 0, self.new_context(path)
        if prev and prev.get("inode") == st.st_ino and (prev.get("offset") or 0) <= st.st_size:
            offset = prev.get("offset") or 0
            extra = prev.get("extra") or {}
            line_no = int(extra.get("line") or 0)
            if isinstance(extra.get("ctx"), dict):
                ctx = extra["ctx"]
        stale = time.time() - st.st_mtime > STALE_SECONDS
        batch = Batch(self.writer)
        bad = 0
        with open(path, "rb") as handle:
            handle.seek(offset)
            for raw in handle:
                complete = raw.endswith(b"\n")
                if not complete and not stale:
                    break
                try:
                    record = json.loads(raw)
                except ValueError:
                    if not complete and not raw.strip():
                        break
                    bad += 1
                    record = None
                line_no += 1
                if record is not None:
                    for event in self.map_record(path, ctx, line_no, record):
                        batch.add(event)
                offset += len(raw)
                if batch.full():
                    batch.flush(self.state_row(path, st, offset, line_no, ctx))
        batch.flush(self.state_row(path, st, offset, line_no, ctx))
        return batch.inserted, batch.skipped, bad
