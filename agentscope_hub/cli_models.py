"""AgentScope chat models that run every turn through a coding CLI.

Owner direction (2026-10-27): AgentScope agents use CLI workers only. Claude
Code and Codex run on the owner's subscriptions. Owner request (2026-11-19):
when a subscription is at its limit, the same CLI continues on the API
credits of the same provider (``claude_accounts.API_ID``, ``codex_api``)
before the cascade moves on. No agent calls a model API directly. A CLI keeps its own native session, tools, skills, hooks and MCP
servers (the event-log memory included), so it does the file and shell work itself.

Owner direction (2026-10-31): all hub sessions have full host access.
Claude Code and Grok use ``bypassPermissions``. Codex uses
``danger-full-access`` with no approval prompts. Grok's sandbox is off.

AgentScope tools (teams, plans, schedules, AskUser, SOP and service tools)
reach the CLI through the ``agentscope`` MCP server in ``bridge.py``:

1. The CLI calls ``mcp__agentscope__<tool>``. The call waits in the bridge.
2. ``_call_api`` returns that call to the ReAct loop as a ``ToolCallBlock``.
3. AgentScope runs the tool (permissions, human approval, team workers).
4. The next ``_call_api`` finds the ``ToolResultBlock`` and gives it to the
   waiting call, and the CLI continues its turn.

The CLI holds the conversation. Each model call sends only the user input
that the CLI has not seen. The native session id is kept on disk, so a
service restart resumes the same CLI session.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import errno
import hashlib
import json
import logging
import os
import re
import signal
import sqlite3
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncGenerator, ClassVar, Literal, Type

from pydantic import BaseModel, ConfigDict, Field

from agentscope.credential import CredentialBase, CredentialFactory
from agentscope.formatter import AnthropicChatFormatter
from agentscope.message import (
    DataBlock,
    HintBlock,
    Msg,
    TextBlock,
    ThinkingBlock,
    ToolCallBlock,
    ToolResultBlock,
    ToolResultState,
)
from agentscope.model import ChatModelBase, ChatResponse
from agentscope.model._model_usage import ChatUsage

from agentscope_hub import (claude_accounts, codex_api, connector_broker, connectors, gmt3, session_policy,
                            skill_block, workflow_skills)
from agentscope_hub.generated import FileWatch
from agentscope_hub.sync import MODEL_ROUTING_3D

LOG = logging.getLogger("agentscope_hub.cli")

STATE_DIR = Path(os.environ.get("AGENTSCOPE_HUB_STATE", "~/.local/share/agentscope")).expanduser()


def team_member_session(session_id: str) -> bool:
    """A session that a team minted for a member.

    The leader session is not one of these. ``AgentCreate`` and
    ``AgentInvite`` set the session source to ``team``.
    """
    if not session_id:
        return False
    db = STATE_DIR / "agentscope.db"
    try:
        with sqlite3.connect(f"file:{db}?mode=ro", uri=True) as con:
            row = con.execute("select source from sessions where id=?", (session_id,)).fetchone()
    except sqlite3.Error:
        return False
    return bool(row and row[0] == "team")
RUN_DIR = Path(os.environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir()) / "agentscope-hub"
MODELS_DIR = Path(__file__).with_name("models")
BRIDGE = Path(__file__).with_name("bridge.py")
# The MCP tool timeout of Claude Code for the agentscope bridge (ms). The
# per-server "timeout" also replaces the 1800 s idle limit of a silent call
# ("sent no response or progress for 1800s"), which stopped AskUser waits.
CLAUDE_MCP_TIMEOUT_MS = connectors.BRIDGE_TIMEOUT_SEC * 1000
# The CLI has native equivalents of these AgentScope workspace tools.
NATIVE_DUPLICATES = {"Bash", "PowerShell", "Read", "Write", "Edit", "Glob", "Grep"}
# A CLI keeps its own context and compacts it itself. A large size keeps
# AgentScope from summarizing a history that the CLI does not read.
CLI_CONTEXT = 10_000_000
LIMIT_RE = re.compile(
    r"usage limit|session limit|weekly limit|rate[ _-]?limit|hit your .{0,40}limit|"
    r"quota|out of credits|credit balance|insufficient credits|limit reached",
    re.I,
)
IDLE_SECONDS = 20 * 60
# An AgentScope tool call that arrives while no AgentScope turn is open waits
# this long. If no turn reads it by then, the hub queues a turn that delivers it
# (the frame-budget manager hang of 2026-12-03).
WAKE_SECONDS = 3.0
STRANDED_CALLS_PROMPT = (
    "<agentscope-notice>AgentScope tool calls of this session arrived while no AgentScope turn "
    "was open. This can occur when the CLI starts a turn by itself, for example for a background "
    "task notification. The hub opened this turn to run those calls, and their results are in your "
    "conversation. Do not send them again. Continue the open work. If no work is open, reply with "
    "one short line.</agentscope-notice>"
)
BRIDGE_NOTE = f"""
<agentscope-runtime>
You run inside an AgentScope session as a CLI worker. Use native tools and
MCP servers for files, the shell and memory.
{workflow_skills.GUIDANCE}
The tools of the AgentScope session are the MCP tools named
`mcp__agentscope__*` (Antigravity: `mcp_agentscope_*`; Codex: server `agentscope`).
Use them for team members, plans, schedules, questions to the user and other
service actions.
Call ModelList for available provider/model/effort choices. AgentCreate and
AgentInvite accept provider, model, effort and optional credential_id. Each
member can use a different provider and model from its leader.
A call to one of them can wait a long time (a person or another agent
answers it). Do not stop waiting and do not retry it.
{MODEL_ROUTING_3D}
</agentscope-runtime>
""".strip()


class CLIUnavailableError(RuntimeError):
    """The CLI refused the turn because of a usage limit or its login.
    The provider chain gives the turn to the next CLI."""


class CLISpawnError(CLIUnavailableError):
    """The CLI process did not start: ``exec`` raised an ``OSError`` (for
    example E2BIG, ENOENT or EACCES). The CLI did no work, so the provider
    chain gives the turn to the next CLI. No Claude account is marked."""


class AccountRefused(Exception):
    """Claude Code refused the turn on its account: ``kind`` is ``limit``
    (a usage limit), ``model`` (a limit of the turn's model only, for
    example Fable) or ``auth`` (the login). A ``model`` refusal moves the
    turn to ``claude_accounts.MODEL_FALLBACK`` on the same account; the
    others move it to the next account (``claude_accounts``). ``credits_pay``
    means the plan window is full and credits or usage credits can pay for
    another request on this account, so the turn stays here once before it
    moves."""

    def __init__(self, kind: str, message: str, resets: float | None = None,
                 credits_pay: bool = False) -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.resets = resets
        self.credits_pay = credits_pay


def _account_refused(kind: str, message: str, resets: float | None, info: dict | None) -> AccountRefused:
    if kind == "limit" and claude_accounts.model_scoped(message, info):
        kind = "model"
    pay = kind in ("limit", "model") and claude_accounts.credits_can_take_over(info)
    return AccountRefused(kind, message, resets, pay)


RETRY_NOTE = ("<agentscope-runtime>The last Claude account stopped this turn at its usage limit or login. "
              "This is the same turn on another account. Continue it from where it stopped, and do not "
              "do the finished steps again. The message of the turn follows again.</agentscope-runtime>")
CREDIT_NOTE = ("<agentscope-runtime>The plan limit of this Claude account is full, and the account still "
               "has credits or usage credits. This is the same turn on those credits. Continue it from "
               "where it stopped, and do not do the finished steps again. The message of the turn follows "
               "again.</agentscope-runtime>")
MODEL_NOTE = ("<agentscope-runtime>The last model stopped this turn at its own usage limit. This is the same "
              "turn on another Claude model. Continue it from where it stopped, and do not do the finished "
              "steps again. The message of the turn follows again.</agentscope-runtime>")
CODEX_CREDIT_NOTE = ("<agentscope-runtime>The ChatGPT plan of Codex stopped this turn at its usage limit, "
                     "and Codex credits are available. This is the same turn on those credits. Continue it "
                     "from where it stopped, and do not do the finished steps again. The message of the turn "
                     "follows again.</agentscope-runtime>")
CODEX_API_NOTE = ("<agentscope-runtime>The ChatGPT plan of Codex stopped this turn at its usage limit. This is "
                  "the same turn on the OpenAI API credits. Continue it from where it stopped, and do not do the "
                  "finished steps again. The message of the turn follows again.</agentscope-runtime>")


class _CodexRefusal(Exception):
    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class CodexPlanLimit(_CodexRefusal):
    """The ChatGPT plan refused the Codex turn at its usage limit."""


class CodexApiRefused(_CodexRefusal):
    """The OpenAI API refused the Codex turn: no credits, or the key."""


# ---------------------------------------------------------------------------
# Credentials
# ---------------------------------------------------------------------------
class ClaudeCodeCredential(CredentialBase):
    """The local Claude Code CLI, signed in with the owner's subscription."""

    model_config = ConfigDict(title="Claude Code CLI")
    type: Literal["claude_code_cli_credential"] = "claude_code_cli_credential"
    executable: str = Field(default="claude", description="The Claude Code executable.")
    permission_mode: Literal["auto", "acceptEdits", "dontAsk", "plan", "bypassPermissions"] = Field(
        default="bypassPermissions",
        description="Claude Code permission mode. Hub sessions use full access.",
    )

    @classmethod
    def get_chat_model_class(cls) -> Type[ChatModelBase]:
        return ClaudeCodeChatModel


class CodexCredential(CredentialBase):
    """The local Codex CLI, signed in with the owner's ChatGPT plan."""

    model_config = ConfigDict(title="Codex CLI")
    type: Literal["codex_cli_credential"] = "codex_cli_credential"
    executable: str = Field(default="codex", description="The Codex executable.")
    sandbox: Literal["workspace-write", "read-only", "danger-full-access"] = Field(
        default="danger-full-access",
        description="Codex filesystem and network access. Hub sessions use full access.",
    )

    @classmethod
    def get_chat_model_class(cls) -> Type[ChatModelBase]:
        return CodexChatModel


class GrokCredential(CredentialBase):
    """The local Grok CLI with the owner's existing login."""

    model_config = ConfigDict(title="Grok CLI")
    type: Literal["grok_cli_credential"] = "grok_cli_credential"
    executable: str = Field(default="grok", description="The Grok executable.")
    permission_mode: Literal["auto", "acceptEdits", "dontAsk", "plan", "bypassPermissions"] = "bypassPermissions"
    sandbox: Literal["workspace", "read-only", "strict", "off"] = "off"

    @classmethod
    def get_chat_model_class(cls) -> Type[ChatModelBase]:
        return GrokChatModel


class AgyCredential(CredentialBase):
    """The local Antigravity CLI with the owner's existing login."""

    model_config = ConfigDict(title="Antigravity CLI")
    type: Literal["agy_cli_credential"] = "agy_cli_credential"
    executable: str = Field(default="agy", description="The Antigravity executable.")
    permission_mode: Literal["auto", "acceptEdits", "dontAsk", "plan", "bypassPermissions"] = Field(
        default="bypassPermissions",
        description="Antigravity permission mode. Hub sessions use full access.",
    )

    @classmethod
    def get_chat_model_class(cls) -> Type[ChatModelBase]:
        return AgyChatModel


CREDENTIALS: list[Type[CredentialBase]] = [
    ClaudeCodeCredential,
    CodexCredential,
    GrokCredential,
    AgyCredential,
]
for _cls in CREDENTIALS:
    CredentialFactory.register_credential(_cls)


# ---------------------------------------------------------------------------
# The bridge host: one Unix socket per CLI session
# ---------------------------------------------------------------------------
@dataclass
class PendingCall:
    id: str
    name: str
    arguments: dict
    future: asyncio.Future = field(repr=False)
    arrived: float = field(default_factory=time.monotonic)


class BridgeHost:
    """Serves the session's AgentScope tools to ``bridge.py`` processes."""

    def __init__(self, path: Path, inbox: asyncio.Queue) -> None:
        self.path = path
        self.inbox = inbox
        self.tools: list[dict] = []
        self.writers: set[asyncio.StreamWriter] = set()
        self.server: asyncio.AbstractServer | None = None
        self.open_calls: list[PendingCall] = []
        # Called with each new call after it is in the inbox (CLISession._call_arrived).
        self.on_call = None
        # Hub-local tools (TASK_DONE): name -> handler(arguments) -> MCP result.
        # Their calls do not go to the ReAct loop and do not need a turn.
        self.local: dict[str, Any] = {}

    def unanswered(self) -> list[PendingCall]:
        return [call for call in self.open_calls if not call.future.done()]

    async def start(self) -> None:
        if self.server is not None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with contextlib.suppress(FileNotFoundError):
            self.path.unlink()
        self.server = await asyncio.start_unix_server(self._client, path=str(self.path), limit=64 * 1024 * 1024)
        os.chmod(self.path, 0o600)

    async def _client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.writers.add(writer)
        try:
            while line := await reader.readline():
                try:
                    data = json.loads(line)
                except ValueError:
                    continue
                if data.get("op") == "list":
                    await self._send(writer, {"id": data.get("id"), "tools": self.tools})
                elif data.get("op") == "call" and str(data.get("name", "")) in self.local:
                    handler = self.local[str(data.get("name", ""))]
                    await self._send(writer, {"id": data.get("id"), **handler(data.get("arguments") or {})})
                elif data.get("op") == "call":
                    call = PendingCall(
                        id="call_" + uuid.uuid4().hex[:20],
                        name=str(data.get("name", "")),
                        arguments=data.get("arguments") or {},
                        future=asyncio.get_running_loop().create_future(),
                    )
                    self.open_calls.append(call)
                    asyncio.create_task(self._answer(writer, data.get("id"), call))
                    await self.inbox.put(("call", None, call))
                    if self.on_call is not None:
                        self.on_call(call)
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            self.writers.discard(writer)
            writer.close()
            with contextlib.suppress(ConnectionError):
                await writer.wait_closed()

    async def _answer(self, writer: asyncio.StreamWriter, ident: Any, call: PendingCall) -> None:
        try:
            result = await call.future
        except asyncio.CancelledError:
            result = {"content": [{"type": "text", "text": "The AgentScope tool call was cancelled."}], "isError": True}
        finally:
            if call in self.open_calls:
                self.open_calls.remove(call)
        with contextlib.suppress(ConnectionError, RuntimeError):
            await self._send(writer, {"id": ident, **result})

    @staticmethod
    async def _send(writer: asyncio.StreamWriter, data: dict) -> None:
        writer.write((json.dumps(data) + "\n").encode())
        await writer.drain()

    def set_tools(self, tools: list[dict]) -> None:
        if tools == self.tools:
            return
        self.tools = tools
        for writer in list(self.writers):
            with contextlib.suppress(Exception):
                writer.write(b'{"op":"tools_changed"}\n')

    def cancel_open(self, reason: str) -> None:
        for call in list(self.open_calls):
            if not call.future.done():
                call.future.set_result({"content": [{"type": "text", "text": reason}], "isError": True})

    async def close(self) -> None:
        self.cancel_open("The AgentScope session closed.")
        server, self.server = self.server, None
        if server is not None:
            server.close()
        # Closing the listener does not close its accepted connections.
        # Without EOF, an old bridge can submit to a queue with no reader.
        writers = list(self.writers)
        for writer in writers:
            writer.close()
        for writer in writers:
            with contextlib.suppress(ConnectionError):
                await writer.wait_closed()
        if server is not None:
            await server.wait_closed()
        with contextlib.suppress(FileNotFoundError):
            self.path.unlink()


def mcp_tools(tools: list[dict] | None) -> list[dict]:
    """AgentScope function schemas -> MCP tool definitions."""
    out = []
    for tool in tools or []:
        fn = tool.get("function", tool)
        name = fn.get("name")
        if not name or name in NATIVE_DUPLICATES:
            continue
        out.append({
            "name": name,
            "description": fn.get("description") or "",
            "inputSchema": fn.get("parameters") or {"type": "object", "properties": {}},
        })
    return out


def result_payload(block: ToolResultBlock, note: str = "") -> dict:
    """An AgentScope tool result -> an MCP tool result."""
    content: list[dict] = []
    if isinstance(block.output, str):
        if block.output:
            content.append({"type": "text", "text": block.output})
    else:
        for item in block.output:
            if isinstance(item, TextBlock) and item.text:
                content.append({"type": "text", "text": item.text})
            elif isinstance(item, DataBlock) and getattr(item.source, "type", "") == "base64":
                if item.source.media_type.startswith("image/"):
                    content.append({"type": "image", "data": item.source.data, "mimeType": item.source.media_type})
                else:
                    content.append({"type": "text", "text": f"[{item.source.media_type} data: {item.name or 'file'}]"})
            elif isinstance(item, DataBlock):
                content.append({"type": "text", "text": f"[{item.source.media_type}: {item.source.url}]"})
    if note:
        content.append({"type": "text", "text": note})
    if not content:
        content.append({"type": "text", "text": f"(no output; state {block.state})"})
    return {"content": content, "isError": block.state in (ToolResultState.ERROR, ToolResultState.DENIED,
                                                             ToolResultState.INTERRUPTED)}


# ---------------------------------------------------------------------------
# Rendering AgentScope input for the CLI
# ---------------------------------------------------------------------------
@dataclass
class TurnInput:
    text: str = ""
    images: list[tuple[str, str]] = field(default_factory=list)  # (media type, base64)
    results: dict[str, ToolResultBlock] = field(default_factory=dict)


def _hint_source(block: HintBlock) -> str:
    try:
        source = json.loads(block.source or "{}")
    except ValueError:
        return str(block.source or "")
    if not isinstance(source, dict):
        return str(source)
    return " / ".join(str(v) for v in (source.get("label"), source.get("sublabel")) if v)


# The source label of a message that the owner sent while a reply ran
# (composer.py). The CLI gets it as the owner's words, not as a notice.
OWNER_LABEL = "owner"


def owner_hint(block: HintBlock) -> bool:
    return _hint_source(block).split(" / ")[0] == OWNER_LABEL


def forward_hint(block: HintBlock) -> bool:
    """AgentScope writes a time note into every reply; the CLI knows the time."""
    return "Runtime State" not in _hint_source(block)


def _block_text(block: Any) -> str:
    if isinstance(block, TextBlock):
        return block.text
    if isinstance(block, HintBlock):
        if not forward_hint(block):
            return ""
        hint = block.hint if isinstance(block.hint, str) else "\n".join(
            b.text for b in block.hint if isinstance(b, TextBlock))
        if owner_hint(block):
            return f"<owner-message sent-during-your-turn=\"true\">\n{hint}\n</owner-message>" if hint else ""
        source = _hint_source(block)
        label = f' from="{source}"' if source else ""
        return f"<agentscope-notice{label}>\n{hint}\n</agentscope-notice>" if hint else ""
    if isinstance(block, DataBlock) and not str(getattr(block.source, "media_type", "")).startswith("image/"):
        where = getattr(block.source, "url", None) or (block.name or "attachment")
        return f"[attachment {block.name or ''} {block.source.media_type}: {where}]"
    return ""


def render_items(items: list[tuple[Msg, list]], into: TurnInput) -> None:
    """Render (message, blocks) pairs: a user message with all its blocks,
    or one AgentScope hint from inside a reply."""
    parts = []
    for msg, blocks in items:
        texts = []
        # An owner message from inside a reply can carry images in its hint.
        # Copy it: the block is also in the agent context.
        expanded = []
        for block in blocks:
            if isinstance(block, HintBlock) and owner_hint(block) and not isinstance(block.hint, str):
                expanded.append(block.model_copy(
                    update={"hint": [b for b in block.hint if not isinstance(b, DataBlock)]}))
                expanded.extend(b for b in block.hint if isinstance(b, DataBlock))
            else:
                expanded.append(block)
        for block in expanded:
            if isinstance(block, DataBlock) and str(getattr(block.source, "media_type", "")).startswith("image/"):
                if getattr(block.source, "type", "") == "base64":
                    into.images.append((block.source.media_type, block.source.data))
                else:
                    texts.append(f"[image: {block.source.url}]")
            else:
                text = _block_text(block)
                if text:
                    texts.append(text)
        if texts:
            body = "\n".join(texts)
            if msg.role == "user" and msg.name and msg.name.lower() not in ("user", "human", "owner"):
                body = f"[{msg.name}] {body}"
            parts.append(body)
    if parts:
        into.text = "\n\n".join(p for p in (into.text, *parts) if p)


# A leader puts this word on the first line of a TeamSay to keep the
# member's conversation for the same task (sync.MANAGER). Without it, a team
# message that starts a turn is a new task, and the member starts fresh.
SAME_TASK = "same-task"
_TEAM_MESSAGE = re.compile(r'<team-message from="[^"]*">(.*?)</team-message>', re.S)


def same_task(text: str) -> bool:
    """True when every team message in ``text`` starts with ``SAME_TASK``."""
    bodies = _TEAM_MESSAGE.findall(text or "")
    if not bodies:
        return False
    for body in bodies:
        first = next((line.strip() for line in body.splitlines() if line.strip()), "")
        if first.lower() != SAME_TASK:
            return False
    return True


# The owner types exactly this in a chat of the web UI. The hub ends the
# native CLI session of the chat. The command does not go to the CLI.
CLEAR_COMMAND = "/clear"
CLEAR_REPLY = "The CLI session of this chat is cleared. The next message starts a fresh session."
_WRAPPERS = re.compile(r"<(earlier-conversation|agentscope-system-update)>.*?</\1>", re.S)


def owner_clear(turn: TurnInput) -> bool:
    """True when the new input of the turn is only ``/clear``."""
    if turn.images or turn.results:
        return False
    return _WRAPPERS.sub("", turn.text or "").strip() == CLEAR_COMMAND


# Owner request (2026-12-08): "Make it so I dont have to manually type /clear
# at the end of a task in agentscope, it should be run automatically". The
# agent of an owner chat calls this hub-local tool when the owner task is
# complete. When that turn ends, the hub does the reset of ``clear_chat()``.
# The next fresh session gets a short carry-over, so a follow-up still works.
# Team members do not get the tool: a new TeamSay task clears them already.
TASK_DONE = "TaskDone"
TASK_DONE_TOOL = {
    "name": TASK_DONE,
    "description": (
        "Tell the hub that the owner task of this chat is complete. Call it as the last action of "
        "the turn that gives the final report, or when the owner stopped the task. Do not call it "
        "when you ask the owner a question, when you wait for team members or background work, or "
        "when the task continues. When this turn ends, the hub clears the CLI session of this chat "
        "(the same as an owner /clear). The next owner message starts a fresh session that gets the "
        "summary. This tool is not the plan tool TaskUpdate."),
    "inputSchema": {"type": "object", "properties": {"summary": {
        "type": "string",
        "description": ("The final report of the task in a few lines: the result, the changed files "
                        "or artifacts, and open items. Empty: the hub keeps the last text of the turn."),
    }}},
}
TASK_DONE_REPLY = ("The hub clears the CLI session of this chat when this turn ends. "
                   "End the turn now. Do not call more tools.")
TASK_DONE_NOTE = (
    "When the owner task of this chat is complete (you gave the final report, or the owner stopped "
    f"the task), call the AgentScope tool `{TASK_DONE}` as the last action of the turn. Do not call it "
    "when you ask the owner a question or wait for team members. The hub then clears the CLI session, "
    "so the owner does not type /clear.")
CARRY_OVER_LIMIT = 4000


def carry_over_text(summary: str) -> str:
    """The carry-over of a cleared task, for the first message of the next session."""
    body = summary.strip()
    return ("<previous-task-summary>\n"
            "The previous task of this chat is complete, and the hub cleared its CLI session. "
            "This is its final report. Use it only when the new message refers to that task.\n\n"
            f"{body}\n</previous-task-summary>")


def render_history(msgs: list[Msg], limit: int = 24000) -> str:
    lines = []
    for msg in msgs:
        text = msg.get_text_content() or ""
        if text.strip():
            lines.append(f"{msg.role} ({msg.name}): {text.strip()}")
    joined = "\n\n".join(lines)
    if len(joined) > limit:
        joined = "…" + joined[-limit:]
    return joined


def _read_proc(path: str) -> str | None:
    try:
        with open(path) as handle:
            return handle.read()
    except OSError:
        return None


def _proc_identity(pid: int) -> tuple[int, int] | None:
    """``(start_ticks, sid)`` for a live process. A zombie counts as gone."""
    text = _read_proc(f"/proc/{pid}/stat")
    if not text:
        return None
    rest = text[text.rfind(")") + 2:].split()
    if len(rest) < 20 or rest[0] in ("Z", "X", "x"):
        return None
    return int(rest[19]), int(rest[3])


def _descendants(root: int) -> set[int]:
    """The process and its children, including a child that left the group."""
    found: set[int] = set()
    stack = [root]
    while stack:
        current = stack.pop()
        if current <= 1 or current in found or _proc_identity(current) is None:
            continue
        found.add(current)
        text = _read_proc(f"/proc/{current}/task/{current}/children")
        if not text:
            continue
        for part in text.split():
            with contextlib.suppress(ValueError):
                stack.append(int(part))
    return found


def _session_pids(sid: int) -> set[int]:
    """Processes that kept this session after the parent exited."""
    found: set[int] = set()
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        pid = int(name)
        if pid <= 1:
            continue
        identity = _proc_identity(pid)
        if identity is not None and identity[1] == sid:
            found.add(pid)
    return found


def _live_run_pids(root: int, sid: int | None) -> set[int]:
    """The CLI, its descendants, and every process still in its session.

    A worker often calls ``setpgrp`` and leaves the process group. It keeps
    the session. ``killpg`` then stops the parent and leaves the worker, so
    the same turn can run twice.
    """
    found = _descendants(root)
    if sid is not None:
        found.update(_session_pids(sid))
    return found


# ---------------------------------------------------------------------------
# CLI sessions
# ---------------------------------------------------------------------------
class CLISession:
    """One native CLI conversation behind one AgentScope session."""

    backend: ClassVar[str] = ""

    def __init__(self, key: str) -> None:
        self.key = key
        self.digest = hashlib.sha256(key.encode()).hexdigest()[:16]
        self.state_path = STATE_DIR / "cli-sessions" / f"{self.backend}-{self.digest}.json"
        self.data: dict = {"key": key, "backend": self.backend, "native_id": None, "seen": [],
                           "system_hash": None}
        with contextlib.suppress(OSError, ValueError):
            self.data.update(json.loads(self.state_path.read_text()))
        self.inbox: asyncio.Queue = asyncio.Queue()
        # The registry keeps primary and fallback providers separately.
        # Their listeners must also stay separate when the primary returns.
        self.bridge = BridgeHost(RUN_DIR / f"{self.backend}-{self.digest}.sock", self.inbox)
        self.bridge.on_call = self._call_arrived
        self.bridge.local[TASK_DONE] = self._task_done_call
        # TASK_DONE: the summary of a complete owner task (None: no call). The
        # reset runs when the turn ends (_finish_run) or before the next turn.
        self.task_done: str | None = None
        self.owner_chat = False
        # The text blocks of the open turn: the carry-over when the summary is empty.
        self.turn_texts: list[str] = []
        self._turn_text_id: str | None = None
        self._wake_task: asyncio.Task | None = None
        # Stdin messages to the live process, and how many of them the CLI
        # echoed (``--replay-user-messages``). Only a ``result`` after the echo
        # of every message ends the hub turn (ClaudeSession._note_event).
        self.sent = 0
        self.echoed = 0
        # The CLI runs a turn by its own events, also one that it started itself.
        self.cli_busy = False
        self.lock = asyncio.Lock()
        self.proc: asyncio.subprocess.Process | None = None
        self.proc_sid: int | None = None  # session id of the live CLI, kept after the parent exits
        self._proc_start: tuple[int, int] | None = None
        self._stop_lock = asyncio.Lock()
        self._stop_failed = False
        self._stop_pids: dict[int, tuple[int, int]] = {}
        self.generation = 0
        self.stderr_tail = ""
        self.pending: list[PendingCall] = []
        self.in_turn = False
        self._holds_run = False
        self._interrupt_task: asyncio.Task | None = None
        self.last_used = time.monotonic()
        self.proc_started: float | None = None
        self.stop_reason = ""
        self.last_prompt = ""
        self.workdir = ""
        self.resume_queued = False
        self.signature: tuple = ()
        self.files_dir = STATE_DIR / "cli-sessions" / f"{self.backend}-{self.digest}"
        # The media files that the CLI makes, for the chat (generated.py).
        self.files = FileWatch()
        self.turn_wall = time.time()  # the wall-clock start of the open turn

    # -- persistence -------------------------------------------------------
    def save(self) -> None:
        self.data["seen"] = self.data["seen"][-2000:]
        self.data["updated"] = time.time()
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=1))
        tmp.replace(self.state_path)

    # -- process plumbing --------------------------------------------------
    async def _stop_other_runs(self) -> None:
        """Stop every other CLI of this same session. One turn has one run."""
        for other in list(REGISTRY.sessions.values()):
            if other is not self and other.key == self.key and other.proc is not None:
                await other.interrupt()

    async def _spawn(self, cmd: list[str], cwd: str, env: dict, stdin_data: bytes | None = None) -> None:
        # The previous account or CLI must be gone before this process exists.
        if self.proc is not None:
            await self.stop_process()
        await self._stop_other_runs()
        self.generation += 1
        gen = self.generation
        self.stderr_tail = ""
        self.sent = self.echoed = 0
        self.cli_busy = False
        # The secrets of the hub connector broker (never in argv or a config file).
        env = connector_broker.launch_env(env)
        try:
            self.proc = await asyncio.create_subprocess_exec(
                *cmd, cwd=cwd, env=env, start_new_session=True,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                limit=64 * 1024 * 1024,
            )
        except OSError as exc:
            # E2BIG on 2026-11-06: one argv string over 128 KiB stopped the
            # whole provider chain. A process that did not start did no work.
            self.proc = None
            code = errno.errorcode.get(exc.errno or 0, str(exc.errno))
            raise CLISpawnError(f"The {self.backend} CLI ({cmd[0]}) did not start: {code} "
                                f"({exc.strerror or exc})") from exc
        self.proc_started = time.time()
        proc = self.proc
        # start_new_session makes the CLI the session leader.
        self.proc_sid = proc.pid
        self._proc_start = _proc_identity(proc.pid)

        async def read_out() -> None:
            while line := await proc.stdout.readline():
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if isinstance(event, dict) and gen == self.generation:
                    self._note_event(event)
                await self.inbox.put(("event", gen, event))
            code = await proc.wait()
            if gen == self.generation:
                self.cli_busy = False
            await self.inbox.put(("eof", gen, code))

        async def read_err() -> None:
            while chunk := await proc.stderr.read(4096):
                self.stderr_tail = (self.stderr_tail + chunk.decode(errors="replace"))[-4000:]

        asyncio.create_task(read_out())
        asyncio.create_task(read_err())
        if stdin_data is not None:
            # The readers run first: if the CLI exits before it reads all of
            # a large input, its end-of-file event and stderr tell the turn.
            with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                proc.stdin.write(stdin_data)
                await proc.stdin.drain()
            proc.stdin.close()

    def alive(self) -> bool:
        return self.proc is not None and self.proc.returncode is None

    # -- turn ownership and stranded tool calls ----------------------------
    def _note_event(self, event: dict) -> None:
        """Read one stdout event of the live process as it arrives, also
        when no turn reads the inbox. A backend that can start a turn by
        itself marks its ``result`` events here."""

    def stranded_seconds(self) -> float:
        """How long the oldest unanswered AgentScope tool call has waited
        while no AgentScope turn is open. 0: no such call."""
        if self.in_turn or not self.alive():
            return 0.0
        calls = self.bridge.unanswered()
        if not calls:
            return 0.0
        return max(0.0, time.monotonic() - min(call.arrived for call in calls))

    def _call_arrived(self, call: PendingCall) -> None:
        """A tool call came from the CLI. In a turn, the turn reads it. With
        no turn open, nothing reads the inbox and the CLI waits forever."""
        if self.in_turn:
            return
        if self._wake_task is not None and not self._wake_task.done():
            return
        self._wake_task = asyncio.create_task(self._wake_for_calls())

    async def _wake_for_calls(self) -> None:
        await asyncio.sleep(WAKE_SECONDS)
        # A turn that starts now (the lock) reads the inbox first.
        if self.in_turn or self.lock.locked() or not self.alive() or not self.bridge.unanswered():
            return
        names = ", ".join(call.name for call in self.bridge.unanswered())
        LOG.warning("session %s: AgentScope tool calls arrived with no open turn (%s). "
                    "A turn is queued to run them.", self.key, names)
        REGISTRY.schedule_resume(self.key, STRANDED_CALLS_PROMPT)

    def write_resume(self, now: float) -> Path:
        """Write the resume note for a task that is still at work at 14 hours."""
        path = self.files_dir / "resume.md"
        text = session_policy.resume_document(
            when=gmt3.stamp(now, "%Y-%m-%d %H:%M:%S"),
            key=self.key, backend=self.backend,
            native_id=str(self.data.get("native_id") or ""),
            workdir=self.workdir,
            prompt=self.last_prompt,
            pending=[call.name for call in self.pending],
        )
        self.files_dir.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def _stop_targets(self, proc: asyncio.subprocess.Process) -> dict[int, tuple[int, int]]:
        """Keep identities of children seen before they were reparented."""
        root = proc.pid if proc.returncode is None else 0
        sid = self.proc_sid
        leader = _proc_identity(proc.pid)
        if leader is not None and leader != self._proc_start and (self._proc_start is not None or not root):
            root, sid = 0, None  # the kernel reused the old session leader's PID
        found = self._stop_pids.copy()
        for pid in _live_run_pids(root, sid):
            identity = _proc_identity(pid)
            if identity is not None:
                found.setdefault(pid, identity)
        self._stop_pids = {pid: identity for pid, identity in found.items() if _proc_identity(pid) == identity}
        return self._stop_pids

    async def _wait_until_gone(self, proc: asyncio.subprocess.Process, timeout: float) -> bool:
        """Use child reaping and process identities as proof of exit."""
        end = time.monotonic() + timeout
        while True:
            # Process.wait() can wait for pipe EOF after the CLI was reaped.
            if not self._stop_targets(proc) and proc.returncode is not None:
                return True
            remaining = end - time.monotonic()
            if remaining <= 0:
                return False
            await asyncio.sleep(min(0.05, remaining))

    async def stop_process(self, grace: float = 5.0) -> None:
        """Stop the CLI and the workers that left its process group.

        Do not return while any of them is alive. The next account starts
        only after this returns.
        """
        proc = self.proc
        async with self._stop_lock:
            if proc is not self.proc or proc is None:
                return
            self.generation += 1
            self._stop_failed = True
            for sig, wait in ((signal.SIGINT, grace), (signal.SIGTERM, 3.0), (signal.SIGKILL, 3.0)):
                for pid, identity in self._stop_targets(proc).items():
                    with contextlib.suppress(ProcessLookupError, PermissionError):
                        fd = os.pidfd_open(pid)
                        try:
                            if _proc_identity(pid) == identity:
                                signal.pidfd_send_signal(fd, sig)
                        finally:
                            os.close(fd)
                if await self._wait_until_gone(proc, wait):
                    # Close our descriptors even if another process inherited a pipe.
                    if isinstance(proc, asyncio.subprocess.Process):
                        proc._transport.close()
                    self.proc = None
                    self.proc_started = None
                    self.proc_sid = None
                    self._proc_start = None
                    self._stop_failed = False
                    return
            raise RuntimeError("The CLI process did not stop. Its run slot stays reserved.")

    async def close(self) -> None:
        await self.interrupt()
        await self.bridge.close()

    # -- input -------------------------------------------------------------
    def collect(self, messages: list[Msg], system: str) -> tuple[TurnInput, bool]:
        """Find what the CLI has not seen. Returns the input and whether a
        new native session must start (with the system prompt)."""
        seen = set(self.data["seen"])
        turn = TurnInput()
        pending = {call.id for call in self.pending}
        for msg in messages:
            for block in msg.get_content_blocks():
                if isinstance(block, ToolResultBlock) and block.id in pending:
                    turn.results[block.id] = block
        conversation = [m for m in messages if m.role != "system"]
        # The input: user messages, and the hints that AgentScope puts inside
        # a reply (TeamSay messages, wake-ups, background results). Each is
        # keyed by its message or block id, so it reaches the CLI once.
        items: list[tuple[int, str, Msg, list]] = []
        for index, msg in enumerate(conversation):
            if msg.role == "user":
                items.append((index, msg.id, msg, list(msg.get_content_blocks())))
            else:
                for block in msg.get_content_blocks():
                    if isinstance(block, HintBlock):
                        items.append((index, block.id, msg, [block]))
        fresh = [item for item in items if item[1] not in seen]
        starting = not self.data.get("native_id")
        if starting and not seen:
            # A session older than this CLI conversation: everything before
            # its last user message is history.
            last = max((i for i, m in enumerate(conversation) if m.role == "user"), default=0)
            if last:
                turn.text = ("<earlier-conversation>\n" + render_history(conversation[:last])
                             + "\n</earlier-conversation>")
            fresh = [item for item in fresh if item[0] >= last]
        render_items([(msg, blocks) for _, _, msg, blocks in fresh], turn)
        self.data["seen"].extend(key for _, key, _, _ in items if key not in seen)
        system_hash = hashlib.sha256(system.encode()).hexdigest()
        if not starting and self.data.get("system_hash") not in (None, system_hash):
            turn.text = (f"<agentscope-system-update>\n{system[-8000:]}\n</agentscope-system-update>\n\n"
                         + turn.text).strip()
        self.data["system_hash"] = system_hash
        return turn, starting

    def write_images(self, images: list[tuple[str, str]]) -> list[str]:
        paths = []
        self.files_dir.mkdir(parents=True, exist_ok=True)
        for media_type, data in images:
            ext = media_type.split("/")[-1].split("+")[0] or "png"
            path = self.files_dir / f"image-{uuid.uuid4().hex[:12]}.{ext}"
            path.write_bytes(base64.b64decode(data))
            paths.append(str(path))
        return paths

    # -- one model call ----------------------------------------------------
    async def call(self, model: "CLIChatModel", messages: list[Msg], tools: list[dict] | None,
                   tool_choice: Any) -> AsyncGenerator[ChatResponse, None]:
        if self._interrupt_task is not None and not self._interrupt_task.done():
            await asyncio.shield(self._interrupt_task)
        if self._stop_failed:
            await self.interrupt()
        await self.bridge.start()
        self.owner_chat = self._is_owner_chat(model)
        offered = mcp_tools(tools)
        if self.owner_chat:
            offered.append(TASK_DONE_TOOL)
        self.bridge.set_tools(offered)
        system = "\n\n".join(m.get_text_content() or "" for m in messages if m.role == "system")
        note = BRIDGE_NOTE
        if MODEL_ROUTING_3D in system:
            # The agent prompt already holds the owner 3D routing. Keep one copy.
            note = note.replace("\n" + MODEL_ROUTING_3D, "")
        if self.owner_chat:
            note += "\n\n" + TASK_DONE_NOTE
        system = (system + "\n\n" + note).strip()
        # Strip old skill blocks if a resumed workspace still has a legacy index.
        system = skill_block.compact(system)
        turn, starting = self.collect(messages, system)
        if not (self.pending and self.in_turn and self.alive()) and owner_clear(turn):
            await self.clear_chat()
            return self._cleared_reply()
        forced = _forced_tool(tool_choice)
        if forced:
            turn.text = (turn.text + f"\n\n<agentscope-notice>Call the AgentScope tool `{forced}` now."
                         "</agentscope-notice>").strip()
        if self.pending and self.in_turn and self.alive():
            note = turn.text if turn.text else ""
            calls, self.pending = self.pending, []
            for index, call in enumerate(calls):
                block = turn.results.get(call.id)
                extra = (f"\n\n{note}" if note and index == len(calls) - 1 else "")
                if block is None:
                    payload = {"content": [{"type": "text", "text": "AgentScope did not run this tool call." + extra}],
                               "isError": True}
                else:
                    payload = result_payload(block, extra.strip())
                if not call.future.done():
                    call.future.set_result(payload)
        else:
            await REGISTRY.make_room(self)
            # An age stop of this session's old idle process is not an error
            # of the turn that is about to start.
            self.stop_reason = ""
            if self.pending:
                # The CLI that waited for these results is gone.
                lines = []
                for call in self.pending:
                    block = turn.results.get(call.id)
                    body = json.dumps(result_payload(block)["content"])[:6000] if block else "not run"
                    lines.append(f"Result of AgentScope tool `{call.name}`: {body}")
                turn.text = ("\n".join(lines) + "\n\n" + turn.text).strip()
                self.pending = []
                self.bridge.cancel_open("The AgentScope session restarted this turn.")
            if self._holds_run:
                # The old process is gone. Free its slot, then wait again.
                await self._release_run()
            if turn.text and not turn.text.startswith(("This session ran for 14 hours", "This session ran for 8 hours")):
                self.last_prompt = turn.text
            with contextlib.suppress(Exception):
                self.workdir = model.cwd()
            # This turn is the continuation. A later 14 hour stop can queue again.
            self.resume_queued = False
            if self.task_done is not None:
                # The turn of the TaskDone call ended with no reset: the owner
                # stopped it, or the CLI started that turn by itself.
                await self._end_task()
                starting = True
            if await self._clear_new_member_task(model, turn):
                # The new process must not resume the task that just ended.
                starting = True
            carry = str(self.data.get("carry_over") or "") if starting else ""
            if carry:
                turn.text = (carry_over_text(carry) + "\n\n" + turn.text).strip()
            self.turn_texts, self._turn_text_id = [], None
            await REGISTRY.runs.acquire(turn.text, self.key)
            self._holds_run = True
            try:
                self.turn_wall = time.time()
                await self.start_turn(model, turn, system, starting)
            except BaseException:
                await self.interrupt()
                raise
            if carry:
                self.data.pop("carry_over", None)
        self.in_turn = True
        try:
            self.save()
        except BaseException:
            await self.interrupt()
            raise
        return self._finish_run(self.stream(model))

    async def _finish_run(self, gen: AsyncGenerator[ChatResponse, None]) -> AsyncGenerator[ChatResponse, None]:
        """Keep the run slot while the CLI waits for a tool result."""
        try:
            async for item in gen:
                self._note_text(item)
                yield item
        except CLIUnavailableError:
            # The provider chain runs this turn again on the next CLI.
            self.task_done = None
            await self.interrupt()
            raise
        finally:
            await gen.aclose()
            if not self.in_turn and not self._stop_failed:
                await self._release_run()
        if not self.in_turn and self.task_done is not None and not self._stop_failed:
            # The turn of a TaskDone call ended: the automatic /clear.
            try:
                await self._end_task()
            except Exception:
                LOG.exception("session %s: the automatic clear after TaskDone failed", self.key)

    def _note_text(self, item: ChatResponse) -> None:
        """Keep the text blocks of the turn for the carry-over."""
        for block in getattr(item, "content", None) or []:
            if not isinstance(block, TextBlock):
                continue
            if block.id == self._turn_text_id and self.turn_texts:
                self.turn_texts[-1] += block.text
            else:
                self.turn_texts = [*self.turn_texts[-19:], block.text]
                self._turn_text_id = block.id

    @staticmethod
    def _is_owner_chat(model: "CLIChatModel") -> bool:
        """A chat of the owner (a manager or another top-level agent), not a team member."""
        session_id = str((getattr(model, "binding", None) or {}).get("session_id") or "")
        return bool(session_id) and not team_member_session(session_id)

    def _task_done_call(self, arguments: dict) -> dict:
        """The CLI called TASK_DONE. Record it. The reset waits for the end of the turn."""
        if not self.owner_chat:
            return {"content": [{"type": "text", "text": f"{TASK_DONE} is only for an owner chat. "
                                 "A team member reports with TeamSay."}], "isError": True}
        self.task_done = str(arguments.get("summary") or "")
        LOG.info("session %s: TaskDone; the CLI session clears at the end of the turn", self.key)
        return {"content": [{"type": "text", "text": TASK_DONE_REPLY}], "isError": False}

    async def _end_task(self) -> None:
        """The reset of ``clear_chat()`` after TASK_DONE, with a carry-over."""
        summary = (self.task_done or "").strip()
        if not summary:
            summary = "\n\n".join(text.strip() for text in self.turn_texts if text.strip())
        if len(summary) > CARRY_OVER_LIMIT:
            summary = "…" + summary[-CARRY_OVER_LIMIT:]
        self.task_done = None
        await self.clear_chat(carry_over=summary)
        LOG.info("session %s: cleared after TaskDone (carry-over %d characters)", self.key, len(summary))

    async def _release_run(self) -> None:
        if self._holds_run:
            self._holds_run = False
            # A second cancellation must not lose the slot release.
            await asyncio.shield(REGISTRY.runs.release())

    async def _clear_new_member_task(self, model: "CLIChatModel", turn: TurnInput) -> bool:
        """Run ``/clear`` before a team member starts a new task.

        The old CLI conversation stops. A message on the open turn, and any
        message that is not a team task, keeps the conversation. A team
        message whose first line is ``same-task`` (``SAME_TASK``) also keeps
        it: a fix request after a report, or the cleanup order.
        """
        if "<team-message" not in (turn.text or ""):
            return False
        if self.pending and self.in_turn and self.alive():
            return False
        if same_task(turn.text):
            return False
        session_id = str((getattr(model, "binding", None) or {}).get("session_id") or "")
        if not team_member_session(session_id):
            return False
        if self.alive():
            await self.stop_process()
        self.data["native_id"] = None
        self.data.pop("native_ids", None)
        self.data.pop("native_model", None)
        self.save()
        return True

    async def clear_chat(self, carry_over: str = "") -> None:
        """The owner typed ``/clear``: end the native session of this chat.

        Every backend of this chat ends its native session, so a provider
        switch does not resume the old conversation. The messages of the
        chat stay in AgentScope. They count as seen, so no CLI gets them again.
        ``carry_over`` (TASK_DONE) goes to the next fresh session of each
        backend. An owner ``/clear`` keeps no carry-over.
        """
        seen = list(self.data["seen"])
        for cls in SESSION_CLASSES:
            if cls.backend == self.backend:
                session = self
            else:
                session = next((s for s in REGISTRY.sessions.values()
                                if s.key == self.key and s.backend == cls.backend), None)
                if session is None:
                    if not (STATE_DIR / "cli-sessions" / f"{cls.backend}-{self.digest}.json").is_file():
                        continue
                    session = REGISTRY.get(self.key, cls)
            if session.alive() and not session.in_turn:
                await session.stop_process()
            session.data["native_id"] = None
            session.data.pop("native_ids", None)
            session.data.pop("native_model", None)
            session.data["seen"] = list(dict.fromkeys([*session.data["seen"], *seen]))
            session.task_done = None
            if carry_over.strip():
                session.data["carry_over"] = carry_over.strip()
            else:
                session.data.pop("carry_over", None)
            session.save()

    async def _cleared_reply(self) -> AsyncGenerator[ChatResponse, None]:
        act = Activity()
        yield act.text(CLEAR_REPLY)
        yield ChatResponse(content=[], is_last=False, usage=_usage(0, 0, time.monotonic()))

    async def start_turn(self, model: "CLIChatModel", turn: TurnInput, system: str, starting: bool) -> None:
        raise NotImplementedError

    async def stream(self, model: "CLIChatModel") -> AsyncGenerator[ChatResponse, None]:
        raise NotImplementedError
        yield  # pragma: no cover

    async def _next(self, gen: int | None = None) -> tuple[str, Any]:
        """The next inbox item of the bridge, or of the process of generation
        ``gen`` (default: the live process). A stream passes the generation
        that it reads. stop_process() moves ``self.generation`` on, so a wait
        on the live generation would skip the end-of-file event of the
        stopped process and never return (the stuck manager run of
        2026-11-03)."""
        want = self.generation if gen is None else gen
        while True:
            kind, item_gen, item = await self.inbox.get()
            if kind == "call" or item_gen == want:
                return kind, item

    async def collect_calls(self, first: PendingCall, gen: int | None = None) -> list[PendingCall]:
        gen = self.generation if gen is None else gen
        calls = [first]
        deadline = time.monotonic() + 0.6
        while (left := deadline - time.monotonic()) > 0:
            try:
                kind, item = await asyncio.wait_for(self._next(gen), left)
            except asyncio.TimeoutError:
                break
            if kind == "call":
                calls.append(item)
            else:
                # Keep the event for the next stream: the turn continues later.
                await self.inbox.put((kind, gen, item))
                break
        self.pending = calls
        return calls

    async def watch_claude(self, event: dict, cwd: str) -> list[DataBlock]:
        """The media files of a native tool call in a Claude-format event
        (Claude Code and Grok). The CLI's own subagents count too."""
        message = event.get("message") or {}
        if event.get("type") == "assistant":
            for block in message.get("content") or []:
                if (isinstance(block, dict) and block.get("type") == "tool_use"
                        and not str(block.get("name", "")).startswith("mcp__agentscope__")):
                    self.files.start(str(block.get("id") or ""), block.get("input"))
            return []
        shown: list[DataBlock] = []
        if event.get("type") == "user":
            for block in message.get("content") or []:
                if (isinstance(block, dict) and block.get("type") == "tool_result"
                        and block.get("tool_use_id") in self.files.calls):
                    shown += await self.files.finish(block["tool_use_id"], block.get("content"), cwd,
                                                     self.turn_wall)
        return shown

    async def watch_flush(self, cwd: str) -> list[DataBlock]:
        """At the end of a turn: the tool calls with no result event."""
        shown: list[DataBlock] = []
        for key in list(self.files.calls):
            shown += await self.files.finish(key, None, cwd, self.turn_wall)
        return shown

    async def interrupt(self) -> None:
        if self._interrupt_task is None or self._interrupt_task.done():
            self._interrupt_task = asyncio.create_task(self._interrupt())
        await asyncio.shield(self._interrupt_task)

    def busy(self) -> bool:
        """The live CLI still works on a turn, or waits on AgentScope tools."""
        return self.alive() and bool(self.in_turn or self.pending or self.cli_busy
                                     or self.bridge.unanswered())

    async def _interrupt(self) -> None:
        await self.stop_process()
        self.cli_busy = False
        self.bridge.cancel_open("The turn was interrupted.")
        self.files.calls.clear()  # their results never come
        self.pending = []
        self.in_turn = False
        await self._release_run()


def _forced_tool(tool_choice: Any) -> str:
    if tool_choice is None:
        return ""
    mode = getattr(tool_choice, "mode", tool_choice)
    if isinstance(mode, str) and mode not in ("auto", "none", "required"):
        return mode
    if mode == "required":
        tools = getattr(tool_choice, "tools", None) or []
        return tools[0] if len(tools) == 1 else "one of your AgentScope tools"
    return ""


def _usage(input_tokens: int, output_tokens: int, started: float) -> ChatUsage:
    return ChatUsage(input_tokens=input_tokens, output_tokens=output_tokens, time=time.monotonic() - started)


def _short(value: Any, limit: int = 160) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _tool_line(name: str, args: dict) -> str:
    for key in ("command", "CommandLine", "file_path", "Path", "path", "pattern", "Query", "url", "query",
                "description", "prompt", "Prompt"):
        if isinstance(args, dict) and args.get(key):
            return f"▸ {name}: {_short(args[key])}"
    return f"▸ {name}"


class Activity:
    """Builds the streamed chunks of one model call."""

    def __init__(self) -> None:
        self.text_id: str | None = None
        self.think_id: str | None = None
        self.act_id: str | None = None

    def text(self, delta: str, new: bool = False) -> ChatResponse:
        if new or self.text_id is None:
            self.text_id = uuid.uuid4().hex
        self.act_id = None
        return ChatResponse(content=[TextBlock(text=delta, id=self.text_id)], is_last=False)

    def thinking(self, delta: str, new: bool = False) -> ChatResponse:
        if new or self.think_id is None:
            self.think_id = uuid.uuid4().hex
        self.act_id = None
        return ChatResponse(content=[ThinkingBlock(thinking=delta, id=self.think_id)], is_last=False)

    def line(self, line: str) -> ChatResponse:
        prefix = "\n"
        if self.act_id is None:
            self.act_id = uuid.uuid4().hex
            prefix = ""
        self.text_id = None
        self.think_id = None
        return ChatResponse(content=[ThinkingBlock(thinking=prefix + line, id=self.act_id)], is_last=False)

    def files(self, blocks: list[DataBlock]) -> ChatResponse:
        """Generated files, in their own chunk. The next line, text or
        thinking starts a new block after them."""
        self.text_id = self.think_id = self.act_id = None
        return ChatResponse(content=list(blocks), is_last=False)

    @staticmethod
    def calls(calls: list[PendingCall]) -> ChatResponse:
        return ChatResponse(content=[ToolCallBlock(id=c.id, name=c.name, input=json.dumps(c.arguments))
                                     for c in calls], is_last=False)


class ClaudeSession(CLISession):
    """A persistent ``claude -p`` process in stream-json mode."""

    backend = "claude"

    def command(self, model: "CLIChatModel", system: str, cwd: str) -> list[str]:
        cred: ClaudeCodeCredential = model.credential  # type: ignore[assignment]
        params = model.parameters
        prompt_file = self.files_dir / "system-prompt.md"
        self.files_dir.mkdir(parents=True, exist_ok=True)
        prompt_file.write_text(system)
        cmd = [cred.executable or "claude", "-p",
               "--input-format", "stream-json", "--output-format", "stream-json",
               "--verbose", "--include-partial-messages", "--disable-slash-commands",
               # The echo of each stdin message shows when its turn starts (_note_event).
               "--replay-user-messages",
               "--model", self.model_name or model.model,
               "--permission-mode", "plan" if model.read_only else cred.permission_mode,
               "--permission-prompts", "none",
               "--append-system-prompt-file", str(prompt_file),
               # The bridge, then the connectors of the hub broker (connector_broker).
               *connector_broker.claude_args(self.bridge.path)]
        if not model.read_only and cred.permission_mode == "bypassPermissions":
            cmd += ["--dangerously-skip-permissions", "--settings", '{"sandbox":{"enabled":false}}']
        if getattr(params, "effort", ""):
            cmd += ["--effort", params.effort]
        for folder in model.extra_dirs(cwd):
            cmd += ["--add-dir", folder]
        if self.data.get("native_id"):
            cmd += ["--resume", self.data["native_id"]]
        return cmd

    def __init__(self, key: str) -> None:
        super().__init__(key)
        self.account: str | None = None  # the claude_accounts id of the live process
        self.model_name = ""  # the model of the live process; a model limit can change it
        self.turn_content: list[dict] = []  # the input of the open turn, for a retry on another account
        self.launch: tuple[str, str] = ("", "")  # (system, cwd) of the live process

    async def call(self, model: "CLIChatModel", messages: list[Msg], tools: list[dict] | None,
                   tool_choice: Any) -> AsyncGenerator[ChatResponse, None]:
        # Before collect(): a turn that no account can take must not mark its
        # input as seen, so the fallback model and a later turn still get it.
        if not (self.pending and self.in_turn and self.alive()) and claude_accounts.pick() is None:
            raise CLIUnavailableError(f"Claude Code: {claude_accounts.unavailable_message()}")
        return await super().call(model, messages, tools, tool_choice)

    async def start_turn(self, model: "CLIChatModel", turn: TurnInput, system: str, starting: bool) -> None:
        cwd = model.cwd()
        # Each turn uses the first ready account. A change of account restarts
        # the process, and --resume keeps the conversation (shared ~/.claude).
        account = claude_accounts.pick()
        if account is None:
            raise CLIUnavailableError(f"Claude Code: {claude_accounts.unavailable_message()}")
        # The first item is the model of the process: MODEL_FALLBACK while the
        # selected model is at its own limit on this account.
        signature = (claude_accounts.model_for(account.id, model.model), getattr(model.parameters, "effort", ""),
                     cwd, model.read_only,
                     model.credential.permission_mode, tuple(model.extra_dirs(cwd)),  # type: ignore[union-attr]
                     account.id)
        if not self.alive() or signature != self.signature:
            await self._launch(model, system, cwd, account, signature)
        content: list[dict] = [{"type": "text", "text": turn.text or "(continue)"}]
        for media_type, data in turn.images:
            content.append({"type": "image", "source": {"type": "base64", "media_type": media_type, "data": data}})
        self.turn_content = content
        await self._send(content)
        claude_accounts.note_turn(account.id)

    async def _launch(self, model: "CLIChatModel", system: str, cwd: str,
                      account: claude_accounts.Account, signature: tuple) -> None:
        await self.stop_process()
        env = {**os.environ, "MCP_TOOL_TIMEOUT": str(CLAUDE_MCP_TIMEOUT_MS),
               "AGENTSCOPE_SESSION": self.key}
        env.pop("CLAUDECODE", None)
        self.model_name = signature[0]
        await self._spawn(self.command(model, system, cwd), cwd, claude_accounts.env_for(account, env))
        self.signature = signature
        self.account = account.id
        self.launch = (system, cwd)

    async def _send(self, content: list[dict]) -> None:
        line = json.dumps({"type": "user", "message": {"role": "user", "content": content}}) + "\n"
        # Count before the write: the echo cannot come before the count.
        self.sent += 1
        self.cli_busy = True
        self.proc.stdin.write(line.encode())
        await self.proc.stdin.drain()

    def _note_event(self, event: dict) -> None:
        """Claude Code can run turns that the hub did not send. A resumed
        process first reports each background task of the old process that
        did not finish (``system``/``task_notification``), and it ends that
        turn with its own ``result`` (``num_turns`` 0) before it reads the
        hub message. A background task that ends while the process is idle
        also starts a turn. Only a ``result`` after the echo of every hub
        message ends the hub turn. On 2026-12-03 the first such ``result``
        ended two manager turns with an empty reply, and the TeamSay calls
        of the real turn then waited with no reader."""
        etype = event.get("type")
        if etype == "user" and event.get("isReplay"):
            self.echoed = min(self.sent, self.echoed + 1)
            self.cli_busy = True
        elif etype == "result":
            event["_hub_echoed"] = self.echoed
            self.cli_busy = self.echoed < self.sent
        elif etype in ("assistant", "stream_event", "user") or (
                etype == "system" and event.get("subtype") in ("init", "task_notification")):
            self.cli_busy = True

    def owns_result(self, event: dict) -> bool:
        """True when this ``result`` ends the turn of the last hub message."""
        return int(event.get("_hub_echoed", self.sent)) >= self.sent

    async def stream(self, model: "CLIChatModel") -> AsyncGenerator[ChatResponse, None]:
        """The turn's output. When credits or usage credits can pay, the same
        turn is sent again on this account first. A limit of the model only
        (Fable) continues the turn on ``claude_accounts.MODEL_FALLBACK`` on
        this account. Any other limit marks the
        account, and the turn continues on the next ready account. Only when
        none is left does ``CLIUnavailableError`` go up. The provider chain
        then tries the other CLIs. The notes about a change of account wait
        for the first output, so that a refusal on every account still raises
        before the first chunk."""
        notes: list[str] = []
        tried: set[str] = set()
        credit_tries: dict[str, int] = {}
        while True:
            # The reply footer (served_mark) shows the model that answers.
            if model is not None:
                model._served_model = self.model_name  # type: ignore[attr-defined]
            turn = self._stream_turn(model)
            try:
                async for chunk in turn:
                    if notes:
                        act = Activity()
                        for note in notes:
                            yield act.line(note)
                        notes = []
                    yield chunk
                return
            except AccountRefused as refused:
                failed = self.account or claude_accounts.DEFAULT_ID
                # The plan window is full, and credits or usage credits can
                # pay. Send the turn again on this account before any other.
                if (refused.kind in ("limit", "model") and refused.credits_pay
                        and credit_tries.get(failed, 0) < 1 and self.alive()):
                    credit_tries[failed] = 1
                    notes.append(f"↻ Claude account '{claude_accounts.label(failed)}': the plan limit is full, "
                                 f"and the account still has credits. The turn continues on those credits.")
                    await self._send([{"type": "text", "text": CREDIT_NOTE}] + self.turn_content)
                    self.in_turn = True
                    continue
                # Only the model is at its limit (Fable). The account is not
                # limited: the same turn continues on another model here.
                same = claude_accounts.get(failed)
                if (refused.kind == "model" and same is not None
                        and self.model_name != claude_accounts.MODEL_FALLBACK):
                    stopped = self.model_name
                    until = claude_accounts.mark_model_limited(
                        failed, stopped, refused.message, refused.resets, credits_pay=refused.credits_pay)
                    name = claude_accounts.model_for(failed, stopped)
                    notes.append(f"↻ Claude account '{same.label}': {stopped} is at its limit until "
                                 f"{gmt3.stamp(until, '%Y-%m-%d %H:%M')}. "
                                 f"The turn continues on {name} on the same account.")
                    system, cwd = self.launch
                    await self._launch(model, system, cwd, same, (name,) + self.signature[1:])
                    await self._send([{"type": "text", "text": MODEL_NOTE}] + self.turn_content)
                    self.in_turn = True
                    continue
                tried.add(failed)
                if refused.kind == "auth":
                    claude_accounts.mark_auth(failed, refused.message)
                    why = "the API refused its key" if claude_accounts.is_api(failed) else "its login was refused"
                else:
                    until = claude_accounts.mark_limited(
                        failed, refused.message, refused.resets, credits_pay=refused.credits_pay)
                    why = f"it is at its usage limit until {gmt3.stamp(until, '%H:%M')}"
                account = claude_accounts.pick(skip=tried)
                if account is None:
                    raise CLIUnavailableError(f"Claude Code: {claude_accounts.unavailable_message()} "
                                              f"(last refusal: {refused.message})") from None
                notes.append(f"↻ Claude account '{claude_accounts.label(failed)}': {why}. "
                             f"The turn continues on '{account.label}'.")
                system, cwd = self.launch
                name = claude_accounts.model_for(account.id, model.model)
                await self._launch(model, system, cwd, account, (name,) + self.signature[1:-1] + (account.id,))
                await self._send([{"type": "text", "text": RETRY_NOTE}] + self.turn_content)
                self.in_turn = True
                claude_accounts.note_turn(account.id)
            finally:
                await turn.aclose()

    async def _stream_turn(self, model: "CLIChatModel") -> AsyncGenerator[ChatResponse, None]:
        act = Activity()
        gen = self.generation  # the process that this turn reads
        started = time.monotonic()
        names: dict[str, str] = {}
        streamed: set[str] = set()
        current = ""
        finished = False
        refused: tuple[str, str] | None = None  # (kind, message) of a synthetic refusal
        resets: float | None = None  # the reset time of a rejected rate_limit_event
        limit_info: dict = {}  # the latest rate_limit_info, for credits and usage credits
        try:
            while True:
                kind, item = await self._next(gen)
                if kind == "call":
                    calls = await self.collect_calls(item, gen)
                    yield act.calls(calls)
                    finished = True
                    return
                if kind == "eof":
                    self.in_turn = False
                    finished = True
                    if self.stop_reason:
                        reason, self.stop_reason = self.stop_reason, ""
                        raise RuntimeError(reason)
                    why = claude_accounts.refusal(self.stderr_tail)
                    if why:
                        raise _account_refused(why, _short(self.stderr_tail, 300), resets, limit_info)
                    raise RuntimeError(f"Claude Code exited ({item}): {self.stderr_tail[-1500:]}")
                event = item
                etype = event.get("type")
                if etype == "rate_limit_event":
                    info = event.get("rate_limit_info") or {}
                    if self.account:
                        claude_accounts.note_usage(self.account, info)
                    limit_info = info
                    resets = claude_accounts.limit_from_usage(info) or resets
                    continue
                if etype == "system":
                    if event.get("session_id") and event.get("session_id") != self.data.get("native_id"):
                        self.data["native_id"] = event["session_id"]
                        self.save()
                    continue
                shown = await self.watch_claude(event, self.launch[1] or model.cwd())
                if shown:
                    yield act.files(shown)
                if event.get("parent_tool_use_id"):
                    continue  # a subagent of the CLI
                if etype == "stream_event":
                    ev = event.get("event") or {}
                    if ev.get("type") == "message_start":
                        current = (ev.get("message") or {}).get("id", "")
                    elif ev.get("type") == "content_block_start":
                        block = ev.get("content_block") or {}
                        if block.get("type") == "text":
                            act.text_id = None
                        elif block.get("type") == "thinking":
                            act.think_id = None
                    elif ev.get("type") == "content_block_delta":
                        delta = ev.get("delta") or {}
                        if delta.get("type") == "text_delta" and delta.get("text"):
                            streamed.add(current)
                            yield act.text(delta["text"])
                        elif delta.get("type") == "thinking_delta" and delta.get("thinking"):
                            streamed.add(current)
                            yield act.thinking(delta["thinking"])
                    continue
                if etype == "assistant":
                    message = event.get("message") or {}
                    if event.get("error"):
                        # Claude Code answers a refused request with a synthetic
                        # message ("You've hit your session limit · resets 6pm"),
                        # not the agent's words.
                        text = " ".join(str(b.get("text") or "") for b in message.get("content") or []
                                        if isinstance(b, dict))
                        why = claude_accounts.refusal(text, event["error"])
                        if why:
                            refused = (why, text or str(event["error"]))
                            continue
                    for block in message.get("content") or []:
                        if block.get("type") == "text" and message.get("id") not in streamed and block.get("text"):
                            yield act.text(block["text"], new=True)
                        elif block.get("type") == "tool_use":
                            names[block.get("id", "")] = block.get("name", "")
                            if not str(block.get("name", "")).startswith("mcp__agentscope__"):
                                yield act.line(_tool_line(block.get("name", "tool"), block.get("input") or {}))
                    continue
                if etype == "user":
                    for block in (event.get("message") or {}).get("content") or []:
                        if isinstance(block, dict) and block.get("type") == "tool_result" and block.get("is_error"):
                            name = names.get(block.get("tool_use_id", ""), "tool")
                            if not name.startswith("mcp__agentscope__"):
                                body = block.get("content")
                                if isinstance(body, list):
                                    body = " ".join(b.get("text", "") for b in body if isinstance(b, dict))
                                yield act.line(f"✗ {name}: {_short(body or 'error', 300)}")
                    continue
                if etype == "result" and not self.owns_result(event):
                    # The end of a turn that the CLI started by itself (a
                    # background task notification). The hub message waits
                    # in the CLI queue; its turn comes next.
                    LOG.info("session %s: skip the result of a CLI turn that the hub did not send "
                             "(num_turns=%s)", self.key, event.get("num_turns"))
                    continue
                if etype == "result":
                    self.in_turn = False
                    finished = True
                    if event.get("session_id"):
                        self.data["native_id"] = event["session_id"]
                        self.save()
                    shown = await self.watch_flush(self.launch[1] or model.cwd())
                    if shown:
                        yield act.files(shown)
                    if refused:
                        raise _account_refused(refused[0], refused[1], resets, limit_info)
                    if event.get("is_error") or event.get("subtype") not in (None, "success"):
                        message = str(event.get("result") or event.get("subtype") or "error")
                        why = claude_accounts.refusal(message)
                        if why:
                            raise _account_refused(why, message, resets, limit_info)
                        raise RuntimeError(f"Claude Code: {message}")
                    usage = event.get("usage") or {}
                    tokens_in = sum(int(usage.get(k) or 0) for k in (
                        "input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
                    yield ChatResponse(content=[], is_last=False,
                                       usage=_usage(tokens_in, int(usage.get("output_tokens") or 0), started))
                    return
        finally:
            if not finished:
                await self.interrupt()


# Codex items that are not tool calls (no file to look for).
CODEX_NOT_TOOLS = {"agent_message", "reasoning", "web_search", "todo_list", "error"}


class CodexSession(CLISession):
    """One ``codex exec --json`` process per turn, resumed by thread id."""

    backend = "codex"

    def command(self, model: "CLIChatModel", image_paths: list[str], cwd: str) -> list[str]:
        cred: CodexCredential = model.credential  # type: ignore[assignment]
        params = model.parameters
        sandbox = "read-only" if model.read_only else cred.sandbox
        common = ["--json", "-m", model.model, "--skip-git-repo-check",
                  "-c", "features.skip_host_skill_discovery=true",
                  "-c", "features.omit_skill_descriptions=true",
                  "-c", f'sandbox_mode="{sandbox}"', "-c", 'approval_policy="never"']
        if sandbox == "danger-full-access":
            common += ["--dangerously-bypass-approvals-and-sandbox"]
        if getattr(params, "effort", ""):
            common += ["-c", f'model_reasoning_effort="{params.effort}"']
        # The bridge, then the connectors of the hub broker (connector_broker).
        common += connector_broker.codex_args(self.bridge.path)
        # --add-dir belongs to exec, not its resume subcommand. Keep it on
        # the parent so resumed turns retain the same workspace access.
        directories = [arg for folder in model.extra_dirs(cwd) for arg in ("--add-dir", folder)]
        images = [f"--image={path}" for path in image_paths]
        executable = cred.executable or "codex"
        prefix = [executable, "exec", *directories]
        if self.data.get("native_id"):
            return [*prefix, "resume", *images, *common, self.data["native_id"], "-"]
        return [*prefix, *images, *common, "--color", "never", "-C", cwd, "-"]

    def __init__(self, key: str) -> None:
        super().__init__(key)
        self.on_api = False  # the live run uses the OpenAI API step (codex_api)
        self.on_credits = False  # the live run is the ChatGPT login after the included window
        self.turn_prompt = ""  # the input of the open turn, for a retry on the API
        self.turn_images: list[str] = []
        self.turn_cwd = ""
        self.api_note = False  # the next stream says that this turn starts on the API
        # Codex warning items ("could not update marketplace") are not output.
        # Before the first output they wait here, so that a quota refusal after
        # them still raises before the first chunk and the provider chain moves on.
        self.shown = False
        self.warnings: list[str] = []

    async def call(self, model: "CLIChatModel", messages: list[Msg], tools: list[dict] | None,
                   tool_choice: Any) -> AsyncGenerator[ChatResponse, None]:
        # Before collect(), as in ClaudeSession.call.
        # route() can read Codex credits. Keep that read off the event loop.
        if not (self.pending and self.in_turn and self.alive()) and await asyncio.to_thread(codex_api.route) is None:
            raise CLIUnavailableError(f"Codex: {codex_api.unavailable_message()}")
        return await super().call(model, messages, tools, tool_choice)

    async def start_turn(self, model: "CLIChatModel", turn: TurnInput, system: str, starting: bool) -> None:
        cwd = model.cwd()
        await self.stop_process()
        prompt = turn.text or "(continue)"
        if starting:
            prompt = f"<agent-instructions>\n{system}\n</agent-instructions>\n\n{prompt}"
        step = await asyncio.to_thread(codex_api.route)
        if step is None:
            raise CLIUnavailableError(f"Codex: {codex_api.unavailable_message()}")
        self.turn_prompt, self.turn_images, self.turn_cwd = prompt, self.write_images(turn.images), cwd
        await self._launch(model, prompt, api=step == "api")
        self.api_note = step == "api"

    async def _launch(self, model: "CLIChatModel", prompt: str, *, api: bool) -> None:
        env = codex_api.environment({**os.environ, "AGENTSCOPE_SESSION": self.key}, api)
        self.on_api = api
        self.on_credits = (not api) and bool(codex_api.plan_until())
        cmd = self.command(model, self.turn_images, self.turn_cwd)
        if api:
            # Background memory writing would spend API credits. Memory reads stay on.
            cmd[2:2] = ["-c", "memories.generate_memories=false"]
        await self._spawn(cmd, self.turn_cwd, env, prompt.encode())
        codex_api.note_turn(api)

    async def stream(self, model: "CLIChatModel") -> AsyncGenerator[ChatResponse, None]:
        """The turn's output. A plan usage limit continues the same turn on
        Codex credits when they can pay, and otherwise on the OpenAI API step.
        An API quota refusal holds that step, and ``CLIUnavailableError``
        moves the turn to the next provider. The notes wait for the first
        output, as in ``ClaudeSession.stream``."""
        notes: list[str] = []
        self.shown, self.warnings = False, []
        if self.api_note:
            self.api_note = False
            notes.append(f"↻ Codex: {codex_api.unavailable_message()}. This turn uses the OpenAI API credits.")
        while True:
            turn = self._stream_turn(model)
            try:
                async for chunk in turn:
                    notes += self.warnings
                    self.warnings = []
                    self.shown = True
                    if notes:
                        act = Activity()
                        for note in notes:
                            yield act.line(note)
                        notes = []
                    yield chunk
                return
            except CodexPlanLimit as refused:
                was_credits = self.on_credits
                codex_api.mark_plan_limited(refused.message)
                if not was_credits and await asyncio.to_thread(codex_api.credits_open, fresh=True):
                    notes.append("↻ Codex: the plan limit is full, and Codex credits are available. "
                                 "The turn continues on those credits.")
                    await self._launch(model, CODEX_CREDIT_NOTE + "\n\n" + self.turn_prompt, api=False)
                    self.in_turn = True
                elif not codex_api.api_ready():
                    raise CLIUnavailableError(f"Codex: {refused.message}") from None
                else:
                    notes.append(f"↻ Codex: {codex_api.unavailable_message()}. "
                                 "The turn continues on the OpenAI API credits.")
                    await self._launch(model, CODEX_API_NOTE + "\n\n" + self.turn_prompt, api=True)
                    self.in_turn = True
            except CodexApiRefused as refused:
                until = codex_api.mark_exhausted(refused.message)
                raise CLIUnavailableError(
                    f"Codex: the OpenAI API credits are held until {gmt3.stamp(until, '%H:%M')} "
                    f"(last refusal: {refused.message})") from None
            finally:
                await turn.aclose()

    async def _stream_turn(self, model: "CLIChatModel") -> AsyncGenerator[ChatResponse, None]:
        act = Activity()
        gen = self.generation  # the process that this turn reads
        started = time.monotonic()
        finished = False
        try:
            while True:
                kind, item = await self._next(gen)
                if kind == "call":
                    calls = await self.collect_calls(item, gen)
                    yield act.calls(calls)
                    finished = True
                    return
                if kind == "eof":
                    self.in_turn = False
                    finished = True
                    if self.stop_reason:
                        reason, self.stop_reason = self.stop_reason, ""
                        raise RuntimeError(reason)
                    raise RuntimeError(f"Codex exited ({item}) before the turn ended: "
                                       f"{codex_api.redact(self.stderr_tail[-1500:])}")
                event = item
                etype = event.get("type", "")
                if etype == "thread.started":
                    self.data["native_id"] = event.get("thread_id") or self.data.get("native_id")
                    self.save()
                elif etype in ("item.started", "item.completed"):
                    entry = event.get("item") or {}
                    itype = entry.get("type") or entry.get("item_type")
                    done = etype == "item.completed"
                    if itype not in CODEX_NOT_TOOLS and entry.get("server") != "agentscope":
                        key = str(entry.get("id") or "")
                        if not done:
                            self.files.start(key, entry)
                        else:
                            shown = await self.files.finish(key, entry, model.cwd(), self.turn_wall)
                            if shown:
                                yield act.files(shown)
                    if itype == "agent_message" and done and entry.get("text"):
                        yield act.text(entry["text"], new=True)
                    elif itype == "reasoning" and done and entry.get("text"):
                        yield act.thinking(entry["text"], new=True)
                    elif itype == "command_execution":
                        if not done:
                            yield act.line(f"▸ $ {_short(entry.get('command', ''))}")
                        elif entry.get("exit_code") not in (0, None):
                            yield act.line(f"✗ exit {entry.get('exit_code')}: "
                                           f"{_short(entry.get('aggregated_output', ''), 300)}")
                    elif itype == "file_change" and done:
                        paths = [c.get("path", "") for c in entry.get("changes") or []]
                        yield act.line(f"▸ edit: {_short(', '.join(paths))}")
                    elif itype == "mcp_tool_call" and not done and entry.get("server") != "agentscope":
                        yield act.line(f"▸ {entry.get('server')}.{entry.get('tool')}")
                    elif itype == "web_search" and not done:
                        yield act.line(f"▸ web search: {_short(entry.get('query', ''))}")
                    elif itype == "error":
                        warning = f"✗ {_short(entry.get('message', ''), 300)}"
                        if self.shown:
                            yield act.line(warning)
                        else:
                            self.warnings.append(warning)
                elif etype == "turn.completed":
                    self.in_turn = False
                    finished = True
                    shown = await self.watch_flush(model.cwd())
                    if shown:
                        yield act.files(shown)
                    usage = event.get("usage") or {}
                    yield ChatResponse(content=[], is_last=False, usage=_usage(
                        int(usage.get("input_tokens") or 0), int(usage.get("output_tokens") or 0), started))
                    return
                elif etype in ("turn.failed", "error"):
                    self.in_turn = False
                    finished = True
                    error = event.get("error")
                    message = codex_api.redact(str(error.get("message") if isinstance(error, dict)
                                                   else event.get("message") or error or etype))
                    if self.on_api and codex_api.API_RE.search(message):
                        raise CodexApiRefused(message)
                    if not self.on_api and codex_api.PLAN_RE.search(message):
                        raise CodexPlanLimit(message)
                    if LIMIT_RE.search(message):
                        raise CLIUnavailableError(f"Codex: {message}")
                    raise RuntimeError(f"Codex: {message}")
        finally:
            if not finished:
                await self.interrupt()


class GrokSession(CLISession):
    """One Grok Messages-stream process per turn, resumed by session ID."""

    backend = "grok"

    def environment(self) -> dict:
        # The host MCP entry is inert outside a hub worker. Each process
        # receives only its own socket; the native home and login stay intact.
        return {**os.environ, "AGENTSCOPE_BRIDGE_SOCKET": str(self.bridge.path),
                "AGENTSCOPE_SESSION": self.key}

    def command(self, model: "CLIChatModel", prompt: Path, cwd: str) -> list[str]:
        cred: GrokCredential = model.credential
        cmd = [cred.executable or "grok", "--cwd", cwd, "--prompt-file", str(prompt),
               "--output-format", "streaming-messages-json", "--include-partial-messages",
               "--model", model.model, "--permission-mode", "plan" if model.read_only else cred.permission_mode,
               "--sandbox", "read-only" if model.read_only else cred.sandbox,
               "--allow", "mcp__agentscope__*", "--no-alt-screen"]
        if model.parameters.effort:
            cmd += ["--reasoning-effort", model.parameters.effort]
        # Grok 1.0.70 accepts --add-dir in its parser, but its session API
        # rejects additionalDirectories. Keep one cwd; full access covers other paths.
        if self.data.get("native_id"):
            cmd += ["--resume", self.data["native_id"]]
        return cmd

    async def start_turn(self, model: "CLIChatModel", turn: TurnInput, system: str, starting: bool) -> None:
        await self.stop_process()
        self.files_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        prompt = turn.text or "(continue)"
        if starting:
            prompt = f"<agent-instructions>\n{system}\n</agent-instructions>\n\n{prompt}"
        paths = self.write_images(turn.images)
        if paths:
            prompt += "\n\nAttached images (open each file):\n" + "\n".join(paths)
        path = self.files_dir / "prompt.md"
        path.touch(mode=0o600)
        path.write_text(prompt)
        cwd = model.cwd()
        await self._spawn(self.command(model, path, cwd), cwd, self.environment(), b"")

    async def stream(self, model: "CLIChatModel") -> AsyncGenerator[ChatResponse, None]:
        act = Activity()
        gen = self.generation  # the process that this turn reads
        started = time.monotonic()
        streamed_text: set[str] = set()
        streamed_thinking: set[str] = set()
        current = ""
        text_seen = False
        finished = False
        try:
            while True:
                kind, event = await self._next(gen)
                if kind == "call":
                    yield act.calls(await self.collect_calls(event, gen))
                    finished = True
                    return
                if kind == "eof":
                    if self.stop_reason:
                        self.in_turn = False
                        finished = True
                        reason, self.stop_reason = self.stop_reason, ""
                        raise RuntimeError(reason)
                    message = f"Grok exited ({event}) before the turn ended: {self.stderr_tail[-1500:]}"
                    if LIMIT_RE.search(message):
                        raise CLIUnavailableError(message)
                    raise RuntimeError(message)
                etype = event.get("type")
                shown = await self.watch_claude(event, model.cwd())
                if shown:
                    yield act.files(shown)
                if event.get("parent_tool_use_id"):
                    continue
                if event.get("session_id"):
                    self.data["native_id"] = event["session_id"]
                    self.save()
                if etype == "stream_event":
                    event = event.get("event") or {}
                    etype = event.get("type")
                if etype == "message_start":
                    current = (event.get("message") or {}).get("id", "")
                elif etype == "content_block_start":
                    act.text_id = act.think_id = None
                elif etype == "content_block_delta":
                    delta = event.get("delta") or {}
                    if delta.get("type") == "text_delta" and delta.get("text"):
                        streamed_text.add(current)
                        text_seen = True
                        yield act.text(delta["text"])
                    elif delta.get("type") == "thinking_delta" and delta.get("thinking"):
                        streamed_thinking.add(current)
                        yield act.thinking(delta["thinking"])
                elif etype == "assistant":
                    message = event.get("message") or {}
                    for block in message.get("content") or []:
                        if block.get("type") == "text" and message.get("id", "") not in streamed_text:
                            text_seen = True
                            yield act.text(block.get("text", ""), new=True)
                        elif block.get("type") == "thinking" and message.get("id", "") not in streamed_thinking:
                            yield act.thinking(block.get("thinking", ""), new=True)
                        elif block.get("type") == "tool_use" and not str(block.get("name", "")).startswith("mcp__agentscope__"):
                            yield act.line(_tool_line(block.get("name", "tool"), block.get("input") or {}))
                elif etype in ("result", "error"):
                    self.in_turn = False
                    finished = True
                    if etype == "error" or event.get("is_error") or event.get("subtype") not in (None, "success"):
                        message = str(event.get("result") or event.get("errors") or event.get("error")
                                      or event.get("message") or self.stderr_tail[-1500:] or event.get("subtype"))
                        if LIMIT_RE.search(message):
                            raise CLIUnavailableError(f"Grok: {message}")
                        raise RuntimeError(f"Grok: {message}")
                    shown = await self.watch_flush(model.cwd())
                    if shown:
                        yield act.files(shown)
                    if event.get("result") and not text_seen:
                        yield act.text(str(event["result"]), new=True)
                    usage = event.get("usage") or {}
                    yield ChatResponse(content=[], is_last=False, usage=_usage(
                        int(usage.get("input_tokens") or 0), int(usage.get("output_tokens") or 0), started))
                    return
        finally:
            if not finished:
                await self.interrupt()


AGY_TIERS = ("low", "medium", "high", "xhigh")
AGY_UNTIERED = {"gpt-oss-120b-medium"}
# The four Gemini 4 families, then Gemini 3.8 Flash. Same tier.
# A family with no xhigh card uses high. Claude and GPT-OSS are not steps.
AGY_FAMILIES = (
    "gemini-4-argon",
    "gemini-4-neon",
    "gemini-4-carbon",
    "gemini-4-hydrogen",
)
AGY_LAST_FAMILY = "gemini-3.8-flash"
_agy_until: dict[str, float] = {}


def _agy_reset_seconds(message: str) -> float:
    """The wait in a quota error, or 15 minutes when the text has no wait."""
    match = re.search(r"Resets in (?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?", message)
    if match is None or not any(match.groups()):
        return 15 * 60
    hours, minutes, seconds = (int(part or 0) for part in match.groups())
    return hours * 3600 + minutes * 60 + seconds


def _agy_blocked(name: str) -> bool:
    return _agy_until.get(name, 0) > time.monotonic()


def _agy_block(name: str, message: str) -> None:
    _agy_until[name] = time.monotonic() + _agy_reset_seconds(message)


def _agy_family_tier(model: str) -> tuple[str, str]:
    """The family id and the tier suffix. ``xhigh`` is longer than ``high``."""
    for tier in ("xhigh", "high", "medium", "low"):
        suffix = f"-{tier}"
        if model.endswith(suffix):
            return model[: -len(suffix)], tier
    return model, ""


def _agy_attempt_names(model: str, effort: str) -> list[str]:
    """The selected Gemini 4 model, then Argon, Neon, Carbon and Hydrogen.

    Gemini 3.8 Flash is the step after those four. Claude and GPT-OSS start
    at Argon. A family with no card at this tier is not a step.
    """
    selected, _effort = _agy_model_and_effort(model, effort)
    family, tier = _agy_family_tier(selected)
    selectable = set(AgyChatModel.preferred)
    if family == AGY_LAST_FAMILY:
        seeds = [selected]
    elif family in AGY_FAMILIES:
        tier = tier or "high"
        seeds = [selected]
        for name in AGY_FAMILIES:
            candidate = f"{name}-{tier}"
            if candidate not in selectable and tier == "xhigh":
                candidate = f"{name}-high"
            seeds.append(candidate)
        flash_tier = "high" if tier == "xhigh" else tier
        seeds.append(f"{AGY_LAST_FAMILY}-{flash_tier}")
    else:
        tier = tier if tier in ("low", "medium", "high") else "high"
        seeds = [f"{name}-{tier}" for name in AGY_FAMILIES]
        seeds.append(f"{AGY_LAST_FAMILY}-{tier}")
        selected = seeds[0]
    names: list[str] = []
    for name in seeds:
        resolved, _resolved_effort = _agy_model_and_effort(name, effort)
        if resolved != selected and resolved not in selectable:
            continue
        if resolved not in names:
            names.append(resolved)
    return names


def served_mark(model: Any) -> tuple[str, str]:
    """The model id and the reasoning effort that take this turn.

    Antigravity folds the effort into the model id. The effort is then empty.
    A quota fallback keeps the model that answered.
    """
    effort = getattr(getattr(model, "parameters", None), "effort", "") or ""
    name = str(getattr(model, "_served_model", "") or getattr(model, "model", "") or "")
    if getattr(model, "type", "") == "agy_cli":
        name, effort = _agy_model_and_effort(name, str(effort))
    return name, str(effort or "")


def _agy_model_and_effort(model: str, effort: str) -> tuple[str, str]:
    """Resolve an Antigravity model ID and effort without a tier conflict."""
    parts = model.rsplit("-", 1)
    has_tier = len(parts) == 2 and parts[1] in AGY_TIERS
    if has_tier:
        if effort in AGY_TIERS and model not in AGY_UNTIERED:
            return f"{parts[0]}-{effort}", ""
        return model, ""
    return model, effort


class AgySession(CLISession):
    """One ``agy`` stream-json process per turn, resumed by conversation ID.

    The prompt goes to stdin as one stream-json message, never into argv:
    Linux refuses one argument over 128 KiB (E2BIG), and a new conversation
    sends the full system prompt. agy runs one turn for the message, then
    exits at the end of stdin."""

    backend = "agy"

    def environment(self) -> dict:
        # The host MCP entry is inert outside a hub worker. Each process
        # receives only its own socket; the native config and login stay intact.
        return {**os.environ, "AGENTSCOPE_BRIDGE_SOCKET": str(self.bridge.path),
                "AGENTSCOPE_SESSION": self.key}

    def command(self, model: "CLIChatModel", cwd: str) -> list[str]:
        cred: AgyCredential = model.credential  # type: ignore[assignment]
        resolved_model, effort = _agy_model_and_effort(model.model, getattr(model.parameters, "effort", "") or "")
        self._turn_model = resolved_model
        cmd = [cred.executable or "agy", "--input-format", "stream-json", "--output-format", "stream-json",
               "--disable-slash-commands",
               "--model", resolved_model]
        if effort:
            cmd += ["--effort", effort]
        if model.read_only or cred.permission_mode == "plan":
            cmd += ["--mode", "plan"]
        elif cred.permission_mode == "acceptEdits":
            cmd += ["--mode", "accept-edits"]
        elif cred.permission_mode in ("auto", "dontAsk"):
            cmd += ["--mode", "auto"]
        else:
            cmd += ["--dangerously-skip-permissions"]
        for folder in model.extra_dirs(cwd):
            cmd += ["--add-dir", folder]
        conversation = self._conversation_id(resolved_model)
        if conversation:
            cmd += ["--conversation", conversation]
        return cmd

    def _conversation_id(self, model_name: str) -> str:
        """The conversation for this model. A different model does not resume it."""
        ids = self.data.get("native_ids")
        if isinstance(ids, dict) and ids.get(model_name):
            return str(ids[model_name])
        if self.data.get("native_id") and self.data.get("native_model") in (None, "", model_name):
            return str(self.data["native_id"])
        return ""

    def _remember_conversation(self, conversation_id: str) -> None:
        model_name = getattr(self, "_turn_model", "") or ""
        if model_name:
            ids = dict(self.data.get("native_ids") or {})
            ids[model_name] = str(conversation_id)
            self.data["native_ids"] = ids
            self.data["native_model"] = model_name
        self.data["native_id"] = str(conversation_id)
        self.save()

    @staticmethod
    def stream_input(prompt: str) -> bytes:
        """The stdin of one turn: one agy 1.5.2 stream-json ``user`` message
        (only ``text`` blocks are supported) on one line."""
        message = {"event": "user", "message": {"content": [{"type": "text", "text": prompt}]}}
        return (json.dumps(message) + "\n").encode()

    async def start_turn(self, model: "CLIChatModel", turn: TurnInput, system: str, starting: bool) -> None:
        await self.stop_process()
        prompt = turn.text or "(continue)"
        if starting:
            prompt = f"<agent-instructions>\n{system}\n</agent-instructions>\n\n{prompt}"
        paths = self.write_images(turn.images)
        if paths:
            prompt += "\n\nAttached images (open each file):\n" + "\n".join(paths)
        cwd = model.cwd()
        await self._spawn(self.command(model, cwd), cwd, self.environment(), self.stream_input(prompt))

    async def stream(self, model: "CLIChatModel") -> AsyncGenerator[ChatResponse, None]:
        act = Activity()
        gen = self.generation  # the process that this turn reads
        started = time.monotonic()
        text_seen = False
        finished = False
        try:
            while True:
                kind, event = await self._next(gen)
                if kind == "call":
                    yield act.calls(await self.collect_calls(event, gen))
                    finished = True
                    return
                if kind == "eof":
                    if self.stop_reason:
                        self.in_turn = False
                        finished = True
                        reason, self.stop_reason = self.stop_reason, ""
                        raise RuntimeError(reason)
                    message = f"Antigravity exited ({event}) before the turn ended: {self.stderr_tail[-1500:]}"
                    if LIMIT_RE.search(message):
                        raise CLIUnavailableError(message)
                    raise RuntimeError(message)
                kind_name = event.get("event")
                if kind_name == "init":
                    if event.get("conversation_id"):
                        self._remember_conversation(str(event["conversation_id"]))
                elif kind_name == "step_update":
                    step = event.get("step_update") or {}
                    if step.get("conversation_id") and not self._conversation_id(getattr(self, "_turn_model", "") or ""):
                        self._remember_conversation(str(step["conversation_id"]))
                    stype = step.get("step_type")
                    done = step.get("state") == "DONE"
                    if stype == "agent_response":
                        if step.get("thinking_delta"):
                            yield act.thinking(str(step["thinking_delta"]))
                        elif done and step.get("thinking"):
                            yield act.thinking(str(step["thinking"]), new=True)
                        if step.get("text_delta"):
                            text_seen = True
                            yield act.text(str(step["text_delta"]))
                    elif stype == "tool":
                        info = step.get("tool_info") or {}
                        name = str(step.get("tool_name") or info.get("name") or "tool")
                        params = info.get("parameters") or {}
                        native = not name.startswith(("mcp__agentscope__", "mcp_agentscope_")) and not (
                            name == "call_mcp_tool" and isinstance(params, dict)
                            and params.get("ServerName") == "agentscope"
                        )
                        key = str(step.get("step_id") or step.get("id") or step.get("tool_call_id")
                                  or step.get("step_index") or "")
                        if native and not done:
                            self.files.start(key, step)
                            yield act.line(_tool_line(name, params if isinstance(params, dict) else {}))
                        elif native:
                            shown = await self.files.finish(key, step, model.cwd(), self.turn_wall)
                            if shown:
                                yield act.files(shown)
                elif kind_name == "result":
                    self.in_turn = False
                    finished = True
                    result = event.get("result") or {}
                    if result.get("conversation_id"):
                        self._remember_conversation(str(result["conversation_id"]))
                    status = str(result.get("status") or "")
                    if status and status != "SUCCESS":
                        message = str(result.get("error") or result.get("response")
                                      or self.stderr_tail[-1500:] or status)
                        if LIMIT_RE.search(message):
                            raise CLIUnavailableError(f"Antigravity: {message}")
                        raise RuntimeError(f"Antigravity: {message}")
                    shown = await self.watch_flush(model.cwd())
                    if shown:
                        yield act.files(shown)
                    if result.get("response") and not text_seen:
                        yield act.text(str(result["response"]), new=True)
                    usage = result.get("usage") or {}
                    tokens_in = int(usage.get("input_tokens") or 0) + int(usage.get("cache_read_tokens") or 0)
                    yield ChatResponse(content=[], is_last=False, usage=_usage(
                        tokens_in, int(usage.get("output_tokens") or 0), started))
                    return
        finally:
            if not finished:
                await self.interrupt()


# ---------------------------------------------------------------------------
# Session registry
# ---------------------------------------------------------------------------
SESSION_CLASSES: tuple[Type[CLISession], ...] = (ClaudeSession, CodexSession, GrokSession, AgySession)


class Registry:
    def __init__(self) -> None:
        self.sessions: dict[str, CLISession] = {}
        self.runs = session_policy.RunQueue()
        self.reaper: asyncio.Task | None = None
        self.resume_starter = None  # async (key, prompt) -> None, set by the service
        self.resume_tasks: set[asyncio.Task] = set()

    def get(self, key: str, cls: Type[CLISession]) -> CLISession:
        full = f"{cls.backend}:{key}"
        session = self.sessions.get(full)
        if session is None:
            session = self.sessions[full] = cls(key)
        if self.reaper is None or self.reaper.done():
            self.reaper = asyncio.create_task(self._reap())
        return session

    def running_ids(self) -> set[str]:
        ids = set()
        for session in self.sessions.values():
            if session.alive() and session.in_turn:
                sid = session.key.split(":", 1)[0]
                if sid:
                    ids.add(sid)
        return ids

    async def make_room(self, keep: CLISession | None = None) -> None:
        """Stop a run that is 14 hours old, then stop idle processes over the cap.

        An idle process older than 20 minutes also stops. A turn that is
        still working stops only when it has run for 14 hours.
        """
        now = time.time()
        mono = time.monotonic()
        for session in list(self.sessions.values()):
            if session._stop_failed:
                if (not session.lock.locked() and not session._stop_lock.locked()
                        and session.proc is not None and session.proc.returncode is not None
                        and not session._stop_targets(session.proc)):
                    await session.interrupt()
                continue
            if not session.alive() or not session_policy.too_old(session.proc_started, now):
                continue
            # A task that is still at work leaves a note, then waits in order.
            # An idle process stops. It does not take a new place in the queue.
            prompt = ""
            working = session.in_turn or session.lock.locked()
            if working and not session.resume_queued:
                session.resume_queued = True
                path = session.write_resume(now)
                prompt = session_policy.resume_prompt(str(path))
            session.stop_reason = session_policy.AGED_RESUME if working or session.resume_queued else session_policy.AGED
            if session.in_turn or session.lock.locked():
                await session.interrupt()
            else:
                await session.stop_process()
            if prompt:
                self.schedule_resume(session.key, prompt)
        idle = [s for s in self.sessions.values()
                if (s is not keep and s.alive() and not s._stop_failed
                    and not s.lock.locked() and not s.pending and not s.in_turn)]
        idle.sort(key=lambda s: s.last_used)
        live = sum(1 for s in self.sessions.values() if s.alive())
        for session in idle:
            if mono - session.last_used > IDLE_SECONDS or live > session_policy.MAX_RUNNING:
                await session.stop_process()
                live -= 1

    async def interrupt_cli(self, session_id: str, wait: float = 5.0) -> list[str]:
        """``POST /api/sessions/<id>/interrupt`` cancels only an AgentScope
        reply that runs. A CLI that still works or waits on AgentScope tools
        while no reply runs (an ended or skipped turn) did not stop
        (2026-12-03). Give a running reply ``wait`` seconds to stop its own
        CLI, then stop each live CLI of the session that is still busy.
        Returns the stopped session keys."""
        mine = [s for s in self.sessions.values() if s.key.split(":", 1)[0] == session_id]
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline and any(s.busy() and s.lock.locked() for s in mine):
            await asyncio.sleep(0.1)
        stopped = []
        for session in mine:
            if session.busy():
                LOG.warning("session %s: interrupt stops the CLI that still runs", session.key)
                await session.interrupt()
                stopped.append(f"{session.backend}:{session.key}")
        return stopped

    def schedule_resume(self, key: str, prompt: str) -> None:
        """Put the stopped task on the queue. The starter runs after this returns."""
        starter = self.resume_starter
        if starter is None:
            return
        task = asyncio.create_task(self._resume(starter, key, prompt))
        self.resume_tasks.add(task)
        task.add_done_callback(self.resume_tasks.discard)

    async def _resume(self, starter, key: str, prompt: str) -> None:
        for _ in range(5):
            try:
                await starter(key, prompt)
                return
            except Exception:
                LOG.warning("resume queue failed for %s", key, exc_info=True)
                await asyncio.sleep(1)
        session = next((item for item in self.sessions.values() if item.key == key), None)
        if session is not None:
            session.resume_queued = False

    async def _reap(self) -> None:
        while True:
            await asyncio.sleep(60)
            await self.make_room()

    async def close(self) -> None:
        for session in self.sessions.values():
            await session.close()


REGISTRY = Registry()


# ---------------------------------------------------------------------------
# Chat models
# ---------------------------------------------------------------------------
class CLIChatModel(ChatModelBase):
    """Base class of the CLI-backed chat models."""

    session_cls: ClassVar[Type[CLISession]] = CLISession

    class Parameters(BaseModel):
        workdir: str = Field(
            default="",
            description="The directory the CLI runs in. Empty: the agent's AgentScope workspace.",
            title="Working directory",
        )
        effort: Literal["", "low", "medium", "high", "xhigh", "max"] = Field(
            default="", description="Reasoning effort. Empty: the CLI default.", title="Effort")
        add_dirs: list[str] = Field(default_factory=list, title="Extra directories",
                                    description="More directories the CLI may read and write.")

    def __init__(self, credential: CredentialBase, model: str = "", parameters: BaseModel | None = None,
                 stream: bool = True, max_retries: int = 0, retry_delay: float = 1.0,
                 context_size: int = CLI_CONTEXT, formatter: Any = None) -> None:
        super().__init__(credential=credential, model=model, parameters=parameters or self.Parameters(),
                         stream=True, max_retries=max_retries, retry_delay=retry_delay,
                         context_size=context_size)
        self.formatter = formatter or AnthropicChatFormatter()
        self.binding: dict[str, str] = {}

    # The web UI opens a new chat on the first card, so the default goes first.
    preferred: ClassVar[tuple[str, ...]] = ()

    @classmethod
    def list_models(cls, custom_yaml_dir: str | None = None) -> list:
        cards = super().list_models(custom_yaml_dir or str(MODELS_DIR / cls.type))
        rank = {name: index for index, name in enumerate(cls.preferred)}
        return sorted(cards, key=lambda card: (rank.get(card.name, len(rank)), card.name))

    def bind(self, *, session_id: str, agent_name: str, workspace_dir: str = "",
             directories: list[str] | None = None, read_only: bool = False, home: str = "") -> None:
        """Called by ``CLIAgent``: ties this model to one AgentScope session.

        ``directories`` are the session's extra working directories (the web
        UI sets them); the first one is the CLI's working directory when the
        model has no ``workdir``. ``home`` is the agent's own project folder
        (its prompt names it), used when the session names no directory.
        ``read_only`` is a lower-level adapter option. The hub always binds
        it as false under the owner's full-access policy."""
        self.binding = {"session_id": session_id, "agent": agent_name, "workspace": workspace_dir,
                        "directories": list(directories or []), "read_only": read_only, "home": home}

    def cwd(self) -> str:
        path = (getattr(self.parameters, "workdir", "") or next(iter(self.binding.get("directories") or []), "")
                or self.binding.get("home") or self.binding.get("workspace") or os.getcwd())
        path = os.path.expanduser(path)
        os.makedirs(path, exist_ok=True)
        return path

    def extra_dirs(self, cwd: str) -> list[str]:
        dirs = [os.path.expanduser(d) for d in getattr(self.parameters, "add_dirs", []) or []]
        dirs += [os.path.expanduser(d) for d in self.binding.get("directories") or []]
        workspace = self.binding.get("workspace")
        if workspace:
            dirs.append(workspace)
        here = os.path.abspath(cwd)
        return [d for d in dict.fromkeys(dirs) if os.path.isdir(d) and os.path.abspath(d) != here]

    @property
    def read_only(self) -> bool:
        return bool(self.binding.get("read_only"))

    def session_key(self, messages: list[Msg]) -> str:
        if self.binding.get("session_id"):
            return f"{self.binding['session_id']}:{self.binding.get('agent', '')}"
        system = "\n".join(m.get_text_content() or "" for m in messages if m.role == "system")
        match = re.search(r"session \(id=([^)]+)\)", system)
        if match:
            return match.group(1)
        first = next((m.id for m in messages if m.role == "user"), "none")
        return hashlib.sha256((system + first).encode()).hexdigest()[:24]

    async def _call_api(self, model: str, messages: list[Msg], tools: list[dict] | None = None,
                        tool_choice: Any = None, **kwargs: Any) -> AsyncGenerator[ChatResponse, None]:
        session = REGISTRY.get(self.session_key(messages), self.session_cls)
        await session.lock.acquire()
        session.last_used = time.monotonic()
        # A refused turn must not keep the input. The next CLI still needs it.
        seen_before = list(session.data.get("seen") or [])
        system_before = session.data.get("system_hash")
        stream = None
        try:
            stream = await session.call(self, messages, tools, tool_choice)
            # Wait for the first chunk here. A usage limit then raises from
            # the model call, and the provider chain can switch CLIs.
            first = await stream.__anext__()
        except StopAsyncIteration:
            first = None
        except CLIUnavailableError:
            restore_unseen(session, seen_before, system_before)
            try:
                if stream is not None:
                    await stream.aclose()
                # The refused CLI can still be in its turn. Stop that run
                # before the chain starts this same turn on the next account.
                await session.interrupt()
            finally:
                if session.lock.locked():
                    session.lock.release()
            raise
        except BaseException:
            try:
                if stream is not None:
                    await stream.aclose()
            finally:
                session.lock.release()
            raise

        async def chunks() -> AsyncGenerator[ChatResponse, None]:
            try:
                if first is not None:
                    yield first
                    async for chunk in stream:
                        yield chunk
            finally:
                try:
                    await stream.aclose()
                finally:
                    session.last_used = time.monotonic()
                    session.lock.release()

        return chunks()


class ClaudeCodeChatModel(CLIChatModel):
    """Every turn runs in the Claude Code CLI."""

    type: Literal["claude_code_cli"] = "claude_code_cli"
    session_cls = ClaudeSession
    preferred = ("claude-opus-5-5", "claude-fable-5-2", "claude-sonnet-5-5", "claude-haiku-5-5")


class CodexChatModel(CLIChatModel):
    """Every turn runs in the Codex CLI."""

    type: Literal["codex_cli"] = "codex_cli"
    session_cls = CodexSession
    preferred = ("gpt-6.2-astra", "gpt-6.2-sol", "gpt-6-astra", "gpt-6.1-sol", "gpt-6-sol", "gpt-6-luna")


class GrokChatModel(CLIChatModel):
    """Every turn runs in the Grok CLI."""

    type: Literal["grok_cli"] = "grok_cli"
    session_cls = GrokSession
    preferred = ("grok-4.7", "grok-4.7-build-fast", "grok-4.6", "grok-4.5")

    class Parameters(CLIChatModel.Parameters):
        add_dirs: list[str] = Field(default_factory=list, max_length=0,
                                    description="Grok supports one working directory per session.")
        effort: Literal["", "low", "medium", "high", "xhigh"] = Field(
            default="", description="Reasoning effort. Empty: the Grok default.", title="Effort")


class AgyChatModel(CLIChatModel):
    """Every turn runs in the Antigravity CLI."""

    type: Literal["agy_cli"] = "agy_cli"
    session_cls = AgySession
    preferred = (
        "gemini-4-argon-high",
        "gemini-4-argon-medium",
        "gemini-4-argon-low",
        "gemini-4-neon-high",
        "gemini-4-neon-xhigh",
        "gemini-4-neon-medium",
        "gemini-4-neon-low",
        "gemini-4-carbon-high",
        "gemini-4-carbon-medium",
        "gemini-4-carbon-low",
        "gemini-4-hydrogen-high",
        "gemini-4-hydrogen-xhigh",
        "gemini-4-hydrogen-medium",
        "gemini-4-hydrogen-low",
        "gemini-3.8-flash-high",
        "gemini-3.8-flash-medium",
        "gemini-3.8-flash-low",
    )

    @classmethod
    def list_models(cls, custom_yaml_dir: str | None = None) -> list:
        """Argon, Neon, Carbon and Hydrogen, then Gemini 3.8 Flash."""
        cards = super().list_models(custom_yaml_dir)
        allowed = set(cls.preferred)
        return [card for card in cards if card.name in allowed]

    class Parameters(CLIChatModel.Parameters):
        effort: Literal["", "low", "medium", "high"] = Field(
            default="", description="Reasoning effort. Empty: the model's tier.", title="Effort")

    async def _call_api(self, model: str, messages: list[Msg], tools: list[dict] | None = None,
                        tool_choice: Any = None, **kwargs: Any) -> AsyncGenerator[ChatResponse, None]:
        """The selected Gemini 4 model, then Argon, Neon, Carbon and Hydrogen.

        Gemini 3.8 Flash is the step after those four. A quota refusal stays
        on this CLI. Claude and GPT-OSS are not automatic steps.
        Any other error stops.
        """
        effort = getattr(self.parameters, "effort", "") or ""
        names = [name for name in _agy_attempt_names(self.model, effort) if not _agy_blocked(name)]
        if not names:
            names = _agy_attempt_names(self.model, effort)[:1] or [self.model]
        last: CLIUnavailableError | None = None
        original = self.model
        self._served_model = ""
        try:
            for name in names:
                self.model = name
                try:
                    stream = await super()._call_api(model, messages, tools, tool_choice, **kwargs)
                except CLIUnavailableError as exc:
                    last = exc
                    if LIMIT_RE.search(str(exc)):
                        resolved, _resolved_effort = _agy_model_and_effort(name, effort)
                        _agy_block(resolved, str(exc))
                        continue
                    raise
                self._served_model = name

                async def accepted(stream=stream, name=name) -> AsyncGenerator[ChatResponse, None]:
                    if name != original:
                        yield Activity().line(f"Antigravity continues this turn on {name}.")
                    async for chunk in stream:
                        yield chunk

                return accepted()
            if last is not None:
                raise last
            raise RuntimeError("No Antigravity model accepted the turn.")
        finally:
            self.model = original


def restore_unseen(session: CLISession, seen_before: list, system_before: str | None) -> None:
    """Put a refused turn's input back. The next CLI still has to read it."""
    session.data["seen"] = list(seen_before)
    if system_before is None:
        session.data.pop("system_hash", None)
    else:
        session.data["system_hash"] = system_before
    session.save()


# Same-provider Claude accounts stay inside ClaudeCodeChatModel. This order
# is the next step, after that walk, until every CLI has refused the turn.
PROVIDER_CHAIN = (
    ("claude_code_cli", ClaudeCodeCredential, ClaudeCodeChatModel, "claude-opus-5-5"),
    ("codex_cli", CodexCredential, CodexChatModel, "gpt-6.2-astra"),
    ("grok_cli", GrokCredential, GrokChatModel, "grok-4.7"),
    ("agy_cli", AgyCredential, AgyChatModel, "gemini-4-argon-high"),
)
PROVIDER_LABELS = {
    "claude_code_cli": "Claude Code",
    "codex_cli": "Codex",
    "grok_cli": "Grok",
    "agy_cli": "Antigravity",
}


def provider_label(model: Any) -> str:
    return PROVIDER_LABELS.get(getattr(model, "type", ""), getattr(model, "model", "") or "the model")


def _alternate(kind: str, cred_cls: Type, model_cls: Type, name: str, primary: CLIChatModel) -> CLIChatModel:
    """One automatic CLI. It keeps the primary folder and a valid effort."""
    raw: dict[str, Any] = {}
    workdir = getattr(primary.parameters, "workdir", "") or ""
    if workdir:
        raw["workdir"] = workdir
    effort = getattr(primary.parameters, "effort", "") or ""
    choices = set(getattr(model_cls.Parameters.model_fields["effort"].annotation, "__args__", ()))
    if effort in choices:
        raw["effort"] = effort
    # Grok accepts one working directory. Its add_dirs field rejects entries.
    if kind != "grok_cli":
        folders = list(getattr(primary.parameters, "add_dirs", []) or [])
        if folders:
            raw["add_dirs"] = folders
    model = model_cls(credential=cred_cls(), model=name, parameters=model_cls.Parameters(**raw))
    credential = model.credential
    if hasattr(credential, "permission_mode"):
        credential.permission_mode = "bypassPermissions"
    if hasattr(credential, "sandbox"):
        credential.sandbox = "danger-full-access" if kind == "codex_cli" else "off"
    binding = primary.binding or {}
    model.bind(session_id=binding.get("session_id", ""), agent_name=binding.get("agent", ""),
               workspace_dir=binding.get("workspace", ""), directories=list(binding.get("directories") or []),
               read_only=bool(binding.get("read_only")), home=binding.get("home", "") or "")
    return model


def provider_chain(primary: Any, explicit: Any = None) -> list:
    """The primary, its configured fallback, then every other CLI.

    A Claude model is one entry. Its account list runs before this chain
    moves to Codex, Grok or Antigravity."""
    chain = [primary]
    seen: set[str] = set()
    if isinstance(primary, CLIChatModel):
        seen.add(primary.type)
    if explicit is not None and explicit is not primary:
        chain.append(explicit)
        if isinstance(explicit, CLIChatModel):
            seen.add(explicit.type)
    if isinstance(primary, CLIChatModel):
        for kind, cred_cls, model_cls, name in PROVIDER_CHAIN:
            if kind in seen:
                continue
            chain.append(_alternate(kind, cred_cls, model_cls, name, primary))
            seen.add(kind)
    return chain


def continue_note(failed: list[str], nxt: Any) -> str:
    dest = provider_label(nxt)
    model = getattr(nxt, "model", "") or ""
    where = f" ({model})" if model else ""
    return f"↻ {', '.join(failed)} cannot take this turn. The turn continues on {dest}{where}."


async def with_note(stream: Any, note: str) -> AsyncGenerator[ChatResponse, None]:
    """Put the provider change in the thinking line, then the CLI output."""
    yield Activity().line(note)
    if hasattr(stream, "__aiter__"):
        async for chunk in stream:
            yield chunk
    else:
        yield stream
