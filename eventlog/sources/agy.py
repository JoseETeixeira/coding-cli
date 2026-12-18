"""Antigravity (agy) conversations: ``~/.gemini/antigravity-cli/conversations/<conversation>.db``, read-only.

Each conversation is one SQLite file. Table ``steps(idx, step_type, status, step_payload BLOB, ...)``; the payload
is a protobuf message (``step_format`` 0) with no published schema. This module decodes the wire format with the
standard library and reads the fields that were found by a survey of 3018 steps in 40 files (2026-12-10):

=========  ==========  ===============================================================  =====================
step_type  field       content                                                          event
=========  ==========  ===============================================================  =====================
14         19          user input: 19.2 = text                                          ``user_msg``
15         20          planner reply: 20.1 = text to the user (20.3 = thinking, not     ``assistant_msg``,
                       stored); 20.7 = tool calls (1 id, 2 name, 3 JSON arguments)      ``tool_call`` each
132        140 (31)    tool result: 140.2.1 = output text; 31.2 = error text            ``tool_result``
101        114         message from another agent or a task notice: 114.1 = text        ``team_msg``
17         24          model error: 24.3.2 (or 24.3.1)                                  ``assistant_msg``
                                                                                        (``role='error'``)
23         30          context summary: 30.5                                            ``assistant_msg``
                                                                                        (``role='summary'``)
=========  ==========  ===============================================================  =====================

Field 5 of every step is its metadata; 5.1 = created time (seconds, nanos). The tool name of a result is the name
of the oldest open call of the last planner step. A step type that is not in the table gives no event.

Watermark: ``ingest_state.offset`` = the next ``idx``. A step is read only when ``status`` = 3 (done). The first
step that is not done stops the read, unless the conversation did not change for 10 minutes (then all steps are
read). ``source_key`` = ``agy:<conversation>:<idx>`` (plus ``:<n>`` for the n-th event of one step).
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path

from eventlog.sources._common import (HOME, STALE_SECONDS, Batch, HubMap, connect_ro, load_states)

ROOT = HOME / ".gemini/antigravity-cli/conversations"
DONE = 3


class WireError(ValueError):
    pass


def _varint(data: bytes, pos: int) -> tuple[int, int]:
    result = shift = 0
    while True:
        if pos >= len(data) or shift > 63:
            raise WireError("varint")
        byte = data[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        shift += 7
        if byte < 0x80:
            return result, pos


def decode(data: bytes) -> list[tuple[int, int, object]]:
    """One protobuf message level: ``[(field, wire type, value)]``; value is int or bytes. Raise ``WireError``."""
    out, pos = [], 0
    while pos < len(data):
        key, pos = _varint(data, pos)
        field, wire = key >> 3, key & 7
        if field == 0:
            raise WireError("field 0")
        if wire == 0:
            value, pos = _varint(data, pos)
        elif wire == 1:
            value, pos = data[pos:pos + 8], pos + 8
        elif wire == 5:
            value, pos = data[pos:pos + 4], pos + 4
        elif wire == 2:
            size, pos = _varint(data, pos)
            value, pos = data[pos:pos + size], pos + size
        else:
            raise WireError(f"wire type {wire}")
        if pos > len(data):
            raise WireError("truncated")
        out.append((field, wire, value))
    return out


def sub(data: bytes, *path: int) -> list[bytes]:
    """All length-delimited values at ``path`` (repeated fields give more than one)."""
    level = [data]
    for field in path:
        nxt = []
        for item in level:
            try:
                nxt += [v for f, w, v in decode(item) if f == field and w == 2]
            except WireError:
                continue
        level = nxt
    return level


def text_at(data: bytes, *path: int) -> str:
    for value in sub(data, *path):
        try:
            return value.decode("utf-8")
        except UnicodeDecodeError:
            continue
    return ""


def int_at(data: bytes, *path: int) -> int | None:
    *head, last = path
    for item in sub(data, *head) if head else [data]:
        try:
            for f, w, v in decode(item):
                if f == last and w == 0:
                    return v
        except WireError:
            continue
    return None


def step_time(payload: bytes) -> float | None:
    seconds = int_at(payload, 5, 1, 1)
    if not seconds:
        return None
    nanos = int_at(payload, 5, 1, 2) or 0
    return seconds + nanos / 1e9


def map_step(conversation: str, idx: int, step_type: int, payload: bytes, pending_calls: list) -> list[dict]:
    """Events (without host, session, agent) of one step. ``pending_calls`` = open ``[call id, name]`` pairs."""
    events = []
    if step_type == 14:
        text = text_at(payload, 19, 2)
        if text.strip():
            events.append({"kind": "user_msg", "role": "user", "content": text})
    elif step_type == 15:
        text = text_at(payload, 20, 1)
        if text.strip():
            events.append({"kind": "assistant_msg", "role": "assistant", "content": text})
        pending_calls.clear()
        for call in sub(payload, 20, 7):
            call_id, name, args = text_at(call, 1), text_at(call, 2), text_at(call, 3)
            pending_calls.append([call_id, name])
            events.append({"kind": "tool_call", "role": "assistant", "tool": name or None, "content": args,
                           "meta": {"call_id": call_id or None}})
    elif step_type == 132:
        text = text_at(payload, 140, 2, 1)
        error = text_at(payload, 31, 2)
        if error and not text:
            text = error
        call_id, name = pending_calls.pop(0) if pending_calls else (None, None)
        meta = {"call_id": call_id}
        if error:
            meta["is_error"] = True
        events.append({"kind": "tool_result", "role": "tool", "tool": name or None, "content": text, "meta": meta})
    elif step_type == 101:
        text = text_at(payload, 114, 1)
        if text.strip():
            events.append({"kind": "team_msg", "role": "user", "content": text,
                           "meta": {"message_type": text_at(payload, 114, 3) or None}})
    elif step_type == 17:
        text = text_at(payload, 24, 3, 2) or text_at(payload, 24, 3, 1)
        if text.strip():
            events.append({"kind": "assistant_msg", "role": "error", "content": text})
    elif step_type == 23:
        text = text_at(payload, 30, 5)
        if text.strip():
            events.append({"kind": "assistant_msg", "role": "summary", "content": text})
    for number, event in enumerate(events):
        event["source_key"] = f"agy:{conversation}:{idx}" + (f":{number}" if number else "")
        event.setdefault("meta", {})
        event["meta"] = {k: v for k, v in event["meta"].items() if v is not None}
        event["meta"]["step_type"] = step_type
    return events


def workspace(payload: bytes) -> str | None:
    """The workspace folder of a user-input step (a ``file://`` text directly under 19.12 or 19.13)."""
    for field in (12, 13):
        for value in sub(payload, 19, field):
            try:
                text = value.decode("utf-8")
            except UnicodeDecodeError:
                continue
            if text.startswith("file://"):
                return text[len("file://"):]
    return None


class AgySource:
    name = "agy"
    host = "agy"
    interval = 15

    def __init__(self, writer, hub_map: HubMap | None = None, root: str | Path | None = None):
        self.writer = writer
        self.hub_map = hub_map if hub_map is not None else HubMap()
        self.root = Path(root) if root else ROOT
        self.last_error = None

    def files(self) -> list[Path]:
        return sorted(self.root.glob("*.db")) if self.root.is_dir() else []

    @staticmethod
    def _mtime(path: Path) -> float:
        times = []
        for suffix in ("", "-wal"):
            try:
                times.append(os.stat(f"{path}{suffix}").st_mtime)
            except OSError:
                pass
        return max(times) if times else 0.0

    def poll(self) -> dict:
        return self.run()

    def backfill(self, progress=None) -> dict:
        return self.run(progress)

    def run(self, progress=None) -> dict:
        states = load_states(self.writer, self.name)
        result = {"added": 0, "skipped": 0, "files": 0, "files_read": 0}
        files = self.files()
        result["files"] = len(files)
        for number, path in enumerate(files, 1):
            mtime = self._mtime(path)
            prev = states.get(str(path))
            if prev and prev.get("mtime") == mtime and not (prev.get("extra") or {}).get("waiting"):
                continue
            try:
                inserted, skipped = self.ingest(path, mtime, prev)
            except (sqlite3.Error, OSError) as exc:
                self.last_error = f"{path}: {type(exc).__name__}: {exc}"
                continue
            result["added"] += inserted
            result["skipped"] += skipped
            result["files_read"] += 1
            if progress and result["files_read"] % 50 == 0:
                progress({"files_done": number, "files": len(files), "added": result["added"]})
        if self.last_error:
            result["last_error"] = self.last_error
        return result

    def ingest(self, path: Path, mtime: float, prev: dict | None) -> tuple[int, int]:
        conversation = path.stem
        extra = (prev or {}).get("extra") or {}
        start = int((prev or {}).get("offset") or 0)
        calls = extra.get("calls") or []
        cwd = extra.get("cwd")
        stale = time.time() - mtime > STALE_SECONDS
        conn = connect_ro(path)
        try:
            rows = conn.execute("SELECT idx, step_type, status, step_payload FROM steps WHERE idx >= ? ORDER BY idx",
                                (start,)).fetchall()
        finally:
            conn.close()
        session = conversation
        mapped = self.hub_map.apply(self.writer, session, conversation)
        batch = Batch(self.writer)
        nxt, waiting, last_ts = start, False, extra.get("ts")
        for idx, step_type, status, payload in rows:
            if status != DONE and not stale:
                waiting = True
                break
            payload = payload or b""
            ts = step_time(payload) or last_ts or mtime
            last_ts = ts
            if step_type == 14:
                cwd = workspace(payload) or cwd
            for event in map_step(conversation, idx, step_type, payload, calls):
                event["meta"]["origin"] = f"{path}:{idx}"
                event.update(host=self.host, session_id=session, ts=ts, project=cwd, **mapped)
                batch.add(event)
            nxt = idx + 1
            if batch.full():
                batch.flush(self._state(path, mtime, nxt, calls, cwd, last_ts, True))
        batch.flush(self._state(path, mtime, nxt, calls, cwd, last_ts, waiting))
        return batch.inserted, batch.skipped

    def _state(self, path, mtime, nxt, calls, cwd, ts, waiting) -> dict:
        return {"source": self.name, "path": str(path), "inode": None, "offset": nxt, "size": None, "mtime": mtime,
                "extra": json.dumps({"calls": calls[-64:], "cwd": cwd, "ts": ts, "waiting": waiting})}
