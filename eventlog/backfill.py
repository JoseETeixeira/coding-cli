"""Backfill driver: run the capture sources once over all data on disk (design item i).

    systemd-run --user --unit=eventlog-backfill nice -n 10 \\
      ~/.local/share/agentscope/venv/bin/python -m eventlog.backfill --all
    python -m eventlog.backfill --source claude --source codex [--db PATH]
    python -m eventlog.backfill --list

This module is the driver only. The sources are lane L2 (``eventlog.sources``, contract in
``eventlog.service``). A source with ``backfill(progress)`` runs it once; a source without it runs ``poll()``
until a pass adds 0 events. The run continues from the watermarks after a stop, and a second run adds 0
events (``source_key``). It writes beside the running service: SQLite WAL with ``BEGIN IMMEDIATE`` and
``busy_timeout`` serializes the two writers.
"""
from __future__ import annotations

import argparse
import importlib
import json
import sys
import time

from eventlog import load_config
from eventlog.writer import Writer

MAX_POLL_PASSES = 100_000


def _added(result) -> int:
    if not isinstance(result, dict):
        return 0
    for key in ("added", "inserted", "events"):
        if isinstance(result.get(key), int):
            return result[key]
    return 0


def run(writer: Writer, sources: list, names: list[str] | None, out=sys.stdout) -> dict:
    report = {}
    selected = [s for s in sources if not names or s.name in names]
    missing = sorted(set(names or []) - {s.name for s in sources})
    if missing:
        raise SystemExit(f"unknown source(s): {', '.join(missing)}; known: {', '.join(s.name for s in sources)}")
    for source in selected:
        started = time.monotonic()

        def progress(info, _name=source.name):
            print(json.dumps({"source": _name, "progress": info}, default=str), file=out, flush=True)

        if hasattr(source, "backfill"):
            result = source.backfill(progress)
        else:
            total, passes = 0, 0
            while passes < MAX_POLL_PASSES:
                added = _added(source.poll())
                passes += 1
                total += added
                if added == 0:
                    break
            result = {"added": total, "passes": passes}
        report[source.name] = {"result": result, "seconds": round(time.monotonic() - started, 1)}
        print(json.dumps({"source": source.name, **report[source.name]}, default=str), file=out, flush=True)
    return report


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Run the event-log capture sources once over all data on disk.")
    parser.add_argument("--all", action="store_true", help="run every source")
    parser.add_argument("--source", action="append", default=[], help="run this source (repeat for more)")
    parser.add_argument("--list", action="store_true", help="list the sources and exit")
    parser.add_argument("--db", default=None)
    args = parser.parse_args(argv)
    if not (args.all or args.source or args.list):
        parser.error("give --all, --source NAME or --list")
    config = load_config(db=args.db)
    try:
        module = importlib.import_module("eventlog.sources")
    except ModuleNotFoundError as exc:
        raise SystemExit(f"eventlog.sources is not installed yet (lane L2): {exc}") from exc
    writer = Writer(config["db"], config)
    try:
        sources = list(module.sources(writer))
        if args.list:
            for source in sources:
                print(source.name, "(backfill)" if hasattr(source, "backfill") else "(poll)")
            return
        report = run(writer, sources, None if args.all else args.source)
        print(json.dumps({"done": report}, default=str, indent=1))
    finally:
        writer.close()


if __name__ == "__main__":
    main()
