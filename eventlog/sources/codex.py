"""Codex rollouts: ``~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl`` and ``~/.codex/archived_sessions/*.jsonl``.

Mapping (design item d), only ``response_item`` records and the first ``session_meta``:

- ``session_meta.base_instructions`` and ``message`` with role ``developer`` or ``system`` -> ``system_prompt``
  (the writer stores each text once for each SHA-256).
- ``message`` role ``user`` -> ``user_msg``; role ``assistant`` -> ``assistant_msg``.
- ``reasoning`` -> ``assistant_msg`` with ``role='reasoning'``, summary text only (no encrypted content).
- ``agent_message`` (a message between Codex agents) -> ``team_msg``, the plain text parts only.
- ``function_call``, ``custom_tool_call``, ``local_shell_call`` and every other ``*_call`` -> ``tool_call``.
- ``*_call_output`` -> ``tool_result``; the tool name comes from the call with the same ``call_id``.
- ``input_image`` parts (base64 data URLs) go to ``meta.images`` and a marker in ``content``; audio gets a marker.
- Not stored: ``event_msg``, ``token_count``, ``turn_context``, ``world_state``, ``compacted``, ``additional_tools``.

``session_id`` = ``session_meta.id`` (else the UUID in the file name). ``project`` = the ``cwd`` of the session.
``source_key`` = ``codex:<rollout UUID>:<line number>`` (with ``:<n>`` for the second event of one line).
"""
from __future__ import annotations

import re
from pathlib import Path

from eventlog.sources._common import HOME, JsonlTailer, as_text, data_url_info, image_marker, remember

ROOT = HOME / ".codex"
UUID = re.compile(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.jsonl$")
SKIP_ITEMS = {"additional_tools", "compaction", "compacted", "ghost_snapshot"}


def parts_text(parts, images: list) -> str:
    """Text of a Codex content list (``input_text``, ``output_text``, ``input_image``, ``input_audio``...)."""
    if isinstance(parts, str):
        return parts
    if not isinstance(parts, list):
        return as_text(parts)
    out = []
    for part in parts:
        if not isinstance(part, dict):
            out.append(as_text(part))
            continue
        ptype = part.get("type")
        if ptype in ("input_text", "output_text", "text", "summary_text"):
            out.append(part.get("text") or "")
        elif ptype == "input_image":
            info = data_url_info(part.get("image_url") or "") or {"sha256": None, "media_type": "image",
                                                                    "bytes": 0, "url": part.get("image_url")}
            images.append(info)
            out.append(image_marker(info))
        elif ptype == "input_audio":
            info = data_url_info(part.get("audio_url") or "") or {"media_type": "audio", "bytes": 0}
            out.append(image_marker(info, "audio"))
        elif ptype == "encrypted_content":
            continue
        else:
            out.append(as_text(part))
    return "\n".join(p for p in out if p)


class CodexSource(JsonlTailer):
    name = "codex"
    host = "codex"

    def __init__(self, writer, hub_map=None, root: str | Path | None = None):
        super().__init__(writer, hub_map)
        self.root = Path(root) if root else ROOT

    def files(self) -> list[Path]:
        found = list((self.root / "sessions").glob("*/*/*/rollout-*.jsonl"))
        found += list((self.root / "archived_sessions").glob("*.jsonl"))
        found += list(self.root.glob("rollout-*.jsonl"))
        return sorted(found, key=lambda p: str(p))

    def new_context(self, path: Path) -> dict:
        match = UUID.search(path.name)
        rollout = match.group(1) if match else path.stem
        return {"rollout": rollout, "session": rollout, "cwd": None, "meta_seen": False, "calls": {}}

    def map_record(self, path: Path, ctx: dict, line_no: int, record) -> list[dict]:
        if not isinstance(record, dict):
            return []
        rtype = record.get("type")
        payload = record.get("payload") or {}
        if not isinstance(payload, dict):
            return []
        if rtype == "session_meta":
            if ctx["meta_seen"]:
                return []
            ctx["meta_seen"] = True
            ctx["session"] = payload.get("id") or payload.get("session_id") or ctx["session"]
            ctx["cwd"] = payload.get("cwd") or ctx["cwd"]
            instructions = payload.get("base_instructions")
            text = instructions.get("text") if isinstance(instructions, dict) else instructions
            if isinstance(text, str) and text.strip():
                return [self._event(path, ctx, line_no, record, "system_prompt", text, role="system")]
            return []
        if rtype == "turn_context":
            ctx["cwd"] = payload.get("cwd") or ctx["cwd"]
            return []
        if rtype != "response_item":
            return []
        ptype = payload.get("type") or ""
        if ptype in SKIP_ITEMS:
            return []
        images: list = []
        if ptype == "message":
            role = payload.get("role")
            text = parts_text(payload.get("content"), images)
            if not text.strip():
                return []
            kind = {"user": "user_msg", "assistant": "assistant_msg"}.get(role, "system_prompt")
            meta = {"phase": payload.get("phase")} if payload.get("phase") else {}
            return [self._event(path, ctx, line_no, record, kind, text, role=role, images=images, meta=meta)]
        if ptype == "reasoning":
            text = parts_text(payload.get("summary"), images)
            if not text.strip():
                return []
            return [self._event(path, ctx, line_no, record, "assistant_msg", text, role="reasoning")]
        if ptype == "agent_message":
            text = parts_text(payload.get("content"), images)
            if not text.strip():
                return []
            meta = {"author": payload.get("author"), "recipient": payload.get("recipient")}
            return [self._event(path, ctx, line_no, record, "team_msg", text, role="agent", meta=meta)]
        if ptype.endswith("_call_output") or ptype.endswith("_output"):
            call_id = payload.get("call_id")
            text = parts_text(payload.get("output"), images)
            return [self._event(path, ctx, line_no, record, "tool_result", text, role="tool", images=images,
                                tool=ctx["calls"].get(call_id), meta={"call_id": call_id})]
        if ptype.endswith("_call"):
            name = payload.get("name") or ptype
            if payload.get("namespace"):
                name = f"{payload['namespace']}.{name}"
            call_id = payload.get("call_id") or payload.get("id")
            if call_id:
                remember(ctx["calls"], call_id, name)
            if "arguments" in payload:
                body = payload.get("arguments")
            elif "input" in payload:
                body = payload.get("input")
            elif "action" in payload:
                body = payload.get("action")
            else:
                body = {k: v for k, v in payload.items() if k not in ("type", "id", "status", "call_id",
                                                                      "internal_chat_message_metadata_passthrough")}
            return [self._event(path, ctx, line_no, record, "tool_call", as_text(body), role="assistant", tool=name,
                                meta={"call_id": call_id})]
        return []

    def _event(self, path, ctx, line_no, record, kind, content, role=None, images=None, tool=None, meta=None):
        meta = {k: v for k, v in (meta or {}).items() if v is not None}
        meta["origin"] = f"{path}:{line_no}"
        if images:
            meta["images"] = images
        event = {"host": self.host, "session_id": ctx["session"], "ts": record.get("timestamp"), "kind": kind,
                 "role": role, "project": ctx.get("cwd"), "tool": tool, "content": content,
                 "source_key": f"codex:{ctx['rollout']}:{line_no}", "meta": meta}
        event.update(self.hub_map.apply(self.writer, ctx["session"], ctx["session"]))
        return event
