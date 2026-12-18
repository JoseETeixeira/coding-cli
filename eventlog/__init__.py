"""Event-log memory: an append-only SQLite log of agent work, with FTS5 search and read-only SQL.

Design: team folder ``20261209_reme-to-eventlog/reports/design-eventlog-memory.md`` (items a, b, c, k).

Modules:

- ``schema``  - the DDL and ``ensure_schema(conn)``.
- ``redact``  - the secret scrubber (copied from ReMe) and the strip of injected recall text.
- ``writer``  - the single writer: ``Writer(db).append(events, state=...)``; caps, ``seq``, redaction.
- ``query``   - the read side: ``list_sessions``, ``search``, ``read``, ``run_query`` (safe SQL), ``describe``.
- ``service`` - the writer service on 127.0.0.1:2334 (HTTP routes and ``/mcp``).
- ``mcp``     - the stdio MCP server ``eventlog`` with the 6 ``memory_*`` tools.
- ``backfill``- the driver that runs the capture sources once (sources are lane L2: ``eventlog.sources``).
- ``rewrite`` - the owner-run offline rewrite that masks a missed secret.

Configuration: ``~/.config/eventlog/config.json`` (path in ``EVENTLOG_CONFIG``), then environment
variables, which win. See ``load_config``.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

HOME = Path.home()
DEFAULT_DIR = HOME / ".local/share/agentscope/eventlog"
DEFAULT_DB = DEFAULT_DIR / "events.sqlite"
DEFAULT_SPOOL = DEFAULT_DIR / "spool"
DEFAULT_TOKEN_FILE = HOME / ".config/eventlog/token"
DEFAULT_CONFIG_FILE = HOME / ".config/eventlog/config.json"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 2334

# Defaults. Owner decision Q3 (reports/cap-research.md): ``tool_result`` keeps 64 KiB head + tail (32 KiB +
# marker + 32 KiB). ``tool_result_rank_weight`` multiplies the bm25 rank of ``tool_result`` rows in a
# ``memory_search`` that has no ``kind`` filter. ``blob_max_bytes`` is the largest Claude ``tool-results/*.txt``
# full text that the writer keeps (lzma) in the ``blobs`` side table.
DEFAULTS: dict = {
    "db": str(DEFAULT_DB),
    "spool": str(DEFAULT_SPOOL),
    "token_file": str(DEFAULT_TOKEN_FILE),
    "url": f"http://{DEFAULT_HOST}:{DEFAULT_PORT}",
    "tool_result_cap": 65536,         # bytes, head + tail, for kind tool_result
    "text_cap": 262144,               # bytes, head + tail, for the other text kinds
    "kb_part_bytes": 1_000_000,       # kb_doc split size (Tardigrade maxTextBytes)
    "tool_result_rank_weight": 0.7,   # memory_search words mode, no kind filter
    "blob_max_bytes": 64 * 1024**2,   # full text of one Claude tool-results file, before lzma
    "size_warning_bytes": 20 * 1024**3,
    "busy_timeout_seconds": 60.0,     # SQLite busy wait of each writer connection (sqlite3 timeout + PRAGMA)
    "lock_retry_seconds": 120.0,      # total wait of Writer.append for BEGIN IMMEDIATE on "database is locked"
}

_ENV = {
    "db": ("EVENTLOG_DB", str),
    "spool": ("EVENTLOG_SPOOL", str),
    "token_file": ("EVENTLOG_TOKEN_FILE", str),
    "url": ("EVENTLOG_URL", str),
    "tool_result_cap": ("EVENTLOG_TOOL_RESULT_CAP", int),
    "text_cap": ("EVENTLOG_TEXT_CAP", int),
    "kb_part_bytes": ("EVENTLOG_KB_PART_BYTES", int),
    "tool_result_rank_weight": ("EVENTLOG_TOOL_RESULT_RANK_WEIGHT", float),
    "blob_max_bytes": ("EVENTLOG_BLOB_MAX_BYTES", int),
    "size_warning_bytes": ("EVENTLOG_SIZE_WARNING_BYTES", int),
    "busy_timeout_seconds": ("EVENTLOG_BUSY_TIMEOUT_SECONDS", float),
    "lock_retry_seconds": ("EVENTLOG_LOCK_RETRY_SECONDS", float),
}


def load_config(**overrides) -> dict:
    """Return the configuration: defaults, then the JSON file, then the environment, then ``overrides``."""
    config = dict(DEFAULTS)
    path = Path(os.environ.get("EVENTLOG_CONFIG", str(DEFAULT_CONFIG_FILE))).expanduser()
    if path.is_file():
        data = json.loads(path.read_text(encoding="utf-8"))
        config.update({k: v for k, v in data.items() if k in DEFAULTS})
    for key, (name, cast) in _ENV.items():
        if os.environ.get(name, "").strip():
            config[key] = cast(os.environ[name])
    config.update({k: v for k, v in overrides.items() if v is not None})
    for key in ("db", "spool", "token_file"):
        config[key] = str(Path(config[key]).expanduser())
    return config
