#!/usr/bin/env python3
"""The `agentscope` MCP server that a CLI worker launches over stdio.

It forwards the AgentScope tools of one session to the CLI. The AgentScope
service listens on a Unix socket (``--socket``); this process lists the
tools it gets from there and forwards every call. A call blocks until the
AgentScope ReAct loop has run the tool, which can take minutes (a team
worker, a human approval), so the CLI must have a long MCP tool timeout.

A CLI can also stop a call that sends nothing for some time: Claude Code
aborts after 1800 s with "sent no response or progress" (its
``CLAUDE_CODE_MCP_TOOL_IDLE_TIMEOUT``). An ``AskUser`` question waits for the
owner for hours, so while a call waits, this server sends a
``notifications/progress`` keepalive every ``KEEPALIVE`` seconds to a client
that gave a ``progressToken``.

Standard library only: any python3 can run it.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys

PROTOCOL = "2025-06-18"
# Seconds between two progress keepalives of one waiting tool call.
KEEPALIVE = float(os.environ.get("AGENTSCOPE_BRIDGE_KEEPALIVE", "60") or 60)


class Host:
    """The JSON-lines connection to the AgentScope service."""

    def __init__(self, path: str, notify) -> None:
        self.path = path
        self.notify = notify
        self.writer: asyncio.StreamWriter | None = None
        self.waiters: dict[int, asyncio.Future] = {}
        self.next_id = 0
        self.lock = asyncio.Lock()

    async def connect(self) -> bool:
        if not self.path:
            return False
        for _ in range(50):
            try:
                reader, self.writer = await asyncio.open_unix_connection(self.path, limit=64 * 1024 * 1024)
                asyncio.create_task(self._read(reader))
                return True
            except OSError:
                await asyncio.sleep(0.2)
        return False

    async def _read(self, reader: asyncio.StreamReader) -> None:
        while True:
            line = await reader.readline()
            if not line:
                break
            try:
                data = json.loads(line)
            except ValueError:
                continue
            if data.get("op") == "tools_changed":
                await self.notify()
                continue
            waiter = self.waiters.pop(data.get("id"), None)
            if waiter is not None and not waiter.done():
                waiter.set_result(data)
        for waiter in self.waiters.values():
            if not waiter.done():
                waiter.set_result({"error": "The AgentScope session closed."})
        self.waiters.clear()
        self.writer = None

    async def request(self, payload: dict) -> dict:
        if self.writer is None:
            return {"error": "The AgentScope session is not connected."}
        async with self.lock:
            self.next_id += 1
            ident = self.next_id
            waiter = asyncio.get_running_loop().create_future()
            self.waiters[ident] = waiter
            self.writer.write((json.dumps({**payload, "id": ident}) + "\n").encode())
            await self.writer.drain()
        return await waiter


class Server:
    """A minimal MCP stdio server (JSON-RPC 2.0, newline-delimited)."""

    def __init__(self, socket_path: str) -> None:
        self.out_lock = asyncio.Lock()
        self.host = Host(socket_path, self.tools_changed)
        self.ready = False

    async def send(self, message: dict) -> None:
        async with self.out_lock:
            sys.stdout.write(json.dumps(message) + "\n")
            sys.stdout.flush()

    async def tools_changed(self) -> None:
        if self.ready:
            await self.send({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"})

    async def keepalive(self, token, name: str) -> None:
        """Progress notifications while a call waits, so the CLI does not stop
        a call that is silent for a long time (an AskUser question)."""
        count = 0
        while True:
            await asyncio.sleep(KEEPALIVE)
            count += 1
            await self.send({"jsonrpc": "2.0", "method": "notifications/progress",
                             "params": {"progressToken": token, "progress": count,
                                        "message": f"{name} still waits ({int(count * KEEPALIVE)} s)"}})

    async def handle(self, message: dict) -> None:
        method = message.get("method")
        ident = message.get("id")
        params = message.get("params") or {}
        if method == "initialize":
            result = {
                "protocolVersion": params.get("protocolVersion") or PROTOCOL,
                "capabilities": {"tools": {"listChanged": True}},
                "serverInfo": {"name": "agentscope", "version": "1.0.0"},
                "instructions": (
                    "These tools belong to the AgentScope session that runs you: "
                    "team members, plans, schedules, questions to the user and other "
                    "service tools. Use your own native tools for files and the shell."
                ),
            }
        elif method == "notifications/initialized":
            self.ready = True
            return
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            reply = await self.host.request({"op": "list"}) if self.host.path else {"tools": []}
            result = {"tools": reply.get("tools") or []}
        elif method == "tools/call":
            token = (params.get("_meta") or {}).get("progressToken")
            keepalive = (asyncio.create_task(self.keepalive(token, str(params.get("name", ""))))
                         if token is not None and KEEPALIVE > 0 else None)
            try:
                reply = await self.host.request({
                    "op": "call",
                    "name": params.get("name", ""),
                    "arguments": params.get("arguments") or {},
                })
            finally:
                if keepalive is not None:
                    keepalive.cancel()
            if "error" in reply:
                result = {"content": [{"type": "text", "text": reply["error"]}], "isError": True}
            else:
                result = {"content": reply.get("content") or [], "isError": bool(reply.get("isError"))}
        elif ident is None:
            return  # an unknown notification
        else:
            await self.send({"jsonrpc": "2.0", "id": ident,
                             "error": {"code": -32601, "message": f"Unknown method {method}"}})
            return
        if ident is not None:
            await self.send({"jsonrpc": "2.0", "id": ident, "result": result})

    async def run(self) -> None:
        await self.host.connect()
        loop = asyncio.get_running_loop()
        reader = asyncio.StreamReader(limit=64 * 1024 * 1024)
        await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)
        tasks = set()
        while True:
            line = await reader.readline()
            if not line:
                break
            try:
                message = json.loads(line)
            except ValueError:
                continue
            task = asyncio.create_task(self.handle(message))
            tasks.add(task)
            task.add_done_callback(tasks.discard)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--socket")
    group.add_argument("--socket-env", help="Read the socket path from this environment variable. Empty: no tools.")
    args = parser.parse_args()
    asyncio.run(Server(args.socket or os.environ.get(args.socket_env, "")).run())


if __name__ == "__main__":
    main()
