"""Dream: learn from one agent's idle sessions, then remove them.

The agent page button calls this. A dream reads the sessions that are
not in a turn. A user correction becomes one lesson on the skill or
workflow that the agent used. The sessions are written into one note.
The caller removes the idle sessions only after that note is on disk.
A session that is in a turn stays, and its text stays out of the note.

Owner decision (2026-12-10, event-log memory): the caller also posts the
note to the event log, and it removes a session only when the event log has
all of that session's hub messages (``memory_api.dream_gate``). The event log
then keeps the text of each removed session. When the writer does not answer,
Dream removes no session.
"""
from __future__ import annotations

import contextlib
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path

# A lesson is one short correction. A longer message stays in the note.
MAX_LESSON = 400
MAX_LESSONS = 20
MAX_LINE = 2000
PROTECTED = frozenset({"karpathy-guidelines"})
HEADING = "## Dream lessons"
DURABLE = re.compile(
    r"\b(always|never|do not|don't|from now on|next time|must not)\b",
    re.I,
)
SECRET = re.compile(
    r"(api[_-]?key|token|password|secret|authorization)\s*[:=]",
    re.I,
)
PATH_NAME = re.compile(r"skills/([\w.-]+)/SKILL\.md|prompts/([\w.-]+)\.prompt\.md")
IMPERATIVE = (
    "use ", "do ", "stop ", "keep ", "add ", "remove ", "change ", "make ",
    "write ", "read ", "follow ", "put ", "move ", "fix ", "run ", "call ",
    "load ", "prefer ", "avoid ", "do not ", "don't ", "never ", "always ",
    "must not ",
)

_busy: set[str] = set()


def begin(agent_id: str) -> bool:
    """True when this agent can start a dream. A second dream waits."""
    if agent_id in _busy:
        return False
    _busy.add(agent_id)
    return True


def end(agent_id: str) -> None:
    _busy.discard(agent_id)


def catalog(root: Path) -> dict[str, Path]:
    """Skill and workflow files under ``root``, by their short name."""
    found: dict[str, Path] = {}
    skills = root / "skills"
    if skills.is_dir():
        for path in skills.glob("*/SKILL.md"):
            if path.parent.name not in PROTECTED:
                found[path.parent.name] = path
    prompts = root / "prompts"
    if prompts.is_dir():
        for path in prompts.glob("*.prompt.md"):
            found[path.name.removesuffix(".prompt.md")] = path
    return found


def primary_skill(prompt: str, files: dict[str, Path]) -> Path | None:
    """The first skill that the agent prompt names."""
    for match in PATH_NAME.finditer(prompt or ""):
        name = match.group(1)
        if name and name in files:
            return files[name]
    return None


def _norm(text: str) -> str:
    return " ".join(text.lower().split())


def _names(text: str) -> list[str]:
    found = []
    for match in PATH_NAME.finditer(text or ""):
        name = match.group(1) or match.group(2)
        if name and name not in found:
            found.append(name)
    return found


def lesson_text(text: str) -> str | None:
    """One correction, or None when the message is a task or a secret."""
    if SECRET.search(text or ""):
        return None
    clean = " ".join((text or "").split())
    if len(clean) < 12 or len(clean) > MAX_LESSON or "```" in (text or ""):
        return None
    durable = DURABLE.search(clean) is not None
    if clean.endswith("?") and not durable:
        return None
    lower = clean.lower()
    if not durable and not lower.startswith(IMPERATIVE):
        return None
    return clean


def _remember(seen: list[str], name: str, files: dict[str, Path]) -> None:
    if name not in files:
        return
    if name in seen:
        seen.remove(name)
    seen.append(name)


def _target(seen: list[str], lesson: str, files: dict[str, Path],
            primary: Path | None, durable: bool) -> Path | None:
    if seen:
        return files[seen[-1]]
    for name in sorted(files, key=len, reverse=True):
        if len(name) < 3:
            continue
        if re.search(rf"\b{re.escape(name)}\b", lesson, re.I):
            return files[name]
    if durable and primary is not None:
        return primary
    return None


def _public(text: str) -> str:
    if SECRET.search(text or ""):
        return "[removed: the message contained a credential]"
    clean = " ".join(text.split())
    return clean[:MAX_LINE]


def _has(text: str, sentence: str) -> bool:
    return _norm(sentence) in _norm(text)


def insert_lesson(text: str, date: str, sentence: str) -> str:
    """Append one bullet under ``## Dream lessons``. The next section stays."""
    if _has(text, sentence):
        return text
    bullet = f"- {date}: {sentence}"
    marker = f"{HEADING}\n"
    if HEADING not in text:
        base = text if text.endswith("\n") else text + "\n"
        return base + "\n" + marker + "\n" + bullet + "\n"
    start = text.index(HEADING) + len(HEADING)
    rest = text[start:]
    follow = re.search(r"\n## ", rest)
    if follow:
        at = start + follow.start()
        return text[:at].rstrip() + "\n" + bullet + "\n" + text[at:]
    return text.rstrip() + "\n" + bullet + "\n"


def _slug(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")
    return slug or "agent"


def run_dream(agent_name: str, agent_prompt: str, sessions: list[dict], *,
              root: Path, dreams_dir: Path, now: datetime | None = None) -> dict:
    """Write the lessons and one note. Return the idle session ids to remove.

    ``sessions`` items have ``id``, ``name``, ``running`` and ``messages``.
    Each message has ``role``, ``text`` and ``tools`` (raw tool input).
    A running session is listed in ``kept`` and is not read.
    """
    files = catalog(root)
    primary = primary_skill(agent_prompt, files)
    moment = now or datetime.now(timezone.utc)
    date = moment.date().isoformat()
    idle = [item for item in sessions if not item.get("running")]
    kept = [str(item.get("id")) for item in sessions if item.get("running")]
    if not idle:
        return {"status": "running" if kept else "empty", "agent": agent_name,
                "note": None, "updated": [], "noted": [], "kept": kept, "clear_ids": []}

    chosen: list[tuple[Path | None, str]] = []
    seen_keys: set[tuple[str, str]] = set()
    bodies = []
    for item in idle:
        seen: list[str] = []
        first_user = True
        lines = []
        for message in item.get("messages") or []:
            blob = (message.get("text") or "") + "\n" + "\n".join(message.get("tools") or [])
            for name in _names(blob):
                _remember(seen, name, files)
            role = message.get("role")
            raw = message.get("text") or ""
            if role == "user" and raw.strip():
                lesson = lesson_text(raw)
                durable = bool(lesson and DURABLE.search(lesson))
                # The first message is a lesson only when it states a rule.
                # A later correction is a lesson. A later correction with no
                # skill stays in the note, unless the rule is durable.
                if lesson and (not first_user or durable):
                    path = _target(seen, lesson, files, primary, durable)
                    key = (str(path) if path else "", _norm(lesson))
                    if key not in seen_keys and len(chosen) < MAX_LESSONS:
                        seen_keys.add(key)
                        chosen.append((path, lesson))
                first_user = False
            if role in ("user", "assistant") and raw.strip():
                lines.append((role, _public(raw)))
        bodies.append({"id": str(item.get("id")), "name": item.get("name") or item.get("id"),
                       "skills": [name for name in seen if name in files], "lines": lines})

    updated = []
    noted = []
    by_file: dict[Path, list[str]] = {}
    for path, lesson in chosen:
        if path is None:
            noted.append(lesson)
            continue
        by_file.setdefault(path, []).append(lesson)
    for path, lessons in by_file.items():
        original = path.read_text(encoding="utf-8")
        new = original
        applied = []
        for lesson in lessons:
            nxt = insert_lesson(new, date, lesson)
            if nxt != new:
                new = nxt
                applied.append(lesson)
            else:
                noted.append(lesson)
        if new != original:
            path.write_text(new, encoding="utf-8")
            rel = path.relative_to(root).as_posix()
            updated.extend({"path": rel, "lesson": lesson} for lesson in applied)

    note = _note(agent_name, date, bodies, updated, noted, kept)
    dreams_dir.mkdir(parents=True, exist_ok=True)
    folder = dreams_dir / _slug(agent_name)
    folder.mkdir(parents=True, exist_ok=True)
    stamp = moment.strftime("%Y%m%dT%H%M%SZ")
    path = folder / f"{stamp}.md"
    path.write_text(note, encoding="utf-8")
    (folder / "latest.md").write_text(note, encoding="utf-8")
    return {"status": "done", "agent": agent_name, "note": str(path), "updated": updated,
            "noted": noted, "kept": kept, "clear_ids": [item["id"] for item in bodies]}


def _note(agent: str, date: str, bodies: list[dict], updated: list[dict],
          noted: list[str], kept: list[str]) -> str:
    lines = [f"# Dream: {agent}", "", f"Date: {date}", f"Idle sessions: {len(bodies)}",
             f"Sessions in a turn: {len(kept)}", "", "## Lessons", ""]
    if not updated and not noted:
        lines.append("No lesson. The sessions had no correction to keep.")
    for item in updated:
        lines.append(f"- {item['path']}: {item['lesson']}")
    for lesson in noted:
        lines.append(f"- (note only): {lesson}")
    if kept:
        lines += ["", "## Sessions that stay", ""]
        lines.extend(f"- {item}" for item in kept)
    lines += ["", "## Sessions", ""]
    for body in bodies:
        lines.append(f"### {body['name']} ({body['id']})")
        lines.append("")
        if body["skills"]:
            lines.append("Used: " + ", ".join(body["skills"]))
            lines.append("")
        if not body["lines"]:
            lines.append("(no messages)")
            lines.append("")
            continue
        for role, text in body["lines"]:
            who = "User" if role == "user" else "Agent"
            lines.append(f"{who}: {text}")
            lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def pack_message(message) -> dict:
    """One stored message as ``role``, ``text`` and tool-input strings."""
    content = getattr(message, "content", None)
    if content is None and isinstance(message, dict):
        content = message.get("content")
    tools = []
    if isinstance(content, (list, tuple)):
        for block in content:
            kind = block.get("type") if isinstance(block, dict) else getattr(block, "type", None)
            if kind == "tool_call":
                raw = block.get("input") if isinstance(block, dict) else getattr(block, "input", "")
                tools.append(raw or "")
    if hasattr(message, "get_text_content"):
        text = message.get_text_content() or ""
    elif isinstance(message, dict):
        text = message.get("text") or ""
    else:
        text = ""
    role = message.get("role") if isinstance(message, dict) else getattr(message, "role", "")
    return {"role": role, "text": text, "tools": tools}


async def load_messages(storage, user_id: str, session_id: str, cap: int = 2000) -> list[dict]:
    """Every stored message of one session, oldest first."""
    collected = []
    before = None
    seen: set[str] = set()
    while len(collected) < cap:
        page, has_more = await storage.list_messages(
            user_id, session_id, limit=200, before=before)
        fresh = [item for item in page if getattr(item, "id", None) not in seen]
        if not fresh:
            break
        for item in fresh:
            seen.add(item.id)
        collected = fresh + collected
        if not has_more:
            break
        before = fresh[0].id
    return [pack_message(item) for item in collected[:cap]]


async def count_messages(storage, user_id: str, session_id: str) -> int:
    """The number of stored messages of one session, with no cap (the Dream gate)."""
    count = 0
    before = None
    seen: set[str] = set()
    while True:
        page, has_more = await storage.list_messages(user_id, session_id, limit=200, before=before)
        fresh = [item for item in page if getattr(item, "id", None) not in seen]
        if not fresh:
            break
        for item in fresh:
            seen.add(item.id)
        count += len(fresh)
        if not has_more:
            break
        before = fresh[0].id
    return count


async def stop_cli(registry, session_ids: set[str]) -> list[str]:
    """Stop an idle CLI process for a session that Dream removed."""
    stopped = []
    for key, session in list(registry.sessions.items()):
        sid = str(getattr(session, "key", "")).split(":", 1)[0]
        if sid not in session_ids or getattr(session, "in_turn", False):
            continue
        stop = getattr(session, "stop_process", None)
        if stop is not None:
            await stop(1.0)
        _drop_cli_files(session)
        registry.sessions.pop(key, None)
        stopped.append(sid)
    return stopped


def _drop_cli_files(session) -> None:
    state = getattr(session, "state_path", None)
    if isinstance(state, Path) and state.is_file() and state.parent.name == "cli-sessions":
        with contextlib.suppress(OSError):
            state.unlink()
    files = getattr(session, "files_dir", None)
    if isinstance(files, Path) and files.is_dir() and files.parent.name == "cli-sessions":
        shutil.rmtree(files, ignore_errors=True)
