"""The WhatsApp self-chat bridge of the hub.

Owner request (2026-12-02): "write a plugin and a page for agentscope
(localhost:3001/agents) that allows me to connect to whatsapp ... and: Sends
me details on the tasks when they finish; Asks me for clarifications when
needed; Starts new tasks; Reads and acts on the responses/requests. It should
work only on the chat with myself".

Parts:

- The sidecar (``whatsapp/bridge.js``, unit ``agentscope-whatsapp.service``)
  runs whatsapp-web.js. It reads and sends only in the owner's own "Message
  yourself" chat, and gives the hub only the owner's own messages in that
  chat. It binds no port: it calls the hub routes below with the token in
  ``~/.config/agentscope-hub/whatsapp/bridge-token``.
- This module: the notices (``Watcher``), the commands (``parse``), the
  routing of replies (``Bridge.handle_inbound``), the outbox and the routes
  of the page ``/whatsapp``.

Each bot message starts with ``PREFIX``. The sidecar and this module drop a
message with that prefix, so the bridge never reads its own output.

Routing:

- A quote-reply to a bot message goes to the target of that message: a
  question (``#q7``) gets the answer; a session (``#s3``) gets the text in its
  queue (``POST /api/sessions/{id}/queue``). If that session has an open
  question, the text answers the question.
- ``#q7 <text>`` answers question 7. ``#s3 <text>`` goes to session 3.
- ``new: <text>`` or ``/new <text>`` starts a session of the ``manager`` agent.
- ``status`` and ``help``. Other text gets the help and the active sessions.

Notices (each one has a switch on the page):

- ``team_report``: a team leader ends a turn and no member of its team runs.
- ``owner_turn``: a top-level session that the owner started ends a turn
  (not a session of the ``agents`` MCP server or of the terminal client).
- ``plan_task``: a task in the plan of a team leader becomes completed.
- ``questions``: an agent calls ``AskUser`` (``questions.py``).

Media (switch ``media``): a team_report, owner_turn or plan_task notice also
sends the final stills and video of visual work: the ``Media:`` line of the
report, else the media paths that the report cites (``whatsapp_media.py``).
The sidecar sends each file with a caption that starts with ``PREFIX``.

A member turn, a schedule fire and an SOP step never send a notice. No log
line, event or page field holds message text, a phone number or the token.
"""
from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import logging
import os
import re
import secrets
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse

from agentscope_hub import questions, whatsapp_media

LOG = logging.getLogger("agentscope_hub.whatsapp")

PREFIX = "\U0001f916"  # the robot face: the mark of every bot message
CONFIG_DIR = Path(os.environ.get("AGENTSCOPE_HUB_CONFIG", "~/.config/agentscope-hub")).expanduser() / "whatsapp"
STATE_DIR = Path(os.environ.get("AGENTSCOPE_HUB_STATE", "~/.local/share/agentscope")).expanduser()
UI = os.environ.get("AGENTSCOPE_HUB_UI", "http://localhost:3001/apps/agents")
USER = "owner"

KINDS = {
    "team_report": "Team report: a team leader ends a turn and no member of the team runs",
    "owner_turn": "Session report: a session that you started (no team) ends a turn",
    "plan_task": "Plan task: a task in a team plan becomes completed",
    "questions": "Questions: an agent calls AskUser",
}
SETTLE = 45.0  # a session must stay idle this long before its notice
TICK = 10.0
TASK_SCAN = 30.0
ACTIVE_HOURS = 12.0
SUMMARY_CHARS = 350
FULL_REPORT_CHARS = 1200
MAX_OUTBOX = 30
OUTBOX_AGE = 6 * 3600
MAX_TEXT = 17000  # two question texts of 8000 and the header; WhatsApp allows far more
MAX_REFS = 400
MAX_SEEN = 500
MAX_EVENTS = 20
QR_AGE = 120.0
# Sessions that another agent (agents MCP server) or the owner's terminal (ask.py) started:
# their turns send no owner_turn notice.
QUIET_NAMES = (" (MCP)", " (terminal)")


# ---------------------------------------------------------------------------
# Files and settings
# ---------------------------------------------------------------------------
def private_dir(path: Path = CONFIG_DIR) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)
    return path


def token(path: Path | None = None) -> str:
    """The shared secret of the sidecar and the hub (made on first use, mode 0600)."""
    path = path or CONFIG_DIR / "bridge-token"
    with contextlib.suppress(OSError):
        value = path.read_text().strip()
        if len(value) >= 32:
            return value
    private_dir(path.parent)
    value = secrets.token_urlsafe(32)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(value + "\n")
    return value


@dataclass
class Settings:
    enabled: bool = True
    kinds: dict[str, bool] = field(default_factory=lambda: {kind: True for kind in KINDS})
    agent: str = "manager"
    media: bool = True  # send the stills and video of visual work with a notice

    def on(self, kind: str) -> bool:
        return self.enabled and bool(self.kinds.get(kind, False))

    def public(self) -> dict:
        return {"enabled": self.enabled, "kinds": dict(self.kinds), "agent": self.agent, "media": self.media,
                "labels": dict(KINDS)}


def load_settings(path: Path | None = None) -> Settings:
    path = path or CONFIG_DIR / "settings.json"
    out = Settings()
    with contextlib.suppress(OSError, ValueError):
        data = json.loads(path.read_text())
        if isinstance(data, dict):
            if isinstance(data.get("enabled"), bool):
                out.enabled = data["enabled"]
            for kind, value in (data.get("kinds") or {}).items():
                if kind in KINDS and isinstance(value, bool):
                    out.kinds[kind] = value
            if isinstance(data.get("agent"), str) and data["agent"].strip():
                out.agent = data["agent"].strip()[:80]
            if isinstance(data.get("media"), bool):
                out.media = data["media"]
    return out


def save_settings(data: dict, path: Path | None = None) -> Settings:
    path = path or CONFIG_DIR / "settings.json"
    current = load_settings(path)
    if isinstance(data.get("enabled"), bool):
        current.enabled = data["enabled"]
    for kind, value in (data.get("kinds") or {}).items() if isinstance(data.get("kinds"), dict) else []:
        if kind in KINDS and isinstance(value, bool):
            current.kinds[kind] = value
    if isinstance(data.get("agent"), str) and data["agent"].strip():
        current.agent = data["agent"].strip()[:80]
    if isinstance(data.get("media"), bool):
        current.media = data["media"]
    private_dir(path.parent)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        json.dump({"enabled": current.enabled, "kinds": current.kinds, "agent": current.agent,
                   "media": current.media}, handle, indent=1)
    tmp.replace(path)
    return current


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------
@dataclass
class Command:
    kind: str  # new, status, help, question, session, plain, empty
    text: str = ""
    tag: str = ""


NEW = re.compile(r"^(?:/new\b|new\s*:)\s*(.*)$", re.I | re.S)
TAG = re.compile(r"^#\s*([qs])(\d{1,6})\b[\s:,-]*(.*)$", re.I | re.S)


def parse(text: str) -> Command:
    body = (text or "").strip()
    if not body:
        return Command("empty")
    match = NEW.match(body)
    if match:
        return Command("new", match.group(1).strip())
    word = body.lower().lstrip("/").rstrip("!?. ")
    if word == "status":
        return Command("status")
    if word in ("help", "menu", "") or body == "?":
        return Command("help")
    match = TAG.match(body)
    if match:
        kind = "question" if match.group(1).lower() == "q" else "session"
        return Command(kind, match.group(3).strip(), f"{match.group(1).lower()}{match.group(2)}")
    return Command("plain", body)


def accept(payload: dict, sent_ids: set[str] | None = None) -> bool:
    """The hub side of the self-chat rule. The sidecar sends only the owner's
    own messages in the owner's own chat and marks them; anything else, and
    any bot message, is dropped here too."""
    if not isinstance(payload, dict):
        return False
    if payload.get("self_chat") is not True or payload.get("from_me") is not True:
        return False
    if payload.get("group") or payload.get("status"):
        return False
    text = payload.get("text")
    if not isinstance(text, str) or not text.strip():
        return False
    if text.lstrip().startswith(PREFIX):
        return False
    wa_id = str(payload.get("id") or "")
    return bool(wa_id) and wa_id not in (sent_ids or set())


# ---------------------------------------------------------------------------
# Text
# ---------------------------------------------------------------------------
OPEN_HEAD = re.compile(r"^\s*(?:#+\s*|\*\*)?\s*(open\b|open risks|risks?\b|questions?\b|next steps?\b|blockers?\b|"
                       r"not done|to do|todo|what is open)", re.I)
HEAD = re.compile(r"^\s*(#+\s+|\*\*[^*]+\*\*\s*:?\s*$)")


def cut(text: str, limit: int) -> str:
    text = text.strip()
    if len(text) <= limit:
        return text
    short = text[:limit].rsplit(" ", 1)[0].rstrip(",;:")
    return (short or text[:limit]) + " …"


def to_whatsapp(text: str) -> str:
    """Markdown to WhatsApp marks: **bold** -> *bold*, headings -> *bold*."""
    out = []
    for line in text.splitlines():
        heading = re.match(r"^\s*#{1,6}\s+(.*)$", line)
        if heading:
            line = f"*{heading.group(1).strip()}*"
        line = re.sub(r"\*\*(.+?)\*\*", r"*\1*", line)
        out.append(line)
    return "\n".join(out)


def summarize(text: str) -> tuple[str, list[str]]:
    """(first paragraph, up to 3 lines of the first open/risks/questions section)."""
    lines = (text or "").strip().splitlines()
    summary = ""
    paragraph: list[str] = []
    for line in lines + [""]:
        if not line.strip():
            if paragraph:
                summary = " ".join(paragraph)
                break
            continue
        if HEAD.match(line) and not paragraph:
            continue
        paragraph.append(line.strip())
    open_items: list[str] = []
    for index, line in enumerate(lines):
        if not OPEN_HEAD.match(line):
            continue
        tail = re.sub(r"^\s*(?:#+\s*|\*\*)?[^:*]*(?:\*\*)?\s*:?\s*", "", line, count=1).strip()
        if tail and len(tail) > 3 and not line.strip().startswith("#"):
            open_items.append(cut(tail, 140))
        for follow in lines[index + 1:]:
            if not follow.strip():
                if open_items:
                    break
                continue
            if HEAD.match(follow):
                break
            open_items.append(cut(follow.strip().lstrip("-*• ").strip(), 140))
            if len(open_items) >= 3:
                break
        break
    return cut(summary, SUMMARY_CHARS), open_items[:3]


def session_link(info: "SessionInfo") -> str:
    if info.member and info.leader_agent_id and info.leader_session_id:
        return f"{UI}/chat/{info.leader_agent_id}/{info.leader_session_id}/{info.agent_id}"
    return f"{UI}/chat/{info.agent_id}/{info.session_id}"


@dataclass
class SessionInfo:
    session_id: str
    agent_id: str
    agent_name: str = ""
    name: str = ""
    origin: str = "user"
    team_id: str = ""
    team_name: str = ""
    leader: bool = False
    member: bool = False
    leader_session_id: str = ""
    leader_agent_id: str = ""
    member_sessions: list[str] = field(default_factory=list)
    running: bool = False
    updated_at: float = 0.0

    def title(self) -> str:
        if self.leader:
            return f"Team {self.team_name or '?'} ({self.agent_name})"
        if self.member:
            return f"{self.agent_name} in team {self.team_name or '?'}"
        return f"{self.agent_name}: {cut(self.name, 60)}" if self.name else self.agent_name


# ---------------------------------------------------------------------------
# Store: tags, message references, seen ids and events (no message text)
# ---------------------------------------------------------------------------
class Store:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path
        self.data: dict[str, Any] = {"next": 1, "tags": {}, "by_session": {}, "refs": {}, "seen": [],
                                     "events": [], "reported": {}, "sent": []}
        if path is not None:
            with contextlib.suppress(OSError, ValueError):
                loaded = json.loads(path.read_text())
                if isinstance(loaded, dict):
                    for key, value in loaded.items():
                        if key in self.data and isinstance(value, type(self.data[key])):
                            self.data[key] = value

    def save(self) -> None:
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as handle:
            json.dump(self.data, handle, indent=0)
        tmp.replace(self.path)

    # -- session tags -----------------------------------------------------
    def tag(self, session_id: str, agent_id: str) -> str:
        found = self.data["by_session"].get(session_id)
        if found:
            return found
        number = int(self.data["next"])
        self.data["next"] = number + 1
        tag = f"s{number}"
        self.data["tags"][tag] = {"session_id": session_id, "agent_id": agent_id}
        self.data["by_session"][session_id] = tag
        self.save()
        return tag

    def session(self, tag: str) -> dict | None:
        return self.data["tags"].get(tag.lower().lstrip("#"))

    # -- references of bot messages ---------------------------------------
    def remember(self, wa_id: str, ref: dict) -> None:
        refs = self.data["refs"]
        refs[wa_id] = ref
        while len(refs) > MAX_REFS:
            refs.pop(next(iter(refs)))
        self.data["sent"] = (self.data["sent"] + [wa_id])[-MAX_REFS:]
        self.save()

    def ref(self, wa_id: str | None) -> dict | None:
        return self.data["refs"].get(wa_id) if wa_id else None

    def sent_ids(self) -> set[str]:
        return set(self.data["sent"])

    def seen(self, wa_id: str) -> bool:
        """True when this inbound id came before; else remember it."""
        seen = self.data["seen"]
        if wa_id in seen:
            return True
        seen.append(wa_id)
        del seen[:-MAX_SEEN]
        self.save()
        return False

    # -- notices ----------------------------------------------------------
    def reported(self, session_id: str, msg_id: str) -> bool:
        """True when the notice of this reply went already; else remember it."""
        if self.data["reported"].get(session_id) == msg_id:
            return True
        self.data["reported"][session_id] = msg_id
        rows = self.data["reported"]
        while len(rows) > MAX_REFS:
            rows.pop(next(iter(rows)))
        self.save()
        return False

    # -- events -----------------------------------------------------------
    def event(self, kind: str, detail: str = "") -> None:
        self.data["events"] = (self.data["events"] + [
            {"at": int(time.time()), "kind": kind, "detail": detail[:160]}])[-MAX_EVENTS:]
        self.save()
        LOG.info("whatsapp: %s %s", kind, detail[:160])


# ---------------------------------------------------------------------------
# The bridge
# ---------------------------------------------------------------------------
class Bridge:
    def __init__(self, port, store: Store, *, settings=load_settings, book=lambda: questions.BOOK,
                 converter: whatsapp_media.Converter | None = None, choose=whatsapp_media.choose) -> None:
        self.port = port
        self.converter = converter or whatsapp_media.Converter()
        self.choose = choose
        self.store = store
        self.settings = settings
        self.book = book
        self.outbox: list[dict] = []
        self.commands: list[dict] = []
        self.pending: dict[str, dict] = {}  # handed-out item id -> {ref, cleanup, name}
        self.wake = asyncio.Event()
        self.sidecar: dict[str, Any] = {"state": "not_connected", "me": "", "qr": "", "seen_at": 0.0}
        self._tasks: set[asyncio.Task] = set()

    # -- outbox -------------------------------------------------------------
    def send(self, text: str, ref: dict | None = None, quote: str | None = None,
             media: dict | None = None) -> dict:
        """Queue a bot message. ``media`` = {"path", "kind", "name", "cleanup"}: the text is its caption."""
        body = text.strip()
        if len(body) > MAX_TEXT:
            body = body[:MAX_TEXT].rsplit("\n", 1)[0] + "\n…"
        item = {"id": uuid.uuid4().hex, "text": f"{PREFIX} {body}", "quote": quote or None,
                "ref": ref, "at": time.time(), "media": media}
        now = time.time()
        old = [row for row in self.outbox if now - row["at"] >= OUTBOX_AGE]
        self.outbox = [row for row in self.outbox if now - row["at"] < OUTBOX_AGE]
        self.outbox.append(item)
        if len(self.outbox) > MAX_OUTBOX:
            dropped = len(self.outbox) - MAX_OUTBOX
            old += self.outbox[:dropped]
            self.outbox = self.outbox[dropped:]
            self.store.event("outbox_full", f"{dropped} old message(s) dropped")
        for row in old:
            self.converter.discard((row.get("media") or {}).get("cleanup"))
        self.wake.set()
        return item

    async def take(self, wait: float = 25.0) -> dict:
        """The long poll of the sidecar."""
        if not self.outbox and not self.commands:
            self.wake.clear()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self.wake.wait(), wait)
        items, self.outbox = self.outbox, []
        commands, self.commands = self.commands, []
        for item in items:
            media = item.get("media") or {}
            self.pending[item["id"]] = {"ref": item.get("ref") or {}, "cleanup": media.get("cleanup"),
                                        "name": media.get("name"), "tag": (item.get("ref") or {}).get("tag")}
        while len(self.pending) > MAX_REFS:
            self.pending.pop(next(iter(self.pending)))
        messages = []
        for item in items:
            row = {"id": item["id"], "text": item["text"], "quote": item["quote"]}
            if item.get("media"):
                row["media"] = {key: item["media"][key] for key in ("path", "kind", "name")}
            messages.append(row)
        return {"messages": messages, "commands": commands}

    def sent(self, item_id: str, wa_id: str | None, error: str | None = None) -> None:
        row = self.pending.pop(item_id, None) or {}
        self.converter.discard(row.get("cleanup"))  # a cache copy is deleted after the send
        name = row.get("name")
        if error or not wa_id:
            self.store.event("send_failed", (f"{name}: " if name else "") + (error or "no message id")[:120])
            return
        self.store.remember(wa_id, row.get("ref") or {})
        if name:
            self.store.event("media", f"#{row.get('tag') or '?'} {name}")

    def logout(self) -> None:
        self.commands.append({"op": "logout"})
        self.store.event("logout_requested")
        self.wake.set()

    def sidecar_state(self, data: dict) -> None:
        state = str(data.get("state") or "")
        if state not in ("starting", "qr", "connected", "disconnected", "auth_failure", "logged_out"):
            return
        before = self.sidecar.get("state")
        me = str(data.get("me") or "")[:32]
        qr = str(data.get("qr") or "") if state == "qr" else ""
        if qr and not qr.startswith("data:image/png;base64,"):
            qr = ""
        self.sidecar = {"state": state, "me": me if state == "connected" else "", "qr": qr,
                        "seen_at": time.time()}
        if state != before:
            self.store.event("state", state)

    def public(self) -> dict:
        side = dict(self.sidecar)
        age = time.time() - float(side.get("seen_at") or 0)
        if side["state"] != "not_connected" and age > 90:
            side["state"] = "sidecar_offline"
            side["qr"] = ""
        if side.get("qr") and age > QR_AGE:
            side["qr"] = ""
        return {"bridge": side, "settings": self.settings().public(),
                "events": list(reversed(self.store.data["events"])),
                "open_questions": [q.public() for q in self.book().items.values() if q.open()],
                "outbox": len(self.outbox)}

    # -- inbound ------------------------------------------------------------
    async def handle_inbound(self, payload: dict) -> str:
        if not accept(payload, self.store.sent_ids()):
            # The sidecar never sends another chat. Nothing of the payload goes into the event.
            self.store.event("dropped", "not an own message of the self-chat")
            return "dropped"
        wa_id = str(payload["id"])
        if self.store.seen(wa_id):
            return "duplicate"
        text = str(payload["text"]).strip()
        ref = self.store.ref(payload.get("quoted_id"))
        if ref and ref.get("kind") == "question":
            return await self._answer(ref["tag"], text, wa_id)
        if ref and ref.get("kind") == "session":
            command = parse(text)
            if command.kind not in ("new", "status", "help"):
                return await self._route(ref["tag"], text, wa_id)
        command = parse(text)
        self.store.event("command", command.kind)
        if command.kind == "new":
            if not command.text:
                self.send("Write the task after the command, for example: new: examine the hub logs", quote=wa_id)
                return "new_empty"
            return await self._new(command.text, wa_id)
        if command.kind == "status":
            self.send(await self.status_text(), quote=wa_id)
            return "status"
        if command.kind == "question":
            if not command.text:
                self.send(f"Write the answer after #{command.tag}.", quote=wa_id)
                return "question_empty"
            return await self._answer(command.tag, command.text, wa_id)
        if command.kind == "session":
            if not command.text:
                self.send(f"Write the text after #{command.tag}.", quote=wa_id)
                return "session_empty"
            return await self._route(command.tag, command.text, wa_id)
        self.send(await self.help_text(), quote=wa_id)
        return "help"

    async def _answer(self, tag: str, text: str, wa_id: str) -> str:
        result = self.book().answer(tag, text, "WhatsApp chat")
        question = self.book().get(tag)
        if result == "answered":
            self.store.event("answered", f"#{tag} on WhatsApp")
            self.send(f"Answer sent to #{tag}.", quote=wa_id)
        elif result == "closed":
            who = question.answered_by if question else "an earlier answer"
            self.send(f"#{tag} is closed ({who}). This answer was not sent.", quote=wa_id)
        else:
            self.send(f"There is no question #{tag}.", quote=wa_id)
        return f"answer_{result}"

    async def _route(self, tag: str, text: str, wa_id: str) -> str:
        target = self.store.session(tag)
        if target is None:
            self.send(f"There is no session #{tag}. Send status for the list.", quote=wa_id)
            return "route_unknown"
        open_question = self.book().open_for_session(target["session_id"])
        if open_question is not None:
            return await self._answer(open_question.tag, text, wa_id)
        try:
            await self.port.queue(target["session_id"], target["agent_id"], text)
        except Exception as exc:  # noqa: BLE001 - the owner gets the failure
            self.store.event("route_failed", f"#{tag} {type(exc).__name__}")
            self.send(f"The text did not go to #{tag} ({type(exc).__name__}).", quote=wa_id)
            return "route_failed"
        self.store.event("routed", f"#{tag}")
        self.send(f"Queued for #{tag}. It starts when the session is idle.",
                  ref={"kind": "session", "tag": tag}, quote=wa_id)
        return "routed"

    async def _new(self, text: str, wa_id: str) -> str:
        agent = self.settings().agent
        try:
            info = await self.port.new_session(agent, text)
        except Exception as exc:  # noqa: BLE001
            self.store.event("new_failed", type(exc).__name__)
            self.send(f"The new {agent} session did not start ({type(exc).__name__}: {cut(str(exc), 120)}).",
                      quote=wa_id)
            return "new_failed"
        tag = self.store.tag(info.session_id, info.agent_id)
        self.store.event("new_session", f"#{tag} {agent}")
        self.send(f"Started #{tag} ({agent}).\n{session_link(info)}\nQuote-reply this message to send more text.",
                  ref={"kind": "session", "tag": tag}, quote=wa_id)
        return "new"

    # -- texts ------------------------------------------------------------
    async def _active_lines(self) -> list[str]:
        rows = await self.port.active(ACTIVE_HOURS)
        lines = []
        for info in rows[:10]:
            tag = self.store.tag(info.session_id, info.agent_id)
            state = "running" if info.running else "idle"
            lines.append(f"• #{tag} {info.title()} ({state})")
        return lines

    async def help_text(self) -> str:
        lines = ["*Commands* (only in this chat):",
                 "• new: <text> — start a new manager session",
                 "• status — active teams and running members",
                 "• #s3 <text> — send text to session #s3",
                 "• #q7 <answer> — answer question #q7",
                 "• Quote-reply a notice or a question to answer it."]
        active = await self._active_lines()
        lines += ["", "*Active sessions*:", *(active or ["• none in the last 12 hours"])]
        return "\n".join(lines)

    async def status_text(self) -> str:
        rows = await self.port.active(ACTIVE_HOURS)
        lines = ["*Status*"]
        for info in rows[:10]:
            tag = self.store.tag(info.session_id, info.agent_id)
            state = "running" if info.running else "idle"
            line = f"• #{tag} {info.title()} — {state}"
            if info.leader:
                running = await self.port.running_members(info)
                line += f"; members running: {', '.join(running) if running else 'none'}"
            lines.append(line)
        if len(lines) == 1:
            lines.append("• No active session in the last 12 hours.")
        open_rows = [q for q in self.book().items.values() if q.open()]
        if open_rows:
            lines.append("")
            lines.append("*Open questions*: " + ", ".join(f"#{q.tag}" for q in open_rows))
        return "\n".join(lines)

    # -- notices ----------------------------------------------------------
    def turn_notice(self, info: SessionInfo, tag: str, report: str) -> list[str]:
        summary, open_items = summarize(report)
        head = "✅" if info.leader else "☑️"
        lines = [f"{head} #{tag} {info.title()} — the turn is done."]
        if summary:
            lines += ["", to_whatsapp(summary)]
        if open_items:
            lines += ["", "*Open*:", *(f"• {to_whatsapp(row)}" for row in open_items)]
        lines += ["", session_link(info), "Quote-reply to send text to this session."]
        out = ["\n".join(lines)]
        full = report.strip()
        if len(full) <= FULL_REPORT_CHARS and len(full) > len(summary) + 40:
            out.append(to_whatsapp(full))
        return out

    async def notify_turn(self, info: SessionInfo, kind: str, msg_id: str, report: str) -> bool:
        if not self.settings().on(kind) or not report.strip():
            return False
        if self.store.reported(info.session_id, msg_id):
            return False
        tag = self.store.tag(info.session_id, info.agent_id)
        ref = {"kind": "session", "tag": tag}
        for text in self.turn_notice(info, tag, report):
            self.send(text, ref=ref)
        self.store.event("notice", f"{kind} #{tag}")
        self.media_later(info, tag, report)
        return True

    async def notify_tasks(self, info: SessionInfo, done: list[str], total: int, completed: int,
                           texts: str = "") -> bool:
        if not self.settings().on("plan_task") or not done:
            return False
        tag = self.store.tag(info.session_id, info.agent_id)
        names = "\n".join(f"• {cut(subject, 120)}" for subject in done[:5])
        more = f"\n• and {len(done) - 5} more" if len(done) > 5 else ""
        self.send(f"☑️ #{tag} {info.title()}: plan task(s) completed ({completed} of {total} done).\n"
                  f"{names}{more}\n{session_link(info)}", ref={"kind": "session", "tag": tag})
        self.store.event("notice", f"plan_task #{tag}")
        self.media_later(info, tag, texts)
        return True

    # -- media ------------------------------------------------------------
    def media_later(self, info: SessionInfo, tag: str, report: str) -> None:
        """Send the media of a notice after its text. The ffmpeg work runs off the event loop."""
        if not report or not self.settings().media:
            return
        task = asyncio.get_running_loop().create_task(self.send_media(info, tag, report))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def send_media(self, info: SessionInfo, tag: str, report: str) -> int:
        choice = await asyncio.to_thread(self.choose, report)
        if choice.refused:
            self.store.event("media_refused", f"#{tag} " + ", ".join(choice.refused[:4]))
        if choice.empty():
            return 0
        ref = {"kind": "session", "tag": tag}
        count = 0
        rows = [("image", path) for path in choice.images] + [("video", path) for path in choice.videos]
        stills = len(choice.images)
        for index, (kind, path) in enumerate(rows, 1):
            prepare = self.converter.prepare_image if kind == "image" else self.converter.prepare_video
            try:
                ready, cached = await asyncio.to_thread(prepare, path)
            except Exception as exc:  # noqa: BLE001 - the owner still gets the path
                LOG.warning("whatsapp: media preparation failed (%s)", type(exc).__name__)
                ready, cached = None, False
            if ready is None:
                self.store.event("media_failed", f"#{tag} {path.name}")
                self.send(f"⚠️ #{tag} The {kind} {path.name} could not be prepared for WhatsApp.\n"
                          f"Path: {path}\n{session_link(info)}", ref=ref)
                continue
            label = f"still {index}/{stills}" if kind == "image" else "video"
            self.send(f"{'🖼️' if kind == 'image' else '🎞️'} #{tag} {label}: {path.name}", ref=ref,
                      media={"path": str(ready), "kind": kind, "name": path.name,
                             "cleanup": str(ready) if cached else None})
            count += 1
        return count

    def on_question(self, kind: str, question) -> None:
        """The listener of ``questions.BOOK``. It runs in the tool call."""
        if kind == "asked":
            if not self.settings().on("questions"):
                return
            task = asyncio.get_running_loop().create_task(self._question_notice(question))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
        elif kind == "answered" and question.answered_by != "WhatsApp chat" and question.notified:
            self.send(f"#{question.tag} was answered in the {question.answered_by}.",
                      ref={"kind": "question", "tag": question.tag})

    async def _question_notice(self, question) -> None:
        info = None
        with contextlib.suppress(Exception):
            info = await self.port.info(question.session_id)
        who = info.title() if info else "an agent"
        tag_line = ""
        link = ""
        if info is not None:
            tag_line = f" (session #{self.store.tag(info.session_id, info.agent_id)})"
            link = "\n" + session_link(info)
        self.send(f"❓ #{question.tag} from {who}{tag_line}:\n\n{to_whatsapp(questions.render(question))}\n\n"
                  f"Answer: quote-reply this message, or write #{question.tag} <answer>.{link}",
                  ref={"kind": "question", "tag": question.tag})
        question.notified = True
        self.store.event("question", f"#{question.tag}")


# ---------------------------------------------------------------------------
# The completion watcher
# ---------------------------------------------------------------------------
class Watcher:
    """Finds the ends of manager-level turns and the completed plan tasks."""

    def __init__(self, bridge: Bridge, settle: float = SETTLE) -> None:
        self.bridge = bridge
        self.settle = settle
        self.running: set[str] = set()
        self.ended: dict[str, float] = {}
        self.tasks: dict[str, dict[str, str]] = {}  # leader session -> task id -> state
        self.scanned = 0.0

    async def tick(self, now: float | None = None) -> list[str]:
        now = time.time() if now is None else now
        port = self.bridge.port
        running = set(port.running_ids())
        for session_id in self.running - running:
            self.ended[session_id] = now
        for session_id in running:
            self.ended.pop(session_id, None)
        self.running = running
        sent = []
        for session_id, when in list(self.ended.items()):
            if now - when < self.settle:
                continue
            del self.ended[session_id]
            kind = await self.consider(session_id, running)
            if kind:
                sent.append(kind)
        if now - self.scanned >= TASK_SCAN:
            self.scanned = now
            with contextlib.suppress(OSError):
                await asyncio.to_thread(self.bridge.converter.cleanup)
            if await self.scan_tasks():
                sent.append("plan_task")
        return sent

    async def consider(self, session_id: str, running: set[str]) -> str | None:
        """The notice kind for an ended turn, or None (member, schedule, busy team)."""
        port = self.bridge.port
        info = await port.info(session_id)
        if info is None or info.member:
            return None
        if info.leader:
            if any(member in running for member in info.member_sessions):
                return None  # the leader waits for its members
            kind = "team_report"
        elif info.origin == "user" and not info.team_id and not info.name.endswith(QUIET_NAMES):
            kind = "owner_turn"
        else:
            return None
        msg_id, report = await port.last_report(session_id)
        if not msg_id:
            return None
        return kind if await self.bridge.notify_turn(info, kind, msg_id, report) else None

    async def scan_tasks(self) -> bool:
        port = self.bridge.port
        sent = False
        for info, tasks in await port.team_tasks(ACTIVE_HOURS * 4):
            known = self.tasks.get(info.session_id)
            current = {str(t["id"]): str(t["state"]) for t in tasks}
            self.tasks[info.session_id] = current
            if known is None:
                continue  # the first look is the baseline
            rows = [t for t in tasks
                    if t["state"] == "completed" and known.get(str(t["id"])) not in (None, "completed")]
            if rows:
                completed = sum(1 for state in current.values() if state == "completed")
                texts = "\n".join(str(t.get("description") or "") for t in rows)
                sent = await self.bridge.notify_tasks(info, [str(t["subject"]) for t in rows], len(current),
                                                      completed, texts) or sent
        return sent


# ---------------------------------------------------------------------------
# The hub port: storage reads and the public API routes
# ---------------------------------------------------------------------------
def _aware_ts(value) -> float:
    from datetime import timezone

    if value is None:
        return 0.0
    if getattr(value, "tzinfo", None) is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.timestamp()


def _text_of(message) -> str:
    content = getattr(message, "content", None)
    if content is None and isinstance(message, dict):
        content = message.get("content")
    if isinstance(content, str):
        return content
    texts = []
    for block in content or []:
        kind = getattr(block, "type", None) or (block.get("type") if isinstance(block, dict) else None)
        if kind == "text":
            texts.append(getattr(block, "text", None) or (block.get("text") if isinstance(block, dict) else "") or "")
    return texts[-1] if texts else ""


class AppPort:
    def __init__(self, app, api_url: str, user: str = USER) -> None:
        self.app = app
        self.api_url = api_url.rstrip("/")
        self.user = user
        self._agents: dict[str, str] = {}  # session id -> agent id

    @property
    def storage(self):
        return self.app.state.storage

    def running_ids(self) -> set[str]:
        from agentscope_hub.cli_models import REGISTRY

        return set(REGISTRY.running_ids())

    async def _agent_name(self, agent_id: str) -> str:
        with contextlib.suppress(Exception):
            record = await self.storage.get_agent(self.user, agent_id)
            if record is not None:
                return record.data.name
        return "agent"

    async def _agent_of(self, session_id: str) -> str | None:
        if session_id in self._agents:
            return self._agents[session_id]
        for agent in await self.storage.list_agents(self.user):
            for record in await self.storage.list_sessions(self.user, agent.id):
                self._agents[record.id] = agent.id
        return self._agents.get(session_id)

    async def info(self, session_id: str) -> SessionInfo | None:
        running = self.running_ids()
        team_rec, member = None, None
        for record in await self.storage.list_teams(self.user):
            if record.session_id == session_id:
                team_rec = record
                break
            for row in record.data.members or []:
                if row.session_id == session_id:
                    team_rec, member = record, row
                    break
            if team_rec is not None:
                break
        if team_rec is not None and member is None:
            agent_id = team_rec.leader_agent_id or await self._agent_of(session_id)
        elif member is not None:
            agent_id = member.agent_id
        else:
            agent_id = await self._agent_of(session_id)
        if not agent_id:
            return None
        record = await self.storage.get_session(self.user, agent_id, session_id)
        if record is None:
            return None
        info = SessionInfo(session_id=session_id, agent_id=agent_id, agent_name=await self._agent_name(agent_id),
                           name=record.config.name or "", origin=record.origin.type,
                           team_id=record.team_id or "", running=session_id in running,
                           updated_at=_aware_ts(getattr(record, "updated_at", None)))
        if team_rec is not None:
            info.team_id = team_rec.id
            info.team_name = team_rec.data.name
            info.leader_session_id = team_rec.session_id
            info.leader_agent_id = team_rec.leader_agent_id or ""
            info.member_sessions = [row.session_id for row in team_rec.data.members or []]
            info.leader = member is None
            info.member = member is not None
        return info

    async def last_report(self, session_id: str) -> tuple[str, str]:
        messages, _more = await self.storage.list_messages(self.user, session_id, limit=6)
        for message in reversed(messages):
            if getattr(message, "role", None) == "assistant":
                return str(getattr(message, "id", "") or ""), _text_of(message)
        return "", ""

    async def active(self, hours: float) -> list[SessionInfo]:
        running = self.running_ids()
        cutoff = time.time() - hours * 3600
        teams = await self.storage.list_teams(self.user)
        members = {row.session_id for record in teams for row in record.data.members or []}
        out: list[SessionInfo] = []
        for agent in await self.storage.list_agents(self.user):
            for record in await self.storage.list_sessions(self.user, agent.id):
                self._agents[record.id] = agent.id
                if record.id in members or record.origin.type != "user":
                    continue
                changed = _aware_ts(getattr(record, "updated_at", None))
                if record.id not in running and changed < cutoff:
                    continue
                info = await self.info(record.id)
                if info is not None:
                    out.append(info)
        out.sort(key=lambda row: (not row.running, -row.updated_at))
        return out

    async def running_members(self, info: SessionInfo) -> list[str]:
        running = self.running_ids()
        names = []
        for record in await self.storage.list_teams(self.user):
            if record.id != info.team_id:
                continue
            for row in record.data.members or []:
                if row.session_id in running:
                    names.append(await self._agent_name(row.agent_id))
        return names

    async def team_tasks(self, hours: float) -> list[tuple[SessionInfo, list[dict]]]:
        cutoff = time.time() - hours * 3600
        out = []
        for record in await self.storage.list_teams(self.user):
            if _aware_ts(getattr(record, "updated_at", None)) < cutoff or not record.leader_agent_id:
                continue
            session = await self.storage.get_session(self.user, record.leader_agent_id, record.session_id)
            if session is None:
                continue
            tasks = [{"id": t.id, "subject": t.subject, "state": t.state, "description": t.description}
                     for t in session.state.tasks_context.tasks]
            info = await self.info(record.session_id)
            if info is not None:
                out.append((info, tasks))
        return out

    async def queue(self, session_id: str, agent_id: str, text: str) -> None:
        import httpx

        async with httpx.AsyncClient(base_url=self.api_url, timeout=30) as client:
            response = await client.post(f"/sessions/{session_id}/queue", params={"agent_id": agent_id},
                                         headers={"X-User-ID": self.user},
                                         json={"name": "owner", "content": [{"type": "text", "text": text}]})
            response.raise_for_status()

    async def new_session(self, agent_name: str, text: str) -> SessionInfo:
        """The same two calls as the web UI: create the session, then send the message."""
        import httpx

        agent_id = next((a.id for a in await self.storage.list_agents(self.user) if a.data.name == agent_name), None)
        if agent_id is None:
            raise LookupError(f"no agent named {agent_name!r}")
        async with httpx.AsyncClient(base_url=self.api_url, timeout=60) as client:
            headers = {"X-User-ID": self.user}
            response = await client.post("/sessions/", headers=headers, json={"agent_id": agent_id})
            response.raise_for_status()
            session_id = response.json()["session_id"]
            self._agents[session_id] = agent_id
            message = {"name": "owner", "role": "user", "content": [{"type": "text", "text": text}]}
            response = await client.post("/chat/", headers=headers,
                                         json={"agent_id": agent_id, "session_id": session_id, "input": message})
            response.raise_for_status()
        return SessionInfo(session_id=session_id, agent_id=agent_id, agent_name=agent_name)


# ---------------------------------------------------------------------------
# Routes and the hub task
# ---------------------------------------------------------------------------
BRIDGE: Bridge | None = None


def install(app, api_url: str) -> Bridge:
    global BRIDGE
    BRIDGE = Bridge(AppPort(app, api_url), Store(STATE_DIR / "whatsapp-bridge.json"))
    questions.BOOK.listeners.append(BRIDGE.on_question)
    return BRIDGE


async def loop(bridge: Bridge) -> None:
    """The hub task. It makes the sidecar token first, so the sidecar can start."""
    await asyncio.sleep(1)  # a short test lifespan ends before any file write
    try:
        token()
    except OSError as exc:
        LOG.warning("whatsapp: the bridge token was not made (%s)", type(exc).__name__)
    watcher = Watcher(bridge)
    while True:
        await asyncio.sleep(TICK)
        try:
            await watcher.tick()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - the next tick tries again
            LOG.warning("whatsapp: the watcher tick failed (%s)", type(exc).__name__)


def add_routes(root, here: Path) -> None:
    def bridge() -> Bridge:
        if BRIDGE is None:
            raise HTTPException(503, "the WhatsApp bridge is not ready")
        return BRIDGE

    async def body(request: Request) -> dict:
        with contextlib.suppress(ValueError):
            data = await request.json()
            if isinstance(data, dict):
                return data
        return {}

    def sidecar(request: Request) -> Bridge:
        given = request.headers.get("x-bridge-token", "")
        if not given or not hmac.compare_digest(given, token()):
            raise HTTPException(403, "bad bridge token")
        return bridge()

    @root.get("/whatsapp")
    async def whatsapp_page() -> HTMLResponse:
        return HTMLResponse((here / "whatsapp.html").read_text(encoding="utf-8"),
                            headers={"Cache-Control": "no-store"})

    @root.get("/hub-api/whatsapp")
    async def whatsapp_state() -> dict:
        return bridge().public()

    @root.put("/hub-api/whatsapp/settings")
    async def whatsapp_settings(request: Request) -> dict:
        save_settings(await body(request))
        return bridge().public()

    @root.post("/hub-api/whatsapp/logout")
    async def whatsapp_logout() -> dict:
        bridge().logout()
        return bridge().public()

    @root.post("/hub-api/whatsapp/bridge/state")
    async def sidecar_state(request: Request) -> dict:
        sidecar(request).sidecar_state(await body(request))
        return {"ok": True}

    @root.get("/hub-api/whatsapp/bridge/outbox")
    async def sidecar_outbox(request: Request, wait: float = 25.0) -> dict:
        return await sidecar(request).take(min(max(wait, 0.0), 50.0))

    @root.post("/hub-api/whatsapp/bridge/sent")
    async def sidecar_sent(request: Request) -> dict:
        data = await body(request)
        sidecar(request).sent(str(data.get("id") or ""), str(data.get("wa_id") or "") or None,
                              str(data.get("error") or "") or None)
        return {"ok": True}

    @root.post("/hub-api/whatsapp/bridge/inbound")
    async def sidecar_inbound(request: Request) -> dict:
        return {"result": await sidecar(request).handle_inbound(await body(request))}
