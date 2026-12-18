"""Writer service: HTTP routes, the write token, /flush with a source, the spool, MCP over HTTP and stdio."""
from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from eventlog.service import Service, create_app
from eventlog.writer import spool_write

ROOT = Path(__file__).resolve().parents[2]


class FakeSource:
    name = "fake"
    interval = 3600

    def __init__(self, writer):
        self.writer = writer
        self.calls = 0

    def poll(self):
        self.calls += 1
        result = self.writer.append([{"host": "hub", "session_id": "hub-s", "kind": "team_msg",
                                      "content": f"flushed message {self.calls}",
                                      "source_key": f"fake:{self.calls}", "meta": {"msg_id": f"m{self.calls}"}}])
        return {"added": result["inserted"]}


@pytest.fixture
def service(db):
    svc = Service(db, load_sources=False)
    yield svc
    svc.stop()


@pytest.fixture
def client(service):
    with TestClient(create_app(service), base_url="http://127.0.0.1:2334") as c:
        yield c


def auth(service):
    return {"Authorization": f"Bearer {service.token}"}


def test_token_file_is_private(service, isolated):
    path = isolated / "token"
    assert path.read_text().strip() == service.token and oct(path.stat().st_mode & 0o777) == "0o600"


def test_append_needs_the_token(client, service):
    body = {"events": [{"host": "web", "session_id": "w", "kind": "user_msg", "content": "x", "source_key": "w1"}]}
    assert client.post("/append", json=body).status_code == 401
    assert client.post("/append", json=body, headers={"Authorization": "Bearer wrong"}).status_code == 401
    ok = client.post("/append", json=body, headers={"X-Eventlog-Token": service.token})
    assert ok.status_code == 200 and ok.json()["inserted"] == 1
    bad = client.post("/append", json={"events": [{"kind": "x"}]}, headers=auth(service))
    assert bad.status_code == 400 and "required" in bad.json()["error"]
    assert client.post("/append", content=b"not json", headers=auth(service)).status_code == 400


def test_read_routes(client, service):
    events = [
        {"host": "claude_code", "session_id": "c1", "kind": "user_msg", "content": "rebuild the nav bake",
         "source_key": "c1:0", "agent": "core", "ts": "2026-12-10T08:00:00Z"},
        {"host": "claude_code", "session_id": "c1", "kind": "tool_call", "tool": "Bash",
         "content": '{"command": "python -m eventlog.service"}', "source_key": "c1:1"},
    ]
    assert client.post("/append", json={"events": events}, headers=auth(service)).json()["inserted"] == 2
    hits = client.post("/search", json={"query": "nav", "limit": 5}).json()["hits"]
    assert [h["session_id"] for h in hits] == ["c1"]
    sub = client.post("/search", json={"query": "eventlog.service", "mode": "substring"}).json()["hits"]
    assert sub[0]["kind"] == "tool_call"
    assert client.post("/search", json={"query": "nav", "from": "2026-12-11"}).json()["hits"] == []
    window = client.post("/read", json={"session_id": "c1"}).json()
    assert [e["seq"] for e in window["events"]] == [0, 1]
    result = client.post("/query", json={"sql": "SELECT count(*) AS n FROM events"}).json()
    assert result["rows"] == [[2]]
    refused = client.post("/query", json={"sql": "DELETE FROM events"})
    assert refused.status_code == 400 and "SELECT" in refused.json()["error"]
    assert client.get("/sessions", params={"agent": "core"}).json()["sessions"][0]["session_id"] == "c1"
    assert len(client.get("/describe").json()["examples"]) == 6
    count = client.get("/session_count", params={"session_id": "c1"}).json()
    assert count["events"] == 2
    health = client.get("/health").json()
    assert health["ok"] and health["events"] == 2 and health["config"]["tool_result_cap"] == 65536
    assert health["spool"] == {"files": 0, "bytes": 0}


def test_flush_runs_a_source(client, service):
    service.add_source(FakeSource(service.writer))
    assert client.post("/flush", json={"source": "fake"}).status_code == 401
    result = client.post("/flush", json={"source": "fake"}, headers=auth(service)).json()
    assert result == {"source": "fake", "result": {"added": 1}}
    assert client.get("/session_count", params={"session_id": "hub-s"}).json()["messages"] == 1
    unknown = client.post("/flush", json={"source": "nope"}, headers=auth(service))
    assert unknown.status_code == 400 and "fake" in unknown.json()["error"]
    assert client.get("/health").json()["sources"]["fake"]["last_result"] == {"added": 1}


def test_spool_is_drained(service, isolated):
    spool_write([{"host": "hub", "session_id": "q", "kind": "question", "content": "Approve the design?",
                  "source_key": "hubq:1:question"}])
    (isolated / "spool" / "broken.jsonl").write_text("{not json\n")
    assert service.drain_spool() == {"files": 1, "failed": 1}
    assert list((isolated / "spool").glob("*.jsonl")) == []
    assert (isolated / "spool" / "bad" / "broken.jsonl").exists()
    assert service.health()["events"] == 1


def _rpc(client, method, params=None, number=1):
    response = client.post("/mcp", json={"jsonrpc": "2.0", "id": number, "method": method, "params": params or {}},
                           headers={"Accept": "application/json, text/event-stream",
                                    "MCP-Protocol-Version": "2025-06-18"})
    assert response.status_code == 200, response.text
    return response.json()


def test_mcp_over_http(client, service):
    init = _rpc(client, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                       "clientInfo": {"name": "test", "version": "1"}})
    assert init["result"]["serverInfo"]["name"] == "eventlog"
    tools = {t["name"] for t in _rpc(client, "tools/list", number=2)["result"]["tools"]}
    assert tools == {"memory_list", "memory_search", "memory_read", "memory_query", "memory_describe", "memory_note"}
    note = _rpc(client, "tools/call", {"name": "memory_note", "arguments": {"text": "lesson: run the gate",
                                                                            "topic": "lesson"}}, 3)
    note_id = json.loads(note["result"]["content"][0]["text"])["id"]
    assert isinstance(note_id, int)
    found = _rpc(client, "tools/call", {"name": "memory_search", "arguments": {"query": "gate", "kind": "note"}}, 4)
    hits = json.loads(found["result"]["content"][0]["text"])["hits"]
    assert [h["id"] for h in hits] == [note_id]
    query = _rpc(client, "tools/call", {"name": "memory_query", "arguments": {"sql": "PRAGMA user_version"}}, 5)
    assert "error" in json.loads(query["result"]["content"][0]["text"])


def test_mcp_stdio_tool_list_and_calls(db, service, isolated):
    service.writer.append([{"host": "codex", "session_id": "x1", "kind": "assistant_msg",
                            "content": "stdio smoke text", "source_key": "x1:0"}])
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    env = {k: v for k, v in os.environ.items() if k.startswith(("EVENTLOG_", "PATH", "HOME"))}
    env.update(EVENTLOG_URL="http://127.0.0.1:9", EVENTLOG_SESSION="stdio-test", EVENTLOG_AGENT="core")
    params = StdioServerParameters(command=sys.executable, args=["-m", "eventlog.mcp"], env=env, cwd=str(ROOT))

    async def run():
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                names = sorted(t.name for t in (await session.list_tools()).tools)
                found = await session.call_tool("memory_search", {"query": "stdio smoke"})
                note = await session.call_tool("memory_note", {"text": "writer is down, so spool it"})
                return names, json.loads(found.content[0].text), json.loads(note.content[0].text)

    names, found, note = asyncio.run(run())
    assert names == ["memory_describe", "memory_list", "memory_note", "memory_query", "memory_read", "memory_search"]
    assert found["hits"][0]["session_id"] == "x1"
    assert note["id"] is None and note["spooled"].endswith(".jsonl")
    assert service.drain_spool() == {"files": 1, "failed": 0}
    rows = service.writer.conn.execute("SELECT session_id, agent, json_extract(meta, '$.via') FROM events"
                                       " WHERE kind = 'note'").fetchall()
    assert rows == [("stdio-test", "core", "memory_note")]
