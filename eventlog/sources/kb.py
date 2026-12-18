"""Knowledge bases -> ``kb_doc`` and ``kb_removed`` events (design item f, owner decision Q2: import now).

The importer calls the same source lists as the hub knowledge sync: ``game_sources()`` and ``engine_sources()`` of
``agentscope_hub.knowledge`` (imported only when the source runs, so the event log does not need the hub at import
time). Each ``Doc`` has ``name`` (``<repository>/<path>``), ``data`` (bytes) and ``content_type``.

For each document the importer compares the sha256 of the text with the current revision in the log:

- new or changed -> one ``kb_doc`` (the writer splits a text above ``kb_part_bytes`` into parts);
- the same -> nothing;
- a document of this knowledge base that the source no longer gives -> one ``kb_removed``.

``meta`` = ``{kb, doc_key, sha256, rev, content_type}``; ``doc_key`` = ``<kb>:<name>``; ``rev`` =
``<sha256>@<id of the previous event of the document, or 0>`` (unique for each revision). ``source_key`` =
``kb:<kb>:<name>:<sha16>:<id of the previous event of the document, or 0>``, so a text that changes back to an
earlier revision is a new event. It runs at writer start and every 1800 s.

``DocImporter`` does the revision and removal work for one knowledge base.
"""
from __future__ import annotations

import hashlib
import os
from collections.abc import Callable, Iterable
from datetime import datetime, timezone

from eventlog.sources._common import Batch, connect_ro

INTERVAL = int(os.environ.get("AGENTSCOPE_HUB_KNOWLEDGE_REFRESH", "1800") or 1800) or 1800


def current_docs(writer, kb: str) -> dict[str, tuple[int, str, str | None]]:
    """``doc_key -> (last event id, kind, sha256)`` of one knowledge base, from the log (read-only)."""
    conn = connect_ro(writer.db)
    try:
        rows = conn.execute(
            "SELECT json_extract(meta, '$.doc_key') AS k, max(id), kind, json_extract(meta, '$.sha256')"
            " FROM events WHERE kind IN ('kb_doc', 'kb_removed') AND json_extract(meta, '$.kb') = ?"
            " AND coalesce(json_extract(meta, '$.part'), 0) = 0 GROUP BY k", (kb,)).fetchall()
    finally:
        conn.close()
    return {k: (i, kind, sha) for k, i, kind, sha in rows if k}


class DocImporter:
    """Write the documents of one knowledge base as ``kb_doc`` revisions and ``kb_removed`` events."""

    def __init__(self, writer, kb: str, host: str = "import"):
        self.writer = writer
        self.kb = kb
        self.host = host

    def sync(self, docs: Iterable[tuple[str, str, dict]], complete: bool = True) -> dict:
        """``docs`` = ``(name, text, extra)`` items. ``complete`` = the list is the whole knowledge base."""
        known = current_docs(self.writer, self.kb)
        batch = Batch(self.writer)
        seen: set[str] = set()
        added = same = 0
        for name, text, extra in docs:
            doc_key = f"{self.kb}:{name}"
            if doc_key in seen:
                continue
            seen.add(doc_key)
            sha = hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()
            prev = known.get(doc_key)
            if prev and prev[1] == "kb_doc" and prev[2] == sha:
                same += 1
                continue
            # ``rev`` is unique for each revision event: with only the sha256, a text that changes back to an
            # earlier revision gives two current rows in ``kb_current`` (it selects by ``meta.rev``).
            meta = {"kb": self.kb, "doc_key": doc_key, "sha256": sha, "rev": f"{sha}@{prev[0] if prev else 0}",
                    **{k: v for k, v in extra.items() if k not in ("ts",) and v is not None}}
            batch.add({"host": self.host, "session_id": f"kb:{self.kb}", "kind": "kb_doc", "role": None,
                       "ts": extra.get("ts"), "content": text, "meta": meta,
                       "source_key": f"kb:{self.kb}:{name}:{sha[:16]}:{prev[0] if prev else 0}"})
            added += 1
            if batch.full():
                batch.flush()
        removed = 0
        if complete:
            now = datetime.now(timezone.utc).isoformat()
            for doc_key, (last_id, kind, _sha) in known.items():
                if doc_key in seen or kind == "kb_removed":
                    continue
                name = doc_key.split(":", 1)[1]
                batch.add({"host": self.host, "session_id": f"kb:{self.kb}", "kind": "kb_removed", "ts": now,
                           "content": f"[removed] {name}", "meta": {"kb": self.kb, "doc_key": doc_key},
                           "source_key": f"kb:{self.kb}:{name}:removed:{last_id}"})
                removed += 1
        batch.flush()
        return {"added": batch.inserted, "skipped": batch.skipped, "changed_or_new": added, "same": same,
                "removed": removed, "docs": len(seen)}


def hub_providers() -> dict[str, Callable[[], Iterable]]:
    """The hub knowledge-base source lists, by knowledge-base name."""
    from agentscope_hub import knowledge  # noqa: PLC0415 - heavy import, only when the source runs
    return {"game": knowledge.game_sources, "engine": knowledge.engine_sources}


def doc_items(docs: Iterable) -> Iterable[tuple[str, str, dict]]:
    for doc in docs:
        data = doc.data if isinstance(doc.data, bytes) else str(doc.data).encode("utf-8")
        yield doc.name, data.decode("utf-8", "replace"), {"content_type": getattr(doc, "content_type", None)}


class KbSource:
    name = "kb"
    host = "import"
    interval = INTERVAL

    def __init__(self, writer, providers: dict[str, Callable[[], Iterable]] | None = None):
        self.writer = writer
        self._providers = providers
        self.last_error = None

    def providers(self) -> dict[str, Callable[[], Iterable]]:
        if self._providers is None:
            self._providers = hub_providers()
        return self._providers

    def poll(self) -> dict:
        result = {"added": 0}
        for kb, provider in self.providers().items():
            try:
                docs = list(provider())  # the whole list first: a failed source must not remove documents
            except Exception as exc:  # noqa: BLE001 - one knowledge base failure stops only that base
                self.last_error = f"{kb}: {type(exc).__name__}: {exc}"
                result[kb] = {"error": self.last_error}
                continue
            item = DocImporter(self.writer, kb, host=self.host).sync(doc_items(docs), complete=True)
            result[kb] = item
            result["added"] += item["added"]
        return result

    def backfill(self, progress=None) -> dict:
        return self.poll()
