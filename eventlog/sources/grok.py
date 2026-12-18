"""Grok sessions: ``~/.grok/sessions/<url-encoded cwd>/<session uuid>/chat_history.jsonl``.

One JSON object per line, with ``type``:

- ``system`` -> ``system_prompt``; ``user`` -> ``user_msg`` (``meta.synthetic`` for ``synthetic_reason`` lines);
- ``assistant`` -> ``assistant_msg`` (when it has text) and one ``tool_call`` for each item of ``tool_calls``;
- ``tool_result`` -> ``tool_result`` (tool name from the call with the same id; ``images`` go to ``meta.images``);
- ``reasoning`` -> ``assistant_msg`` with ``role='reasoning'``, summary text only.

The lines have no time. A user line with ``prompt_index`` takes ``created_at`` of that prompt from
``rewind_points.jsonl``; the other lines take the last known time (first ``summary.json`` ``created_at``). The
``meta.ts_approx`` flag marks these times. ``project`` = ``summary.json`` ``info.cwd`` or the decoded folder name.

``source_key`` = ``grok:<session uuid>:<line number>:<sha16 of the line>`` (plus ``:<n>`` for the n-th event of a
line). The line hash keeps a rewind (Grok rewrites the file shorter) from hiding the new lines.
Grok's own ``session_search.sqlite`` is not a source (design item d).
"""
from __future__ import annotations

import json
import urllib.parse
from pathlib import Path

from eventlog.sources._common import HOME, JsonlTailer, as_text, data_url_info, image_marker, remember, sha16

ROOT = HOME / ".grok/sessions"


def _text(content, images: list) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return as_text(content)
    out = []
    for block in content:
        if isinstance(block, dict) and block.get("type") in ("text", "input_text", "output_text", "summary_text"):
            out.append(block.get("text") or "")
        elif isinstance(block, dict) and block.get("type") in ("image", "image_url", "input_image"):
            url = block.get("url") or block.get("image_url") or ""
            if isinstance(url, dict):
                url = url.get("url") or ""
            info = data_url_info(url) or {"sha256": None, "media_type": "image", "bytes": 0}
            images.append(info)
            out.append(image_marker(info))
        else:
            out.append(as_text(block))
    return "\n".join(p for p in out if p)


class GrokSource(JsonlTailer):
    name = "grok"
    host = "grok"

    def __init__(self, writer, hub_map=None, root: str | Path | None = None):
        super().__init__(writer, hub_map)
        self.root = Path(root) if root else ROOT

    def files(self) -> list[Path]:
        if not self.root.is_dir():
            return []
        return sorted(self.root.glob("*/*/chat_history.jsonl"))

    def new_context(self, path: Path) -> dict:
        folder = path.parent
        cwd, ts = urllib.parse.unquote(folder.parent.name), None
        try:
            summary = json.loads((folder / "summary.json").read_text(encoding="utf-8"))
            cwd = (summary.get("info") or {}).get("cwd") or cwd
            ts = summary.get("created_at")
        except (OSError, ValueError, AttributeError):
            pass
        if not ts:
            ts = path.stat().st_mtime
        return {"session": folder.name, "cwd": cwd, "ts": ts, "calls": {}}

    @staticmethod
    def _prompt_times(folder: Path) -> dict[int, str]:
        times = {}
        try:
            for line in (folder / "rewind_points.jsonl").read_text(encoding="utf-8").splitlines():
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict) and isinstance(row.get("prompt_index"), int) and row.get("created_at"):
                    times[row["prompt_index"]] = row["created_at"]
        except OSError:
            pass
        return times

    def ingest_file(self, path, st, prev):
        self._times = self._prompt_times(path.parent)
        return super().ingest_file(path, st, prev)

    def map_record(self, path: Path, ctx: dict, line_no: int, record) -> list[dict]:
        if not isinstance(record, dict):
            return []
        rtype = record.get("type")
        if isinstance(record.get("prompt_index"), int):
            ts = getattr(self, "_times", {}).get(record["prompt_index"])
            if ts:
                ctx["ts"] = ts
        line_hash = sha16(json.dumps(record, sort_keys=True, ensure_ascii=False))
        key = f"grok:{ctx['session']}:{line_no}:{line_hash}"
        base = {"host": self.host, "session_id": ctx["session"], "ts": ctx["ts"], "project": ctx["cwd"]}
        base.update(self.hub_map.apply(self.writer, ctx["session"], ctx["session"]))
        meta = {"origin": f"{path}:{line_no}", "ts_approx": True}
        images: list = []
        events = []
        if rtype == "system":
            text = _text(record.get("content"), images)
            if text.strip():
                events.append(dict(base, kind="system_prompt", role="system", content=text, meta=meta))
        elif rtype == "user":
            text = _text(record.get("content"), images)
            if record.get("synthetic_reason"):
                meta["synthetic"] = record["synthetic_reason"]
            if images:
                meta["images"] = images
            if text.strip():
                events.append(dict(base, kind="user_msg", role="user", content=text, meta=meta))
        elif rtype == "assistant":
            text = _text(record.get("content"), images)
            if text.strip():
                events.append(dict(base, kind="assistant_msg", role="assistant", content=text,
                                   meta=dict(meta, model=record.get("model_id"))))
            for call in record.get("tool_calls") or []:
                if not isinstance(call, dict):
                    continue
                name = call.get("name") or (call.get("function") or {}).get("name")
                args = call.get("arguments") if "arguments" in call else (call.get("function") or {}).get("arguments")
                if call.get("id"):
                    remember(ctx["calls"], call["id"], name)
                events.append(dict(base, kind="tool_call", role="assistant", tool=name, content=as_text(args),
                                   meta=dict(meta, call_id=call.get("id"))))
        elif rtype == "tool_result":
            text = _text(record.get("content"), images)
            for image in record.get("images") or []:
                url = image.get("url") if isinstance(image, dict) else None
                info = data_url_info(url or "") or {"sha256": None, "media_type": "image", "bytes": 0}
                images.append(info)
                text += ("\n" if text else "") + image_marker(info)
            if images:
                meta["images"] = images
            call_id = record.get("tool_call_id")
            events.append(dict(base, kind="tool_result", role="tool", tool=ctx["calls"].get(call_id), content=text,
                               meta=dict(meta, call_id=call_id)))
        elif rtype == "reasoning":
            text = _text(record.get("summary"), images)
            if text.strip():
                events.append(dict(base, kind="assistant_msg", role="reasoning", content=text, meta=meta))
        for number, event in enumerate(events):
            event["source_key"] = key if number == 0 else f"{key}:{number}"
        return events
