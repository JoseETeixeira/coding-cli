"""Claude Code transcripts: ``~/.claude/projects/<project>/<session>.jsonl`` and ``<session>/subagents/agent-*.jsonl``.

Mapping (design item d):

- ``user`` text (a string or ``text`` blocks) -> ``user_msg`` (the writer strips ``<reme-context>``).
- ``assistant`` ``text`` -> ``assistant_msg``; ``tool_use`` (and ``server_tool_use``) -> ``tool_call`` with
  ``tool`` = name and content = the JSON input.
- ``tool_result`` blocks -> ``tool_result``. The tool name comes from the ``tool_use`` with the same id. When the
  result is a preview of a persisted output (``.../tool-results/<name>.txt``) and that file still exists, the event
  gets ``full_text`` and ``meta.full_path`` (owner decision Q3: the writer keeps the full text in ``blobs``).
- ``image`` blocks go to ``meta.images`` and a short marker in ``content``.
- Not stored: ``thinking``, ``redacted_thinking``, ``system``, ``attachment``, ``queue-operation``, ``cost-state``,
  ``api-request*``, ``last-prompt`` and the other bookkeeping records.

``session_id`` is the file name (the Claude session id). A subagent file gets ``<parent session>/<agent-id>`` and
``meta.parent_session``. ``source_key`` = ``claude:<record uuid>:<block index>``.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from eventlog.sources._common import HOME, JsonlTailer, as_text, image_info, image_marker, remember

ROOT = HOME / ".claude/projects"
PERSISTED = re.compile(r"(/[^\s\"'<>]*/tool-results/[^\s/\"'<>]+\.txt)")
TOOL_CALL_BLOCKS = ("tool_use", "server_tool_use", "mcp_tool_use")
TOOL_RESULT_BLOCKS = ("tool_result", "web_search_tool_result", "web_fetch_tool_result", "mcp_tool_result",
                      "code_execution_tool_result", "bash_code_execution_tool_result")
SKIP_BLOCKS = ("thinking", "redacted_thinking")


def result_text(content, images: list) -> str:
    """Text of a ``tool_result`` content (a string or a list of blocks); image blocks go to ``images``."""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return as_text(content)
    parts = []
    for block in content:
        if not isinstance(block, dict):
            parts.append(as_text(block))
        elif block.get("type") == "text":
            parts.append(block.get("text") or "")
        elif block.get("type") == "image":
            info = _image(block)
            images.append(info)
            parts.append(image_marker(info))
        else:
            parts.append(as_text(block))
    return "\n".join(parts)


def _image(block: dict) -> dict:
    source = block.get("source") or {}
    if source.get("type") == "base64":
        return image_info(source.get("data") or "", source.get("media_type"))
    return {"sha256": None, "media_type": source.get("media_type") or source.get("type"), "bytes": 0,
            "url": source.get("url")}


class ClaudeSource(JsonlTailer):
    name = "claude"
    host = "claude_code"

    def __init__(self, writer, hub_map=None, root: str | Path | None = None, blob_max_bytes: int | None = None):
        super().__init__(writer, hub_map)
        self.root = Path(root) if root else ROOT
        cap = blob_max_bytes or (writer.config.get("blob_max_bytes") if hasattr(writer, "config") else None)
        self.blob_max_bytes = int(cap or 64 * 1024**2)

    def files(self) -> list[Path]:
        if not self.root.is_dir():
            return []
        found = list(self.root.glob("*/*.jsonl")) + list(self.root.glob("*/*/subagents/*.jsonl"))
        return sorted(found, key=lambda p: (p.stat().st_mtime if p.exists() else 0, str(p)))

    def new_context(self, path: Path) -> dict:
        if path.parent.name == "subagents":
            parent = path.parent.parent.name
            return {"session": f"{parent}/{path.stem}", "native": parent, "parent": parent, "calls": {}}
        return {"session": path.stem, "native": path.stem, "parent": None, "calls": {}}

    def _full_text(self, text: str) -> tuple[str | None, str | None]:
        match = PERSISTED.search(text or "")
        if not match:
            return None, None
        full_path = Path(match.group(1))
        try:
            if not full_path.is_file() or full_path.stat().st_size > self.blob_max_bytes:
                return None, str(full_path)
            return full_path.read_text(encoding="utf-8", errors="replace"), str(full_path)
        except OSError:
            return None, str(full_path)

    def map_record(self, path: Path, ctx: dict, line_no: int, record) -> list[dict]:
        if not isinstance(record, dict) or record.get("type") not in ("user", "assistant"):
            return []
        message = record.get("message") or {}
        uuid = record.get("uuid") or f"{ctx['session']}:{line_no}"
        base = {"host": self.host, "session_id": ctx["session"], "ts": record.get("timestamp"),
                "project": record.get("cwd"), "role": message.get("role") or record["type"]}
        base.update(self.hub_map.apply(self.writer, ctx["session"], ctx.get("native")))
        meta_base = {"origin": f"{path}:{line_no}"}
        if ctx.get("parent"):
            meta_base["parent_session"] = ctx["parent"]
        for flag in ("isMeta", "isCompactSummary", "isSidechain"):
            if record.get(flag) and not (flag == "isSidechain" and ctx.get("parent")):
                meta_base[flag] = True
        content = message.get("content")
        blocks = [{"type": "text", "text": content}] if isinstance(content, str) else content
        if not isinstance(blocks, list):
            return []
        events = []
        for index, block in enumerate(blocks):
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            key = f"claude:{uuid}:{index}"
            meta = dict(meta_base)
            if btype in SKIP_BLOCKS:
                continue
            if btype == "text":
                text = block.get("text") or ""
                if not text.strip():
                    continue
                kind = "user_msg" if record["type"] == "user" else "assistant_msg"
                events.append(dict(base, kind=kind, content=text, source_key=key, meta=meta))
            elif btype == "image":
                info = _image(block)
                meta["images"] = [info]
                kind = "user_msg" if record["type"] == "user" else "assistant_msg"
                events.append(dict(base, kind=kind, content=image_marker(info), source_key=key, meta=meta))
            elif btype in TOOL_CALL_BLOCKS:
                name = block.get("name") or btype
                if block.get("id"):
                    remember(ctx["calls"], block["id"], name)
                    meta["tool_use_id"] = block["id"]
                events.append(dict(base, kind="tool_call", tool=name, content=as_text(block.get("input")),
                                   source_key=key, meta=meta))
            elif btype in TOOL_RESULT_BLOCKS:
                images: list = []
                text = result_text(block.get("content"), images)
                tool_id = block.get("tool_use_id")
                meta["tool_use_id"] = tool_id
                if block.get("is_error"):
                    meta["is_error"] = True
                if images:
                    meta["images"] = images
                event = dict(base, kind="tool_result", tool=ctx["calls"].get(tool_id), content=text,
                             source_key=key, meta=meta)
                full_text, full_path = self._full_text(text)
                if full_path:
                    meta["full_path"] = full_path
                if full_text is not None:
                    event["full_text"] = full_text
                elif full_path:
                    meta["full_missing"] = True
                events.append(event)
            else:
                kind = "tool_call" if record["type"] == "assistant" else "tool_result"
                events.append(dict(base, kind=kind, tool=btype, content=as_text(block), source_key=key, meta=meta))
        return events


def _dump(obj) -> str:  # pragma: no cover - debugging help
    return json.dumps(obj, ensure_ascii=False)[:400]
