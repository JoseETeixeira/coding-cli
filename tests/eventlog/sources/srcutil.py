"""Small DB helpers of the capture-source tests."""
from __future__ import annotations

import sqlite3


def rows(db: str, sql: str, params=()) -> list[dict]:
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(sql, params)]
    finally:
        conn.close()


def count(db: str) -> int:
    return rows(db, "SELECT count(*) AS n FROM events")[0]["n"]
