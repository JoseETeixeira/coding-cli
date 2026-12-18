"""The event-log writer service: the only process that writes (design items a, c and d).

    ~/.local/share/agentscope/venv/bin/python -m eventlog.service --host 127.0.0.1 --port 2334 [--db PATH]

Routes on 127.0.0.1:2334:

    POST /search  /read  /query      same as memory_search, memory_read, memory_query (JSON body)
    GET  /describe  /sessions        same as memory_describe, memory_list (query string)
    GET  /session_count?session_id=  event count, distinct hub message ids, last ts (the Dream gate)
    GET  /health                     size, events, lag and last error of each source, spool size
    POST /append                     token; {"events": [...], "state": [...]} -> Writer.append
    POST /flush                      token; {"source": "hub"} -> run that source now, return its result
    /mcp                             streamable HTTP MCP with the 6 memory_* tools

The write token is in ``~/.config/eventlog/token`` (mode 0600; the service makes it when it is missing).
Send it as ``Authorization: Bearer <token>`` or ``X-Eventlog-Token: <token>``. Reads need no token.

Capture sources (lane L2) plug in through the module ``eventlog.sources``. When it exists, it must have
``sources(writer) -> list``. Each item has ``name`` (str), optional ``interval`` (seconds, default 15),
``poll() -> dict`` (one pass from the watermark; the result shows in /health and /flush) and optional
``backfill(progress=None) -> dict`` (used by ``python -m eventlog.backfill``). A source error stops only that
source pass; /health shows it, and the next pass tries again.

The service also reads ``spool/*.jsonl`` (events that a client could not post) every 60 s.
"""
from __future__ import annotations

import argparse
import hmac
import importlib
import json
import logging
import threading
import time
import traceback
from datetime import datetime
from pathlib import Path

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from eventlog import DEFAULT_HOST, DEFAULT_PORT, load_config
from eventlog import mcp as mcp_module
from eventlog import query
from eventlog.writer import AppendError, RateLimited, Writer, ensure_token

log = logging.getLogger("eventlog.service")
MAX_BODY = 32 * 1024 * 1024
SPOOL_PERIOD = 60
CHECKPOINT_PERIOD = 3600


class SourceRunner:
    def __init__(self, source):
        self.source = source
        self.name = str(source.name)
        self.interval = float(getattr(source, "interval", 15) or 15)
        self.lock = threading.Lock()
        self.status = {"last_run": None, "last_ok": None, "last_error": None, "last_result": None}

    def run_once(self) -> dict:
        with self.lock:
            self.status["last_run"] = time.time()
            try:
                result = self.source.poll() or {}
            except Exception as exc:  # noqa: BLE001 - a source error must not stop the service
                self.status["last_error"] = {"at": time.time(), "error": f"{type(exc).__name__}: {exc}",
                                             "trace": traceback.format_exc(limit=5)}
                log.exception("source %s failed", self.name)
                raise
            self.status["last_ok"] = time.time()
            self.status["last_result"] = result
            return result

    def health(self) -> dict:
        status = dict(self.status)
        status["lag_seconds"] = round(time.time() - status["last_ok"], 1) if status["last_ok"] else None
        return status


class Service:
    def __init__(self, db: str | None = None, config: dict | None = None, load_sources: bool = True):
        self.config = dict(config or load_config())
        if db:
            self.config["db"] = str(Path(db).expanduser())
        self.db = self.config["db"]
        self.token = ensure_token(self.config["token_file"])
        self.writer = Writer(self.db, self.config)
        self.sources: dict[str, SourceRunner] = {}
        self.last_error = None
        self.stop_event = threading.Event()
        self.threads: list[threading.Thread] = []
        self.started = time.time()
        if load_sources:
            self.load_sources()

    # ---------------------------------------------------------------------------------------------- sources
    def load_sources(self) -> None:
        try:
            module = importlib.import_module("eventlog.sources")
        except ModuleNotFoundError as exc:
            if exc.name not in ("eventlog.sources",):
                self.last_error = f"eventlog.sources import failed: {exc}"
            return
        factory = getattr(module, "sources", None)
        if factory is None:
            self.last_error = "eventlog.sources has no sources(writer) function"
            return
        for source in factory(self.writer):
            self.add_source(source)

    def add_source(self, source) -> None:
        runner = SourceRunner(source)
        self.sources[runner.name] = runner

    def _source_loop(self, runner: SourceRunner) -> None:
        while not self.stop_event.is_set():
            try:
                runner.run_once()
            except Exception:  # noqa: BLE001
                pass
            self.stop_event.wait(runner.interval)

    # ---------------------------------------------------------------------------------------------- spool
    def drain_spool(self) -> dict:
        folder = Path(self.config["spool"])
        done = failed = 0
        if not folder.is_dir():
            return {"files": 0, "failed": 0}
        for path in sorted(folder.glob("*.jsonl")):
            try:
                events = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
                self.writer.append(events)
                path.unlink()
                done += 1
            except (ValueError, AppendError) as exc:
                bad = folder / "bad"
                bad.mkdir(exist_ok=True)
                path.rename(bad / path.name)
                self.last_error = f"spool file {path.name} moved to spool/bad: {exc}"
                failed += 1
        return {"files": done, "failed": failed}

    def spool_size(self) -> dict:
        folder = Path(self.config["spool"])
        files = list(folder.glob("*.jsonl")) if folder.is_dir() else []
        return {"files": len(files), "bytes": sum(f.stat().st_size for f in files)}

    # ---------------------------------------------------------------------------------------------- maintenance
    def _maintenance_loop(self) -> None:
        last_checkpoint = time.monotonic()
        last_optimize = None
        while not self.stop_event.wait(SPOOL_PERIOD):
            try:
                self.drain_spool()
                if time.monotonic() - last_checkpoint >= CHECKPOINT_PERIOD:
                    self.writer.checkpoint()
                    last_checkpoint = time.monotonic()
                now = datetime.now()
                if now.weekday() == 6 and now.hour == 3 and last_optimize != now.date():
                    self.writer.optimize()
                    last_optimize = now.date()
            except Exception as exc:  # noqa: BLE001
                self.last_error = f"maintenance: {type(exc).__name__}: {exc}"
                log.exception("maintenance failed")

    def start_background(self) -> None:
        targets = [("eventlog-maintenance", self._maintenance_loop, ())]
        targets += [(f"eventlog-source-{r.name}", self._source_loop, (r,)) for r in self.sources.values()]
        for name, target, args in targets:
            thread = threading.Thread(target=target, args=args, name=name, daemon=True)
            thread.start()
            self.threads.append(thread)
        try:
            self.drain_spool()
        except Exception as exc:  # noqa: BLE001
            self.last_error = f"spool: {exc}"

    def stop(self) -> None:
        self.stop_event.set()
        for thread in self.threads:
            thread.join(timeout=5)
        self.writer.close()

    # ---------------------------------------------------------------------------------------------- helpers
    def note_sink(self, event: dict) -> dict:
        result = self.writer.append([event])
        return {"id": result["ids"][0], "redacted": result["redacted"]}

    def health(self) -> dict:
        result = {"ok": True, "uptime_s": round(time.time() - self.started, 1)}
        try:
            result.update(query.health(self.db))
        except query.QueryError as exc:
            result.update(ok=False, error=str(exc))
        result["size_warning"] = result.get("bytes", 0) >= int(self.config["size_warning_bytes"])
        result["sources"] = {name: runner.health() for name, runner in self.sources.items()}
        result["spool"] = self.spool_size()
        result["last_error"] = self.last_error
        result["config"] = {k: self.config[k] for k in ("tool_result_cap", "text_cap", "tool_result_rank_weight",
                                                           "blob_max_bytes")}
        return result

    def authorized(self, request: Request) -> bool:
        header = request.headers.get("authorization", "")
        given = header[7:].strip() if header.lower().startswith("bearer ") else request.headers.get(
            "x-eventlog-token", "")
        return bool(given) and hmac.compare_digest(given.encode(), self.token.encode())


def _error(message: str, status: int = 400) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status)


async def _body(request: Request) -> dict:
    length = request.headers.get("content-length")
    if length and length.isdigit() and int(length) > MAX_BODY:
        raise AppendError(f"the body is larger than {MAX_BODY} bytes")
    raw = await request.body()
    if len(raw) > MAX_BODY:
        raise AppendError(f"the body is larger than {MAX_BODY} bytes")
    if not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise AppendError("the body is not JSON") from exc
    if not isinstance(data, dict):
        raise AppendError("the body must be a JSON object")
    return data


def _pick(data, *names, default=None):
    for name in names:
        value = data.get(name)
        if value not in (None, ""):
            return value
    return default


def build_routes(service: Service) -> list[Route]:
    db = service.db

    def handler(fn, write: bool = False, from_query: bool = False):
        async def endpoint(request: Request):
            if write and not service.authorized(request):
                return _error("a valid write token is required", 401)
            try:
                data = dict(request.query_params) if from_query else await _body(request)
                result = await run_in_threadpool(fn, data)
            except RateLimited as exc:
                return _error(str(exc), 429)
            except (query.QueryError, AppendError, TypeError) as exc:
                return _error(str(exc))
            except Exception as exc:  # noqa: BLE001
                service.last_error = f"{request.url.path}: {type(exc).__name__}: {exc}"
                log.exception("route %s failed", request.url.path)
                return _error(f"{type(exc).__name__}: {exc}", 500)
            return JSONResponse(result)
        return endpoint

    def do_search(d):
        return query.search(db, _pick(d, "query", "q", default=""), mode=_pick(d, "mode", default="words"),
                            kind=d.get("kind"), host=d.get("host"), agent=d.get("agent"), team=d.get("team"),
                            project=d.get("project"), from_=_pick(d, "from", "since", "from_"),
                            to=_pick(d, "to", "until"), session_id=d.get("session_id"),
                            limit=_pick(d, "limit", "top_k", "max_results"))

    def do_read(d):
        return query.read(db, d.get("session_id"), from_seq=d.get("from_seq"), to_seq=d.get("to_seq"),
                          around_id=d.get("around_id"), revisions=bool(d.get("revisions")),
                          full=bool(d.get("full")), limit=d.get("limit"))

    def do_sessions(d):
        return query.list_sessions(db, from_=_pick(d, "from", "since"), to=_pick(d, "to", "until"),
                                   host=d.get("host"), agent=d.get("agent"), team=d.get("team"),
                                   project=d.get("project"), cursor=d.get("cursor"), limit=d.get("limit"))

    def do_append(d):
        events = d.get("events")
        if not isinstance(events, list):
            raise AppendError("events must be a list")
        state = d.get("state")
        if state is not None and not isinstance(state, list):
            raise AppendError("state must be a list")
        return service.writer.append(events, state=state)

    def do_flush(d):
        name = d.get("source")
        if name not in service.sources:
            raise AppendError(f"unknown source {name!r}; sources: {', '.join(sorted(service.sources)) or 'none'}")
        return {"source": name, "result": service.sources[name].run_once()}

    return [
        Route("/search", handler(do_search), methods=["POST"]),
        Route("/read", handler(do_read), methods=["POST"]),
        Route("/query", handler(lambda d: query.run_query(db, d.get("sql", ""))), methods=["POST"]),
        Route("/describe", handler(lambda d: query.describe(db), from_query=True), methods=["GET"]),
        Route("/sessions", handler(do_sessions, from_query=True), methods=["GET"]),
        Route("/session_count", handler(lambda d: query.session_count(db, d.get("session_id", "")),
                                        from_query=True), methods=["GET"]),
        Route("/health", handler(lambda d: service.health(), from_query=True), methods=["GET"]),
        Route("/append", handler(do_append, write=True), methods=["POST"]),
        Route("/flush", handler(do_flush, write=True), methods=["POST"]),
    ]


def create_app(service: Service):
    """The Starlette app: the MCP streamable HTTP app at /mcp plus the HTTP routes."""
    mcp_module.configure(db=service.db, note_sink=service.note_sink)
    app = mcp_module.server.streamable_http_app(stateless_http=True, json_response=True)
    app.router.routes[0:0] = build_routes(service)
    return app


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--db", default=None, help="database path (default: config 'db')")
    parser.add_argument("--no-sources", action="store_true", help="do not load eventlog.sources")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    import uvicorn

    service = Service(args.db, load_sources=not args.no_sources)
    service.start_background()
    log.info("eventlog writer on %s:%s, db %s, sources: %s", args.host, args.port, service.db,
             ", ".join(service.sources) or "none")
    try:
        uvicorn.run(create_app(service), host=args.host, port=args.port, log_level="warning")
    finally:
        service.stop()


if __name__ == "__main__":
    main()
