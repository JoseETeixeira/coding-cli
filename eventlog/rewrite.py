"""Owner-run offline rewrite that masks a missed secret (design item b).

The log is append-only, so a secret that the scrubber missed cannot be removed in place. This command copies
the database to a new file, masks the given events in the copy, rebuilds both FTS indexes, runs VACUUM (so no
old text stays in free pages) and appends one ``note`` event that records the event ids.

    python -m eventlog.rewrite --db ~/.local/share/agentscope/eventlog/events.sqlite \\
        --mask-event 123 --mask-event 456 [--mask-text 'the-secret'] --out events.new.sqlite

``--mask-text`` replaces only that text (in content, meta and the ``blobs`` full text) of the given events.
Without it, the whole content of each event and of its blob becomes a mask line. A masked blob keeps its
``sha256`` key (the events point to it), so after a rewrite that key no longer is the hash of the blob text.
Then the owner stops the writer, swaps the files (``events.sqlite`` and the new file; remove the old ``-wal``
and ``-shm``) and starts the writer.
"""
from __future__ import annotations

import argparse
import json
import lzma
import os
import sqlite3
import sys
from datetime import datetime, timezone

from eventlog import load_config
from eventlog.redact import MASK
from eventlog.schema import has_table
from eventlog.writer import BLOB_LZMA_PRESET, PREVIEW_KINDS, Writer

TRIGGERS = ("events_no_update", "blobs_no_update")
# Meta keys that hold ids and hashes, not text: a whole-event mask keeps them, so the event stays findable.
KEEP_META = frozenset({"origin", "doc_key", "kb", "msg_id", "revision", "rev", "part", "parts", "topic", "via",
                       "full_bytes", "full_sha256", "system_prompt_sha", "refs", "full_path",
                       "blob_sha256", "blob_bytes", "blob_skipped", "images"})


def _mask_values(value, key=None):
    if isinstance(value, dict):
        return {k: v if k in KEEP_META else _mask_values(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [_mask_values(v, key) for v in value]
    return MASK if isinstance(value, str) else value


def rewrite(db: str, out: str, event_ids: list[int], mask_texts: list[str] | None = None) -> dict:
    if os.path.exists(out):
        raise SystemExit(f"{out} exists; give a new path")
    if not event_ids:
        raise SystemExit("give at least one --mask-event")
    source = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    target = sqlite3.connect(out, isolation_level=None)
    source.backup(target)
    source.close()
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    whole = f"{MASK} (event masked by owner rewrite {stamp})"
    c = target
    c.execute("PRAGMA secure_delete=ON")
    saved = {name: sql for name, sql in c.execute(
        "SELECT name, sql FROM sqlite_master WHERE type='trigger' AND name IN (%s)" % ",".join("?" * len(TRIGGERS)),
        TRIGGERS)}
    blob_table = has_table(c, "blobs")
    changed = []
    c.execute("BEGIN")
    for name in saved:
        c.execute(f"DROP TRIGGER {name}")
    for event_id in event_ids:
        row = c.execute("SELECT content, meta FROM events WHERE id = ?", (event_id,)).fetchone()
        if not row:
            c.execute("ROLLBACK")
            raise SystemExit(f"no event with id {event_id}")
        content, meta = row
        blob_sha = (json.loads(meta) or {}).get("blob_sha256") if meta else None
        if mask_texts:
            for text in mask_texts:
                content = content.replace(text, MASK)
                meta = meta.replace(json.dumps(text)[1:-1], MASK) if meta else meta
        else:
            content = whole
            meta = json.dumps(_mask_values(json.loads(meta)), ensure_ascii=False) if meta else meta
        c.execute("UPDATE events SET content = ?, meta = ?, redacted = redacted + 1 WHERE id = ?",
                  (content, meta, event_id))
        if blob_table and isinstance(blob_sha, str):
            blob = c.execute("SELECT codec, data FROM blobs WHERE sha256 = ?", (blob_sha,)).fetchone()
            if blob and blob[0] == "lzma":
                new = lzma.decompress(blob[1]).decode("utf-8")
                for text in mask_texts or []:
                    new = new.replace(text, MASK)
                new = new if mask_texts else whole
                c.execute("UPDATE blobs SET data = ?, bytes = ? WHERE sha256 = ?",
                          (lzma.compress(new.encode("utf-8"), preset=BLOB_LZMA_PRESET), len(new.encode("utf-8")),
                           blob_sha))
        changed.append(event_id)
    # The session preview is a copy of the first message text: build it again from the masked events.
    c.execute(
        "UPDATE sessions SET preview = (SELECT substr(e.content, 1, 160) FROM events e"
        " WHERE e.session_id = sessions.session_id AND e.kind IN (%s) ORDER BY e.seq LIMIT 1)"
        " WHERE session_id IN (SELECT session_id FROM events WHERE id IN (%s))"
        % (",".join("?" * len(PREVIEW_KINDS)), ",".join("?" * len(changed))), (*sorted(PREVIEW_KINDS), *changed))
    for sql in saved.values():
        c.execute(sql)
    c.execute("COMMIT")
    for table in ("events_fts", "events_tri"):
        c.execute(f"INSERT INTO {table}({table}) VALUES ('rebuild')")
    c.execute("VACUUM")
    c.close()
    config = load_config(db=out)
    writer = Writer(out, config)
    try:
        ids = ",".join(map(str, changed))
        result = writer.append([{
            "host": "import", "session_id": "eventlog-rewrite", "kind": "note", "role": "owner",
            "content": f"Owner rewrite {stamp}: masked events {ids}"
                       + (f" ({len(mask_texts)} text values)" if mask_texts else " (whole content)") + ".",
            "source_key": f"rewrite:{stamp}:{ids}:{os.getpid()}",
            "meta": {"topic": "rewrite", "refs": changed}}])
    finally:
        writer.close()
    return {"out": out, "masked": changed, "note_id": result["ids"][0]}


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Copy the event log with the given events masked.")
    parser.add_argument("--db", default=None, help="source database (default: config 'db')")
    parser.add_argument("--mask-event", type=int, action="append", default=[], required=True)
    parser.add_argument("--mask-text", action="append", default=[], help="mask only this text (repeat for more)")
    parser.add_argument("--out", required=True)
    args = parser.parse_args(argv)
    db = args.db or load_config()["db"]
    print(json.dumps(rewrite(db, args.out, args.mask_event, args.mask_text), indent=1))
    print("Next: stop eventlog.service, swap the files (remove the old -wal and -shm), start the service.",
          file=sys.stderr)


if __name__ == "__main__":
    main()
