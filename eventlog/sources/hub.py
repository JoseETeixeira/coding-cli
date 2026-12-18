"""AgentScope hub DB: ``~/.local/share/agentscope/agentscope.db``, tables ``messages`` and ``sessions``, read-only.

Messages (design item d). One event for each stable revision of a message:

- role ``user``: ``team_msg`` when a ``hint`` block holds ``<team-message from="...">`` (a TeamSay; ``meta.from``),
  else ``user_msg``. Rows whose ``name`` is ``owner`` or ``user`` get ``host='web'``; all others ``host='hub'``.
- role ``assistant``: ``assistant_msg``.
- ``content`` = the ``text`` and ``hint`` blocks, then each ``tool_call`` (``[tool_call NAME] input``),
  ``tool_result`` (``[tool_result NAME] output``) and ``data`` block (a marker with the media type and URL).
  ``thinking`` blocks are not stored. One event for each message, because ``memory_read`` shows only the last event
  of each ``meta.msg_id``. A message with no text (``"content": []`` or only ``thinking``) gets the content
  ``[empty message]`` and ``meta.empty = true``, so each hub message row has an event (the Dream gate counts them).
- AgentScope changes the payload of a running reply in place. A revision is written when its payload is the same in
  two polls (the poll compares the payload length; the hash is taken when the revision is written).
  ``meta`` = ``msg_id``, ``revision`` (= sha16 of the payload), ``name``, ``hub_agent_id``, ``team_id``.
- ``ts`` = the payload ``created_at`` (a naive local time), else the ``created_at`` column (naive UTC).
- ``agent`` = the name of the assistant messages of the session (the team member), else the hub agent name.
  ``team`` = the team name (``meta.team_id`` keeps the id).
- ``source_key`` = ``hub:<session_id>:<msg_id>:<sha16>``.

Tasks (TaskCreate/TaskUpdate): ``sessions.payload.state.tasks_context.tasks``. One ``task`` event when the JSON of a
task changes; ``source_key`` = ``hubtask:<session_id>:<task id>:<sha16>``.
"""
from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path

from eventlog.sources._common import (HUB_DB, Batch, as_text, connect_ro, local_to_utc, sha16, utc_from_naive)

TEAM_MESSAGE = re.compile(r"<team-message from=\"([^\"]+)\"")
OWNER_NAMES = {"owner", "user"}
EMPTY_TEXT = "[empty message]"


def render(blocks) -> str:
    if isinstance(blocks, str):
        return blocks
    parts = []
    for block in blocks or []:
        if not isinstance(block, dict):
            parts.append(as_text(block))
            continue
        btype = block.get("type")
        if btype in ("text", "hint"):
            value = block.get(btype)
            parts.append(value if isinstance(value, str) else render(value) if isinstance(value, list)
                         else as_text(value))
        elif btype == "thinking":
            continue
        elif btype == "tool_call":
            parts.append(f"[tool_call {block.get('name')}] {as_text(block.get('input'))}")
        elif btype == "tool_result":
            output = block.get("output")
            if isinstance(output, list):
                output = "\n".join(render([o]) if isinstance(o, dict) else as_text(o) for o in output)
            parts.append(f"[tool_result {block.get('name')}] {as_text(output)}")
        elif btype in ("data", "image", "audio", "video"):
            source = block.get("source") or {}
            parts.append(f"[{btype} {source.get('media_type') or ''} {source.get('url') or block.get('name') or ''}]"
                         .replace("  ", " "))
        else:
            parts.append(as_text(block))
    return "\n".join(p for p in parts if p)


class HubSource:
    name = "hub"
    host = "hub"
    interval = 15

    def __init__(self, writer, db: str | Path | None = None, stable_polls: int = 2):
        self.writer = writer
        self.db = Path(db) if db else HUB_DB
        self.stable_polls = max(1, stable_polls)
        # (session, msg) -> {"len": int, "seen": int, "sha": str | None}
        self.messages: dict[tuple[str, str], dict] = {}
        self.sessions: dict[str, str] = {}       # session -> updated_at of the last task read
        self.task_shas: dict[tuple[str, str], str] = {}
        self.agent_names: dict[str, str] = {}
        self.members: dict[str, str] = {}
        self.teams: dict[str, str] = {}
        self.last_error = None

    # ------------------------------------------------------------------------------------------------- poll
    def poll(self) -> dict:
        if not self.db.is_file():
            return {"added": 0, "note": f"no hub DB at {self.db}"}
        conn = connect_ro(self.db)
        try:
            return self._poll(conn)
        finally:
            conn.close()

    def backfill(self, progress=None) -> dict:
        """Two passes: the first sees every message, the second writes the ones that did not change."""
        total = {"added": 0, "skipped": 0, "passes": 0}
        for _ in range(self.stable_polls):
            result = self.poll()
            total["added"] += result.get("added", 0)
            total["skipped"] += result.get("skipped", 0)
            total["passes"] += 1
        return total

    def _poll(self, conn: sqlite3.Connection) -> dict:
        self._load_names(conn)
        sessions = {sid: (agent_id, team_id, updated) for sid, agent_id, team_id, updated in conn.execute(
            "SELECT id, agent_id, team_id, updated_at FROM sessions")}
        rows = conn.execute("SELECT session_id, msg_id, length(payload) FROM messages").fetchall()
        ready, fetch = [], []
        alive = set()
        for sid, mid, size in rows:
            key = (sid, mid)
            alive.add(key)
            item = self.messages.get(key)
            if item is None or item["len"] != size:
                self.messages[key] = {"len": size, "seen": 1, "sha": None, "done": False}
                fetch.append(key)
                continue
            item["seen"] += 1
            if not item["done"] and item["seen"] >= self.stable_polls:
                ready.append(key)
        for key in set(self.messages) - alive:
            del self.messages[key]
        if self.stable_polls == 1:
            ready += fetch
        self._load_members(conn, {sid for sid, _ in ready})
        batch = Batch(self.writer)
        for start in range(0, len(ready), 200):
            chunk = ready[start:start + 200]
            where = " OR ".join("(session_id = ? AND msg_id = ?)" for _ in chunk)
            params = [v for key in chunk for v in key]
            for sid, mid, created, payload in conn.execute(
                    f"SELECT session_id, msg_id, created_at, payload FROM messages WHERE {where}", params):
                event = self._message_event(sid, mid, created, payload, sessions.get(sid))
                if event:
                    batch.add(event)
                self.messages[(sid, mid)]["done"] = True
                if batch.full():
                    batch.flush()
        batch.flush()
        tasks = self._tasks(conn, sessions, batch)
        batch.flush()
        return {"added": batch.inserted, "skipped": batch.skipped, "messages": len(rows), "ready": len(ready),
                "tasks": tasks}

    def _load_names(self, conn) -> None:
        try:
            for aid, name in conn.execute("SELECT json_extract(payload, '$.data.id'), "
                                          "json_extract(payload, '$.data.name') FROM agents"):
                if aid and name:
                    self.agent_names[aid] = name
            for aid, name in conn.execute("SELECT id, json_extract(payload, '$.data.name') FROM agents"):
                if aid and name:
                    self.agent_names.setdefault(aid, name)
            for tid, name in conn.execute("SELECT id, json_extract(payload, '$.data.name') FROM teams"):
                if tid:
                    self.teams[tid] = name or tid
        except sqlite3.Error as exc:
            self.last_error = f"names: {exc}"

    def _load_members(self, conn, sids: set) -> None:
        """The member name of each session: the ``name`` of its assistant messages."""
        missing = [sid for sid in sids if sid not in self.members]
        for start in range(0, len(missing), 200):
            chunk = missing[start:start + 200]
            for sid, name in conn.execute(
                    "SELECT session_id, json_extract(payload, '$.name') FROM messages"
                    f" WHERE session_id IN ({','.join('?' * len(chunk))})"
                    " AND json_extract(payload, '$.role') = 'assistant' GROUP BY session_id", chunk):
                if name:
                    self.members[sid] = name

    # ---------------------------------------------------------------------------------------------- events
    def _message_event(self, sid, mid, created, payload, session) -> dict | None:
        try:
            msg = json.loads(payload)
        except ValueError:
            return None
        if not isinstance(msg, dict):
            return None
        role, name = msg.get("role"), msg.get("name")
        agent_id, team_id = (session[0], session[1]) if session else (None, None)
        if role == "assistant" and name:
            self.members[sid] = name
        text = render(msg.get("content"))
        meta = {"msg_id": mid, "revision": sha16(payload), "name": name, "hub_agent_id": agent_id,
                "team_id": team_id}
        if not text.strip():
            # No text (for example ``"content": []``): a marker event, so each hub message row has an event.
            text = EMPTY_TEXT
            meta["empty"] = True
        if role == "user":
            senders = TEAM_MESSAGE.findall(text)
            kind = "team_msg" if senders else "user_msg"
            if senders:
                meta["from"] = senders[0]
        else:
            kind = "assistant_msg"
        if msg.get("error"):
            meta["error"] = as_text(msg["error"])[:2000]
        host = "web" if role == "user" and name in OWNER_NAMES else self.host
        ts = local_to_utc(msg.get("created_at")) or utc_from_naive(created)
        return {"host": host, "session_id": sid, "ts": ts, "kind": kind, "role": role,
                "agent": self.members.get(sid) or self.agent_names.get(agent_id),
                "team": self.teams.get(team_id, team_id) if team_id else None,
                "content": text, "meta": {k: v for k, v in meta.items() if v is not None},
                "source_key": f"hub:{sid}:{mid}:{meta['revision']}"}

    def _tasks(self, conn, sessions: dict, batch: Batch) -> int:
        changed = [sid for sid, (_, _, updated) in sessions.items() if self.sessions.get(sid) != updated]
        count = 0
        for start in range(0, len(changed), 200):
            chunk = changed[start:start + 200]
            for sid, tasks in conn.execute(
                    "SELECT id, json_extract(payload, '$.state.tasks_context.tasks') FROM sessions"
                    f" WHERE id IN ({','.join('?' * len(chunk))})", chunk):
                self.sessions[sid] = sessions[sid][2]
                try:
                    items = json.loads(tasks) if tasks else []
                except ValueError:
                    continue
                agent_id, team_id, _ = sessions[sid]
                for task in items if isinstance(items, list) else []:
                    if not isinstance(task, dict) or task.get("id") is None:
                        continue
                    digest = sha16(json.dumps(task, sort_keys=True, ensure_ascii=False))
                    key = (sid, str(task["id"]))
                    known = self.task_shas.get(key)
                    if known == digest:
                        continue
                    self.task_shas[key] = digest
                    # The first sight keeps the creation time; a later change happens now.
                    ts = local_to_utc(task.get("created_at")) if known is None else None
                    content = (f"[{task.get('state')}] {task.get('subject') or ''}\n"
                               f"owner: {task.get('owner') or '-'}\n{task.get('description') or ''}").strip()
                    meta = {"task_id": str(task["id"]), "state": task.get("state"), "owner": task.get("owner"),
                            "blocks": task.get("blocks") or None, "blocked_by": task.get("blocked_by") or None,
                            "hub_agent_id": agent_id, "team_id": team_id}
                    batch.add({"host": self.host, "session_id": sid, "ts": ts,
                               "kind": "task", "role": None,
                               "agent": self.members.get(sid) or self.agent_names.get(agent_id),
                               "team": self.teams.get(team_id, team_id) if team_id else None,
                               "content": content, "meta": {k: v for k, v in meta.items() if v is not None},
                               "source_key": f"hubtask:{sid}:{task['id']}:{digest}"})
                    count += 1
                    if batch.full():
                        batch.flush()
        return count
