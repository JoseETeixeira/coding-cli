"""Lock wait of the writer: busy timeout, the bounded BEGIN IMMEDIATE retry and the safe ``Batch.flush`` retry.

The live backfill died with ``sqlite3.OperationalError: database is locked`` at ``BEGIN IMMEDIATE`` while the
service also wrote. These tests use scratch databases and real processes.
"""
from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from eventlog.writer import Writer, is_lock_error

ROOT = Path(__file__).resolve().parents[2]

HOLDER = textwrap.dedent("""
    import sqlite3, sys, time
    conn = sqlite3.connect(sys.argv[1], isolation_level=None, timeout=60)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("BEGIN IMMEDIATE")
    conn.execute("INSERT INTO ingest_state (source, path) VALUES ('holder', 'x')")
    print("locked", flush=True)
    time.sleep(float(sys.argv[2]))
    conn.execute("COMMIT")
    print("released", flush=True)
""")

LOOPER = textwrap.dedent("""
    import sys, time
    from eventlog.writer import Writer
    db, name, loops, size = sys.argv[1], sys.argv[2], int(sys.argv[3]), int(sys.argv[4])
    w = Writer(db)
    for i in range(loops):
        events = [{"host": "test", "session_id": name, "kind": "note", "content": f"{name} {i} {j}",
                   "source_key": f"{name}:{i}:{j}"} for j in range(size)]
        result = w.append(events, state=[{"source": name, "path": "loop", "offset": i}])
        assert result["inserted"] == size, result
        time.sleep(0.05)  # keep the loop running across the 5 s hold
    print("retries", w.lock_retries, flush=True)
    w.close()
""")


def _env(**extra) -> dict:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    env.update({k: str(v) for k, v in extra.items()})
    return env


def _hold(db: str, seconds: float) -> subprocess.Popen:
    proc = subprocess.Popen([sys.executable, "-c", HOLDER, db, str(seconds)], stdout=subprocess.PIPE, text=True,
                            env=_env())
    assert proc.stdout.readline().strip() == "locked"
    return proc


def _event(key: str, session: str = "s1") -> dict:
    return {"host": "test", "session_id": session, "kind": "note", "content": key, "source_key": key}


def test_default_busy_timeout_is_60_seconds(db):
    w = Writer(db)
    try:
        assert w.conn.execute("PRAGMA busy_timeout").fetchone()[0] == 60000
        assert w.busy_timeout == 60.0 and w.lock_retry == 120.0
    finally:
        w.close()


def test_config_env_sets_lock_wait(db, monkeypatch):
    monkeypatch.setenv("EVENTLOG_BUSY_TIMEOUT_SECONDS", "2.5")
    monkeypatch.setenv("EVENTLOG_LOCK_RETRY_SECONDS", "7")
    w = Writer(db)
    try:
        assert w.conn.execute("PRAGMA busy_timeout").fetchone()[0] == 2500
        assert w.lock_retry == 7.0
    finally:
        w.close()


def test_append_waits_for_lock_held_5_seconds(db):
    Writer(db).close()  # schema
    w = Writer(db, config={"db": db, "busy_timeout_seconds": 0.5, "lock_retry_seconds": 30,
                           "tool_result_cap": 65536, "text_cap": 262144, "kb_part_bytes": 1_000_000,
                           "blob_max_bytes": 1 << 26})
    holder = _hold(db, 5)
    try:
        start = time.monotonic()
        result = w.append([_event("after-lock")])
        waited = time.monotonic() - start
        assert result["inserted"] == 1
        assert waited >= 4.0, waited
        assert w.lock_retries > 0  # the short busy wait ran out, so the retry loop got the lock
        assert w.conn.execute("PRAGMA busy_timeout").fetchone()[0] == 500  # restored after the retries
    finally:
        holder.wait(30)
        w.close()


def test_default_busy_wait_covers_5_second_hold(db):
    w = Writer(db)
    holder = _hold(db, 5)
    try:
        result = w.append([_event("default-wait")])
        assert result["inserted"] == 1
    finally:
        holder.wait(30)
        w.close()


def test_retry_is_bounded_and_connection_stays_usable(db):
    Writer(db).close()
    w = Writer(db, config={"db": db, "busy_timeout_seconds": 0.2, "lock_retry_seconds": 1.0,
                           "tool_result_cap": 65536, "text_cap": 262144, "kb_part_bytes": 1_000_000,
                           "blob_max_bytes": 1 << 26})
    holder = _hold(db, 6)
    try:
        start = time.monotonic()
        with pytest.raises(sqlite3.OperationalError) as info:
            w.append([_event("too-late")])
        elapsed = time.monotonic() - start
        assert is_lock_error(info.value)
        assert "no write lock after 1 s" in str(info.value)
        assert elapsed < 3.0, elapsed  # 1 s retry budget + the last short busy wait
        assert not w.conn.in_transaction
    finally:
        holder.wait(30)
    try:
        assert w.append([_event("too-late")])["inserted"] == 1  # the same call again works after the lock
    finally:
        w.close()


def test_two_processes_write_in_a_loop_while_a_third_holds_the_lock(db):
    Writer(db).close()
    loops, size = 120, 20  # >= 6 s of writes with the 0.05 s pause
    env = _env(EVENTLOG_BUSY_TIMEOUT_SECONDS=0.5, EVENTLOG_LOCK_RETRY_SECONDS=60)
    writers = [subprocess.Popen([sys.executable, "-c", LOOPER, db, name, str(loops), str(size)],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
               for name in ("proc-a", "proc-b")]
    time.sleep(1.0)
    holder = _hold(db, 5)
    outputs = [p.communicate(timeout=120) for p in writers]
    holder.wait(30)
    retries = 0
    for proc, (out, err) in zip(writers, outputs, strict=True):
        assert proc.returncode == 0, err
        assert out.startswith("retries ")
        retries += int(out.split()[1])
    assert retries > 0  # the 5 s hold is longer than the 0.5 s busy wait: the retry loop ran
    conn = sqlite3.connect(db)
    try:
        for name in ("proc-a", "proc-b"):
            count, low, high = conn.execute(
                "SELECT count(*), min(seq), max(seq) FROM events WHERE session_id = ?", (name,)).fetchone()
            assert (count, low, high) == (loops * size, 0, loops * size - 1)
            offset = conn.execute("SELECT offset FROM ingest_state WHERE source = ?", (name,)).fetchone()[0]
            assert offset == loops - 1
    finally:
        conn.close()


class _FlakyWriter:
    def __init__(self, failures: int, error: str = "database is locked"):
        self.failures, self.error, self.calls = failures, error, []

    def append(self, events, state=None):
        self.calls.append((list(events), state))
        if len(self.calls) <= self.failures:
            raise sqlite3.OperationalError(self.error)
        return {"inserted": len(events), "skipped": 0, "ids": [], "redacted": 0}


def test_batch_flush_retries_lock_errors(monkeypatch):
    from eventlog.sources import _common
    monkeypatch.setattr(_common, "FLUSH_RETRY_PAUSE", 0.01)
    writer = _FlakyWriter(failures=2)
    batch = _common.Batch(writer)
    batch.add(_event("k1"))
    batch.add(_event("k2"))
    batch.flush({"source": "s", "path": "p", "offset": 9})
    assert len(writer.calls) == 3
    assert all(len(events) == 2 and state == [{"source": "s", "path": "p", "offset": 9}]
               for events, state in writer.calls)
    assert batch.inserted == 2 and batch.events == []


def test_batch_flush_gives_up_and_keeps_events(monkeypatch):
    from eventlog.sources import _common
    monkeypatch.setattr(_common, "FLUSH_RETRY_PAUSE", 0.01)
    writer = _FlakyWriter(failures=10)
    batch = _common.Batch(writer)
    batch.add(_event("k1"))
    with pytest.raises(sqlite3.OperationalError):
        batch.flush()
    assert len(writer.calls) == _common.FLUSH_ATTEMPTS
    assert len(batch.events) == 1  # not lost: the caller can flush again


def test_batch_flush_does_not_retry_other_errors(monkeypatch):
    from eventlog.sources import _common
    writer = _FlakyWriter(failures=1, error="no such table: events")
    batch = _common.Batch(writer)
    batch.add(_event("k1"))
    with pytest.raises(sqlite3.OperationalError):
        batch.flush()
    assert len(writer.calls) == 1


def test_flush_retry_after_partial_commit_is_idempotent(writer, monkeypatch):
    """A failed multi-batch append keeps its first batches; the retry skips them by source_key."""
    from eventlog import writer as writer_module
    from eventlog.sources import _common
    monkeypatch.setattr(_common, "FLUSH_RETRY_PAUSE", 0.01)
    monkeypatch.setattr(writer_module, "BATCH_EVENTS", 2)
    real = writer._begin_immediate
    calls = {"n": 0}

    def flaky_begin():
        calls["n"] += 1
        if calls["n"] == 2:  # the second transaction of the first call fails
            raise sqlite3.OperationalError("database is locked")
        real()

    monkeypatch.setattr(writer, "_begin_immediate", flaky_begin)
    batch = _common.Batch(writer)
    for i in range(5):
        batch.add(_event(f"part:{i}"))
    batch.flush({"source": "s", "path": "p", "offset": 5})
    rows = writer.conn.execute("SELECT source_key, seq FROM events ORDER BY seq").fetchall()
    assert rows == [(f"part:{i}", i) for i in range(5)]
    assert batch.inserted + batch.skipped == 5 and batch.skipped == 2
    assert writer.get_state("s", "p")["offset"] == 5
