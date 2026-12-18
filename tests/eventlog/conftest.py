"""Shared fixtures: every test gets its own scratch database, token file, spool folder and config."""
from __future__ import annotations

import itertools
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

_counter = itertools.count()


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    for name in ("EVENTLOG_TOOL_RESULT_CAP", "EVENTLOG_TEXT_CAP", "EVENTLOG_TOOL_RESULT_RANK_WEIGHT",
                 "EVENTLOG_BLOB_MAX_BYTES", "EVENTLOG_URL",
                 "EVENTLOG_KB_PART_BYTES", "EVENTLOG_BUSY_TIMEOUT_SECONDS", "EVENTLOG_LOCK_RETRY_SECONDS",
                 "EVENTLOG_AGENT", "EVENTLOG_HOST", "EVENTLOG_SESSION"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("EVENTLOG_CONFIG", str(tmp_path / "no-config.json"))
    monkeypatch.setenv("EVENTLOG_DB", str(tmp_path / "events.sqlite"))
    monkeypatch.setenv("EVENTLOG_TOKEN_FILE", str(tmp_path / "token"))
    monkeypatch.setenv("EVENTLOG_SPOOL", str(tmp_path / "spool"))
    return tmp_path


@pytest.fixture
def db(isolated):
    return str(isolated / "events.sqlite")


@pytest.fixture
def writer(db):
    from eventlog.writer import Writer
    w = Writer(db)
    yield w
    w.close()


def ev(content="hello", kind="user_msg", session="s1", key=None, **extra):
    event = {"host": "claude_code", "session_id": session, "kind": kind, "content": content,
             "source_key": key or f"test:{next(_counter)}"}
    event.update(extra)
    return event


@pytest.fixture
def make_event():
    return ev
