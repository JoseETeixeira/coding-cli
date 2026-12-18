"""A small client of the coding-cli AgentScope service (stdlib only).

Used by ``ask.py`` (terminal) and ``mcp_server.py`` (Claude Code / Codex).
"""
from __future__ import annotations

import json
import os
import threading
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable, Iterator

API = os.environ.get("AGENTSCOPE_HUB_API", "http://127.0.0.1:8765/api")
USER = os.environ.get("AGENTSCOPE_HUB_USER", "owner")
# The panel page is /agents; deep links go to the proxied app itself.
UI = os.environ.get("AGENTSCOPE_HUB_UI", "http://localhost:3001/apps/agents")
STATE = Path(os.environ.get("AGENTSCOPE_HUB_STATE", "~/.local/share/agentscope")).expanduser()
DEFAULT_MODEL = os.environ.get("AGENTSCOPE_HUB_MODEL", "claude-opus-5-5")


class ServiceError(RuntimeError):
    pass


def call(method: str, path: str, body: dict | None = None, timeout: float = 60) -> dict:
    req = urllib.request.Request(API + path, method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"X-User-ID": USER, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        raise ServiceError(f"{method} {path}: HTTP {exc.code}: {exc.read().decode()[:600]}") from exc
    except urllib.error.URLError as exc:
        raise ServiceError(f"The agent service at {API} does not answer ({exc.reason}). "
                           "Start it: systemctl --user start agentscope-hub") from exc


def agents() -> dict[str, dict]:
    return {a["data"]["name"]: a for a in call("GET", "/agent/").get("agents", [])}


def models(provider: str = "") -> dict[str, tuple[str, str, str]]:
    """model name -> (credential type, credential id, model class)."""
    out = {}
    for cred in call("GET", "/credential/").get("credentials", []):
        kind = cred["data"]["type"]
        if provider and provider not in (kind, kind.removesuffix("_credential")):
            continue
        query = urllib.parse.urlencode({"provider": kind})
        for card in call("GET", f"/model/?{query}").get("models", []):
            out.setdefault(card["name"], (kind, cred["id"], card.get("model_class", "")))
    return out


def model_config(model: str, workdir: str = "", effort: str = "", provider: str = "") -> dict:
    known = models(provider)
    if model not in known:
        raise ServiceError(f"Unknown model {model!r}. Known: {', '.join(sorted(known))}")
    kind, cred, model_class = known[model]
    params = {k: v for k, v in (("workdir", workdir), ("effort", effort)) if v}
    return {"type": kind, "credential_id": cred, "model": model, "model_class": model_class, "parameters": params}


def new_session(agent_id: str, name: str, model: str, workdir: str = "", effort: str = "", provider: str = "") -> str:
    body = {"agent_id": agent_id, "name": name[:80], "chat_model_config": model_config(model, workdir, effort, provider)}
    return call("POST", "/sessions/", body)["session_id"]


def session_url(agent_id: str, session_id: str) -> str:
    return f"{UI}/chat/{agent_id}/{session_id}"


def stream(agent_id: str, session_id: str, ready: threading.Event | None = None) -> Iterator[dict]:
    query = urllib.parse.urlencode({"agent_id": agent_id})
    req = urllib.request.Request(f"{API}/sessions/{session_id}/stream?{query}", headers={"X-User-ID": USER})
    with urllib.request.urlopen(req, timeout=24 * 3600) as resp:
        if ready is not None:
            ready.set()
        for raw in resp:
            line = raw.decode("utf-8", "replace").rstrip("\n")
            if line.startswith("data:"):
                try:
                    yield json.loads(line[5:])
                except ValueError:
                    continue


# The sender name of a message that ``run`` posts. It is not "owner": the event-log
# writer (eventlog/sources/hub.py, OWNER_NAMES) stores only "owner" and "user"
# messages as host 'web', and skill mining reads those rows as the owner's words.
ASK_SENDER = "agent-ask"


def run(agent_id: str, session_id: str, text: str, on_event: Callable[[dict], None] | None = None,
        timeout: float | None = None, sender: str = ASK_SENDER) -> dict:
    """Send one message and wait for the reply (at most ``timeout`` seconds).
    Returns the reply text, the tool calls and the finish state; ``finished``
    is empty while the turn still runs. ``sender`` is the message name."""
    ready = threading.Event()
    done = threading.Event()
    result = {"text": "", "tools": [], "finished": "", "error": None}
    reply_ids: set[str] = set()
    started = threading.Event()

    def listen() -> None:
        try:
            for event in stream(agent_id, session_id, ready):
                kind = event.get("type", "")
                if on_event:
                    on_event(event)
                if kind == "REPLY_START":
                    reply_ids.add(event.get("reply_id", ""))
                elif kind == "TEXT_BLOCK_DELTA":
                    result["text"] += event.get("delta", "")
                elif kind == "TEXT_BLOCK_END":
                    result["text"] += "\n"
                elif kind.startswith("TOOL_CALL") and event.get("name"):
                    result["tools"].append(event.get("name"))
                elif kind == "REPLY_END" and started.is_set():
                    result["finished"] = event.get("finished_reason") or ""
                    result["error"] = event.get("error")
                    done.set()
                    return
        except Exception as exc:  # noqa: BLE001 - surfaced to the caller
            result["error"] = f"{type(exc).__name__}: {exc}"
            done.set()

    thread = threading.Thread(target=listen, daemon=True)
    thread.start()
    ready.wait(30)
    message = {"name": sender, "role": "user", "content": [{"type": "text", "text": text}]}
    call("POST", "/chat/", {"agent_id": agent_id, "session_id": session_id, "input": message})
    started.set()
    done.wait(timeout)
    result["text"] = result["text"].strip()
    return result
