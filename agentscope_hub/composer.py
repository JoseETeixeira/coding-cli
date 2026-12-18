"""Send now (steer) and the message queue of the chat composer.

Owner direction, 2026-11-03: the owner can send a message while a reply runs,
and can queue messages for later turns (docs/prd/agentscope-chat-steer-queue.md).

Steer: ``POST /api/sessions/{id}/steer?agent_id=...``
    A busy session gets the content in its inbox as a ``HintBlock`` with the
    source label ``owner``. ``InboxMiddleware`` gives it to the running reply
    at the next reasoning step; a CLI worker sees it at its next AgentScope
    tool call or at the end of its CLI turn. An idle session gets a normal
    user turn (a ``message`` run trigger). The channel gateway uses the same
    two paths (``agentscope/app/channel/_gateway.py``). If the session has an
    open ``AskUser`` question (``questions.py``), the text answers it instead.

Queue: ``GET|POST /api/sessions/{id}/queue``,
``PATCH|DELETE /api/sessions/{id}/queue/{item_id}``
    The items stay in order in ``message-queue.json``, so a hub restart keeps
    them. The dispatcher starts the first item when the session status is
    ``idle``, through the public chat route, and starts the next item only
    after that turn started and the session is ``idle`` again.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import time
import uuid
from pathlib import Path
from typing import Annotated, Any

import httpx
from fastapi import Depends, FastAPI, HTTPException, Query
from pydantic import BaseModel, Field, TypeAdapter, ValidationError

from agentscope.app._bus_ops import deliver_to_inbox, enqueue_run_trigger
from agentscope.app._service import SessionService
from agentscope.app.deps import get_current_user_id, get_message_bus, get_session_service, get_storage
from agentscope.app.message_bus import MessageBus, MessageBusKeys
from agentscope.app.storage import StorageBase
from agentscope.message import DataBlock, HintBlock, TextBlock, UserMsg

from . import questions
from .cli_models import OWNER_LABEL

LOG = logging.getLogger("agentscope_hub.composer")

POLL_SECONDS = 1.0
# After a dispatch, wait this long for the turn to take the session before
# the next item may go (a turn that ends at once never shows as running).
START_GRACE_SECONDS = 15.0

_BLOCKS = TypeAdapter(list[Annotated[TextBlock | DataBlock, Field(discriminator="type")]])


class Composed(BaseModel):
    """The content of one composer message: the blocks that the web UI builds."""

    content: list[dict[str, Any]]
    name: str = "owner"


def parse_blocks(content: list[dict[str, Any]]) -> list[TextBlock | DataBlock]:
    try:
        blocks = _BLOCKS.validate_python(content)
    except ValidationError as exc:
        raise HTTPException(422, f"invalid content: {exc.errors()[:3]}") from None
    if not any((isinstance(b, TextBlock) and b.text.strip()) or isinstance(b, DataBlock) for b in blocks):
        raise HTTPException(422, "the message is empty")
    return blocks


def steer_hint(blocks: list[TextBlock | DataBlock], name: str) -> HintBlock:
    hint: str | list[TextBlock | DataBlock]
    hint = blocks[0].text if len(blocks) == 1 and isinstance(blocks[0], TextBlock) else blocks
    return HintBlock(hint=hint, source=json.dumps({"label": OWNER_LABEL, "sublabel": name}))


# ---------------------------------------------------------------------------
# Queue store
# ---------------------------------------------------------------------------
class QueueStore:
    """Queued composer messages, in order, for each session. One JSON file."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.lock = asyncio.Lock()
        self.data: dict[str, dict] = {}
        with contextlib.suppress(OSError, ValueError):
            loaded = json.loads(path.read_text())
            if isinstance(loaded.get("sessions"), dict):
                self.data = loaded["sessions"]

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as handle:
            json.dump({"sessions": {k: v for k, v in self.data.items() if v["items"]}}, handle, indent=1)
        tmp.replace(self.path)

    def items(self, session_id: str, user_id: str) -> list[dict]:
        entry = self.data.get(session_id)
        if entry is None or entry["user_id"] != user_id:
            return []
        return entry["items"]

    async def add(self, session_id: str, agent_id: str, user_id: str, name: str, content: list[dict],
                  *, front: bool = False) -> dict:
        item = {"id": uuid.uuid4().hex, "name": name, "content": content,
                "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "error": None}
        async with self.lock:
            entry = self.data.setdefault(session_id, {"agent_id": agent_id, "user_id": user_id, "items": []})
            if front:
                entry["items"].insert(0, item)
            else:
                entry["items"].append(item)
            self.save()
        return item

    async def edit(self, session_id: str, user_id: str, item_id: str, content: list[dict]) -> dict:
        async with self.lock:
            for item in self.items(session_id, user_id):
                if item["id"] == item_id:
                    item["content"], item["error"] = content, None
                    self.save()
                    return item
        raise KeyError(item_id)

    async def remove(self, session_id: str, user_id: str | None, item_id: str) -> bool:
        async with self.lock:
            entry = self.data.get(session_id)
            if entry is None or (user_id is not None and entry["user_id"] != user_id):
                return False
            kept = [item for item in entry["items"] if item["id"] != item_id]
            if len(kept) == len(entry["items"]):
                return False
            entry["items"] = kept
            self.save()
            return True

    async def take(self, session_id: str, item_id: str) -> dict | None:
        """Remove an item that the dispatcher is about to start."""
        async with self.lock:
            entry = self.data.get(session_id)
            for index, item in enumerate(entry["items"] if entry else []):
                if item["id"] == item_id:
                    del entry["items"][index]
                    self.save()
                    return item
        return None

    async def put_back(self, session_id: str, agent_id: str, user_id: str, item: dict) -> None:
        """Return an item that did not start to the head of its queue."""
        async with self.lock:
            entry = self.data.setdefault(session_id, {"agent_id": agent_id, "user_id": user_id, "items": []})
            entry["items"].insert(0, item)
            self.save()

    async def drop(self, session_id: str) -> None:
        async with self.lock:
            if self.data.pop(session_id, None) is not None:
                self.save()

    def pending(self) -> list[tuple[str, dict]]:
        return [(sid, entry) for sid, entry in self.data.items() if entry["items"]]


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------
def add_routes(api: FastAPI, store: QueueStore) -> None:
    """Add the steer and queue routes to the AgentScope API app."""

    async def owned(storage: StorageBase, user_id: str, agent_id: str, session_id: str) -> None:
        if await storage.get_session(user_id, agent_id, session_id) is None:
            raise HTTPException(404, f"Session '{session_id}' not found.")

    @api.post("/sessions/{session_id}/steer", tags=["composer"])
    async def steer(session_id: str, body: Composed, agent_id: str = Query(),
                    user_id: str = Depends(get_current_user_id),
                    storage: StorageBase = Depends(get_storage),
                    sessions: SessionService = Depends(get_session_service),
                    bus: MessageBus = Depends(get_message_bus)) -> dict:
        await owned(storage, user_id, agent_id, session_id)
        blocks = parse_blocks(body.content)
        # An open AskUser question of this session waits for the owner: the
        # message is the answer (questions.py). The first answer wins.
        question = questions.BOOK.open_for_session(session_id)
        text = "\n".join(b.text for b in blocks if isinstance(b, TextBlock)).strip()
        if question is not None and text:
            if questions.BOOK.answer(question.tag, text, "web UI chat") == "answered":
                return {"status": "steered", "answered": question.tag}
        # Only an idle session can take a new user turn. A running session, or
        # one parked on a permission or an external result, gets the message
        # in its inbox; a parked agent drains it when it resumes.
        status = await sessions.get_session_status(user_id, agent_id, session_id)
        if status != "idle":
            hint = steer_hint(blocks, body.name)
            # If the run ends before its next drain, deliver_to_inbox (or the
            # run's own end-of-turn check) starts a turn for it.
            await deliver_to_inbox(bus, user_id=user_id, session_id=session_id, agent_id=agent_id,
                                   payload=hint.model_dump(mode="json"))
            return {"status": "steered", "block_id": hint.id}
        await enqueue_run_trigger(bus, user_id=user_id, session_id=session_id, agent_id=agent_id,
                                  kind=MessageBusKeys.WAKEUP_KIND_MESSAGE,
                                  inputs=UserMsg(name=body.name, content=blocks))
        return {"status": "started"}

    @api.get("/sessions/{session_id}/queue", tags=["composer"])
    async def queue_list(session_id: str, agent_id: str = Query(),
                         user_id: str = Depends(get_current_user_id)) -> dict:
        return {"items": store.items(session_id, user_id)}

    @api.post("/sessions/{session_id}/queue", tags=["composer"])
    async def queue_add(session_id: str, body: Composed, agent_id: str = Query(),
                        user_id: str = Depends(get_current_user_id),
                        storage: StorageBase = Depends(get_storage)) -> dict:
        await owned(storage, user_id, agent_id, session_id)
        blocks = parse_blocks(body.content)
        item = await store.add(session_id, agent_id, user_id, body.name,
                               [b.model_dump(mode="json") for b in blocks])
        return {"item": item, "items": store.items(session_id, user_id)}

    @api.patch("/sessions/{session_id}/queue/{item_id}", tags=["composer"])
    async def queue_edit(session_id: str, item_id: str, body: Composed, agent_id: str = Query(),
                         user_id: str = Depends(get_current_user_id)) -> dict:
        blocks = parse_blocks(body.content)
        try:
            item = await store.edit(session_id, user_id, item_id, [b.model_dump(mode="json") for b in blocks])
        except KeyError:
            raise HTTPException(404, "The queued message has already started or was removed.") from None
        return {"item": item, "items": store.items(session_id, user_id)}

    @api.delete("/sessions/{session_id}/queue/{item_id}", tags=["composer"])
    async def queue_remove(session_id: str, item_id: str, agent_id: str = Query(),
                           user_id: str = Depends(get_current_user_id)) -> dict:
        if not await store.remove(session_id, user_id, item_id):
            raise HTTPException(404, "The queued message has already started or was removed.")
        return {"items": store.items(session_id, user_id)}


# ---------------------------------------------------------------------------
# Dispatcher
# ---------------------------------------------------------------------------
class Dispatcher:
    """Starts queued messages one at a time, in order, through public routes."""

    def __init__(self, store: QueueStore, client: httpx.AsyncClient) -> None:
        self.store = store
        self.client = client
        # session id -> (monotonic time of the dispatch, the turn was seen running)
        self.inflight: dict[str, tuple[float, bool]] = {}

    async def status(self, session_id: str, entry: dict) -> str:
        response = await self.client.get(f"/sessions/{session_id}/status", params={"agent_id": entry["agent_id"]},
                                         headers={"X-User-ID": entry["user_id"]})
        if response.status_code == 404:
            return "missing"
        response.raise_for_status()
        return str(response.json().get("status", ""))

    async def tick(self) -> None:
        # During a coordinated restart, admit resumed turns before queued new messages.
        if self.store.path.with_name("resume-dispatch.hold").is_file():
            return
        for session_id, entry in self.store.pending():
            try:
                await self.step(session_id, entry)
            except (httpx.HTTPError, ValueError) as exc:
                LOG.warning("queue %s: %s", session_id, type(exc).__name__)

    async def step(self, session_id: str, entry: dict) -> None:
        status = await self.status(session_id, entry)
        if status == "missing":
            LOG.warning("queue %s: the session no longer exists; its queue is dropped", session_id)
            await self.store.drop(session_id)
            return
        if session_id in self.inflight:
            sent, seen = self.inflight[session_id]
            if status != "idle":
                self.inflight[session_id] = (sent, True)
                return
            if not seen and time.monotonic() - sent < START_GRACE_SECONDS:
                return
            del self.inflight[session_id]
        if status != "idle":
            return
        head = entry["items"][0]
        if head.get("error"):
            return  # the owner edits or removes it first
        # Take the item off the queue before the start: a remove from the owner
        # during the start then reports that it has started, which is true.
        item = await self.store.take(session_id, head["id"])
        if item is None:
            return
        agent_id, user_id = entry["agent_id"], entry["user_id"]
        # The queue item id becomes the message id, so the web UI shows it once.
        message = {"id": item["id"], "name": item["name"], "role": "user", "content": item["content"]}
        try:
            response = await self.client.post("/chat/", headers={"X-User-ID": user_id},
                                              json={"agent_id": agent_id, "session_id": session_id,
                                                    "input": message})
        except httpx.HTTPError:
            await self.store.put_back(session_id, agent_id, user_id, item)
            raise
        if response.status_code in (409, 429):
            # 409: a turn started first. 429: try again later.
            await self.store.put_back(session_id, agent_id, user_id, item)
            return
        if response.status_code >= 400:
            await self.store.put_back(session_id, agent_id, user_id,
                                      {**item, "error": f"HTTP {response.status_code}: {response.text[:300]}"})
            return
        self.inflight[session_id] = (time.monotonic(), False)

    async def run(self) -> None:
        while True:
            await asyncio.sleep(POLL_SECONDS)
            await self.tick()


async def dispatch_loop(store: QueueStore, api_url: str) -> None:
    async with httpx.AsyncClient(base_url=api_url, timeout=30) as client:
        await Dispatcher(store, client).run()
