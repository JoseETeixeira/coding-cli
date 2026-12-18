"""Claude, Codex and Grok transcript tailers: mapping, watermarks and idempotency (fixture files)."""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from srcutil import count, rows  # noqa: E402

CLAUDE_SESSION = "11111111-1111-4111-8111-111111111111"
CODEX_SESSION = "01a20000-0000-7000-8000-00000000000c"
GROK_SESSION = "01a00000-0000-7000-8000-000000000001"


def _claude(writer, fx, no_map):
    from eventlog.sources.claude import ClaudeSource
    return ClaudeSource(writer, no_map, root=fx / "claude/projects")


def _codex(writer, fx, no_map):
    from eventlog.sources.codex import CodexSource
    return CodexSource(writer, no_map, root=fx / "codex")


def _grok(writer, fx, no_map):
    from eventlog.sources.grok import GrokSource
    return GrokSource(writer, no_map, root=fx / "grok/sessions")


# ------------------------------------------------------------------------------------------------------ Claude
def test_claude_mapping(writer, db, fx, no_map):
    result = _claude(writer, fx, no_map).poll()
    assert result["files"] == 2 and result["files_read"] == 2
    main = rows(db, "SELECT * FROM events WHERE session_id = ? ORDER BY seq", (CLAUDE_SESSION,))
    kinds = [(r["kind"], r["tool"]) for r in main]
    assert kinds == [("user_msg", None), ("assistant_msg", None), ("tool_call", "Bash"), ("tool_result", "Bash"),
                     ("tool_call", "Read"), ("tool_result", "Read"), ("assistant_msg", None)]
    assert all(r["host"] == "claude_code" and r["project"] == "/home/u/proj" for r in main)
    # The writer strips the injected recall text; thinking and system records are not stored.
    assert main[0]["content"].strip() == "Fix the build."
    assert not rows(db, "SELECT id FROM events WHERE content LIKE '%secret plan%'")
    assert main[0]["ts"] == "2026-12-01T10:00:01.000Z"
    assert main[0]["source_key"] == "claude:u-1:0"
    # The persisted output: the full text from tool-results/*.txt is indexed and kept in blobs.
    persisted = main[3]
    meta = json.loads(persisted["meta"])
    assert meta["full_path"].endswith("/tool-results/big1.txt")
    assert "line 1200 of the full build output" in persisted["content"]
    assert meta["blob_sha256"] and meta["blob_bytes"] > 30000
    assert rows(db, "SELECT count(*) AS n FROM blobs")[0]["n"] == 1
    # An image block: a marker in the text and the image facts in meta.images.
    image = main[5]
    assert "[image image/png" in image["content"] and "iVBOR" not in image["content"]
    assert json.loads(image["meta"])["images"][0]["media_type"] == "image/png"
    # Secrets are masked by the writer.
    assert "sk-ant-api03" not in main[6]["content"] and main[6]["redacted"] >= 1


def test_claude_subagent_session(writer, db, fx, no_map):
    _claude(writer, fx, no_map).poll()
    sub = rows(db, "SELECT * FROM events WHERE session_id = ? ORDER BY seq", (f"{CLAUDE_SESSION}/agent-a9",))
    assert [r["kind"] for r in sub] == ["user_msg", "assistant_msg"]
    assert json.loads(sub[0]["meta"])["parent_session"] == CLAUDE_SESSION


def test_claude_second_run_adds_nothing(writer, db, fx, no_map):
    source = _claude(writer, fx, no_map)
    first = source.poll()
    before = count(db)
    second = source.poll()
    assert first["added"] == before and second["added"] == 0 and second["files_read"] == 0
    # A full re-read (watermarks gone) also adds 0: source_key makes capture idempotent.
    writer.conn.execute("DELETE FROM ingest_state")
    third = _claude(writer, fx, no_map).poll()
    assert third["added"] == 0 and third["skipped"] == before and count(db) == before


def test_claude_tail_reads_only_new_complete_lines(writer, db, fx, no_map):
    source = _claude(writer, fx, no_map)
    source.poll()
    path = fx / "claude/projects/-home-u-proj" / f"{CLAUDE_SESSION}.jsonl"
    before = count(db)
    record = {"type": "user", "uuid": "u-9", "timestamp": "2026-12-01T10:05:00.000Z", "cwd": "/home/u/proj",
              "message": {"role": "user", "content": "Next task."}}
    line = json.dumps(record)
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(line[:20])  # a partial line: the host is still writing it
    assert source.poll()["added"] == 0
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(line[20:] + "\n")
    assert source.poll()["added"] == 1
    assert count(db) == before + 1
    assert rows(db, "SELECT content FROM events WHERE source_key = 'claude:u-9:0'")[0]["content"] == "Next task."


def test_claude_missing_full_output_keeps_preview(writer, db, fx, no_map):
    (fx / "claude/projects/-home-u-proj" / CLAUDE_SESSION / "tool-results/big1.txt").unlink()
    _claude(writer, fx, no_map).poll()
    row = rows(db, "SELECT content, meta FROM events WHERE source_key = 'claude:u-2:0'")[0]
    meta = json.loads(row["meta"])
    assert meta.get("full_missing") is True and "blob_sha256" not in meta
    assert "Preview (first 2KB)" in row["content"]


def test_claude_hub_map(writer, db, fx, tmp_path):
    from eventlog.sources._common import HubMap
    from eventlog.sources.claude import ClaudeSource
    cli = tmp_path / "cli-sessions"
    cli.mkdir()
    (cli / "claude-abc.json").write_text(json.dumps({"key": "hubsess1:sources", "backend": "claude",
                                                     "native_id": CLAUDE_SESSION}))
    hub_map = HubMap(cli_dir=cli, hub_db=tmp_path / "no-hub.db")
    ClaudeSource(writer, hub_map, root=fx / "claude/projects").poll()
    agents = {r["agent"] for r in rows(db, "SELECT agent FROM events WHERE session_id = ?", (CLAUDE_SESSION,))}
    assert agents == {"sources"}
    session = rows(db, "SELECT hub_session_id, agent FROM sessions WHERE session_id = ?", (CLAUDE_SESSION,))[0]
    assert session == {"hub_session_id": "hubsess1", "agent": "sources"}


# ------------------------------------------------------------------------------------------------------- Codex
def test_codex_mapping(writer, db, fx, no_map):
    result = _codex(writer, fx, no_map).poll()
    assert result["files"] == 1
    events = rows(db, "SELECT * FROM events WHERE session_id = ? ORDER BY seq", (CODEX_SESSION,))
    kinds = [(r["kind"], r["role"], r["tool"]) for r in events]
    assert kinds == [
        ("system_prompt", "system", None), ("system_prompt", "developer", None), ("user_msg", "user", None),
        ("assistant_msg", "reasoning", None), ("tool_call", "assistant", "exec_command"),
        ("tool_result", "tool", "exec_command"), ("tool_call", "assistant", "exec"),
        ("tool_result", "tool", "exec"), ("team_msg", "agent", None), ("assistant_msg", "assistant", None)]
    assert all(r["project"] == "/home/u/proj" and r["host"] == "codex" for r in events)
    assert events[5]["content"] == "42"
    assert events[4]["content"] == '{"cmd":"ls | wc -l"}'
    image = events[7]
    assert "base64" not in image["content"] and json.loads(image["meta"])["images"][0]["bytes"] > 0
    assert events[8]["content"] == "Worker done."
    assert events[2]["source_key"] == f"codex:{CODEX_SESSION}:4"


def test_codex_partial_last_line_waits_then_reads_when_stale(writer, db, fx, no_map):
    source = _codex(writer, fx, no_map)
    source.poll()
    before = count(db)
    path = next((fx / "codex/sessions").rglob("*.jsonl"))
    assert source.poll()["added"] == 0
    # Complete the line: it is read on the next poll.
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(' text"}]}}\n')
    assert source.poll()["added"] == 1
    assert count(db) == before + 1


def test_codex_stale_file_without_final_newline(writer, db, fx, no_map):
    path = next((fx / "codex/sessions").rglob("*.jsonl"))
    text = path.read_text(encoding="utf-8")
    path.write_text(text + ' text"}]}}', encoding="utf-8")  # complete JSON, no newline
    old = time.time() - 3600
    os.utime(path, (old, old))
    _codex(writer, fx, no_map).poll()
    assert rows(db, "SELECT count(*) AS n FROM events WHERE content = 'partial text'")[0]["n"] == 1


def test_codex_idempotent_and_inode_change(writer, db, fx, no_map):
    source = _codex(writer, fx, no_map)
    source.poll()
    before = count(db)
    path = next((fx / "codex/sessions").rglob("*.jsonl"))
    copy = path.with_suffix(".tmp")
    copy.write_bytes(path.read_bytes())
    copy.replace(path)  # new inode: the watermark restarts at 0
    result = source.poll()
    assert result["files_read"] == 1 and result["added"] == 0 and count(db) == before


# -------------------------------------------------------------------------------------------------------- Grok
def test_grok_mapping(writer, db, fx, no_map):
    _grok(writer, fx, no_map).poll()
    events = rows(db, "SELECT * FROM events WHERE session_id = ? ORDER BY seq", (GROK_SESSION,))
    kinds = [(r["kind"], r["role"], r["tool"]) for r in events]
    assert kinds == [("system_prompt", "system", None), ("user_msg", "user", None),
                     ("assistant_msg", "reasoning", None), ("assistant_msg", "assistant", None),
                     ("tool_call", "assistant", "run_terminal_cmd"), ("tool_result", "tool", "run_terminal_cmd"),
                     ("user_msg", "user", None)]
    assert events[0]["ts"] == "2026-12-01T12:00:00.000Z"  # summary.json created_at
    assert events[1]["ts"] == "2026-12-01T12:00:05.000Z"  # rewind point of prompt 0
    assert events[5]["ts"] == "2026-12-01T12:00:05.000Z"  # carried forward
    assert json.loads(events[6]["meta"])["synthetic"] == "skills"
    assert all(r["project"] == "/home/u/proj" for r in events)
    assert events[3]["source_key"].startswith(f"grok:{GROK_SESSION}:4:")
    assert events[4]["source_key"] == events[3]["source_key"] + ":1"


def test_grok_rewind_rewrites_shorter_file(writer, db, fx, no_map):
    source = _grok(writer, fx, no_map)
    source.poll()
    before = count(db)
    path = next((fx / "grok/sessions").rglob("chat_history.jsonl"))
    lines = path.read_text(encoding="utf-8").splitlines()
    new = lines[:2] + [json.dumps({"type": "assistant", "content": "A different reply after the rewind."})]
    path.write_text("\n".join(new) + "\n", encoding="utf-8")
    result = source.poll()
    assert result["added"] == 1  # the 2 kept lines are known; the new line 3 is new
    assert count(db) == before + 1
    assert source.poll()["added"] == 0
