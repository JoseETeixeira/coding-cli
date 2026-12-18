"""Send now (steer), the queue routes, the queue store and the queue dispatcher."""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path

import httpx
from fastapi import FastAPI

from agentscope.app.deps import get_current_user_id, get_message_bus, get_session_service, get_storage
from agentscope.app.message_bus import InMemoryMessageBus, MessageBusKeys
from agentscope.message import HintBlock

from agentscope_hub import composer


def text(value):
    return [{"type": "text", "text": value}]


class FakeStorage:
    def __init__(self, sessions):
        self.sessions = sessions

    async def get_session(self, user_id, agent_id, session_id):
        return object() if (user_id, agent_id, session_id) in self.sessions else None


class FakeSessions:
    def __init__(self):
        self.status = "running"

    async def get_session_status(self, user_id, agent_id, session_id):
        return self.status


class RouteTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="as-composer-")
        self.addCleanup(self.temp.cleanup)
        self.bus = InMemoryMessageBus()
        self.store = composer.QueueStore(Path(self.temp.name) / "queue.json")
        app = FastAPI()
        composer.add_routes(app, self.store)
        app.dependency_overrides[get_current_user_id] = lambda: "owner"
        app.dependency_overrides[get_storage] = lambda: FakeStorage({("owner", "agent", "s1")})
        app.dependency_overrides[get_message_bus] = lambda: self.bus
        self.sessions = FakeSessions()
        app.dependency_overrides[get_session_service] = lambda: self.sessions
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://hub")
        self.addAsyncCleanup(self.client.aclose)

    async def triggers(self):
        return [payload for _, payload in await self.bus.queue_drain(MessageBusKeys.wakeup_queue(), max_count=50)]

    async def test_steer_on_a_busy_session_goes_to_the_inbox_as_an_owner_hint(self):
        response = await self.client.post("/sessions/s1/steer", params={"agent_id": "agent"},
                                          json={"content": text("use the dark colours"), "name": "owner"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["status"], "steered")
        entries = await self.bus.queue_drain(MessageBusKeys.inbox("s1"), max_count=10)
        self.assertEqual(len(entries), 1)
        hint = HintBlock.model_validate(entries[0][1])
        self.assertEqual(hint.hint, "use the dark colours")
        self.assertEqual(json.loads(hint.source), {"label": "owner", "sublabel": "owner"})
        self.assertEqual(hint.id, response.json()["block_id"])
        # No run consumes the inbox in this test, so the session is woken.
        self.assertEqual([t.get("kind") for t in await self.triggers()], [MessageBusKeys.WAKEUP_KIND_WAKE])

    async def test_steer_on_a_parked_session_waits_in_the_inbox(self):
        self.sessions.status = "awaiting_permission"
        response = await self.client.post("/sessions/s1/steer", params={"agent_id": "agent"},
                                          json={"content": text("yes, and also this"), "name": "owner"})
        self.assertEqual(response.json()["status"], "steered")
        self.assertEqual(len(await self.bus.queue_drain(MessageBusKeys.inbox("s1"), max_count=10)), 1)

    async def test_steer_on_an_idle_session_starts_a_user_turn(self):
        self.sessions.status = "idle"
        response = await self.client.post("/sessions/s1/steer", params={"agent_id": "agent"},
                                          json={"content": text("hello"), "name": "owner"})
        self.assertEqual(response.json()["status"], "started")
        self.assertEqual(await self.bus.queue_drain(MessageBusKeys.inbox("s1"), max_count=10), [])
        (trigger,) = await self.triggers()
        self.assertEqual(trigger["kind"], MessageBusKeys.WAKEUP_KIND_MESSAGE)
        self.assertEqual(trigger["session_id"], "s1")
        self.assertIn("hello", json.dumps(trigger))

    async def test_unknown_session_and_empty_message_are_refused(self):
        response = await self.client.post("/sessions/other/steer", params={"agent_id": "agent"},
                                          json={"content": text("x")})
        self.assertEqual(response.status_code, 404)
        response = await self.client.post("/sessions/s1/steer", params={"agent_id": "agent"},
                                          json={"content": text("   ")})
        self.assertEqual(response.status_code, 422)
        response = await self.client.post("/sessions/s1/queue", params={"agent_id": "agent"},
                                          json={"content": [{"type": "tool_use"}]})
        self.assertEqual(response.status_code, 422)

    async def test_queue_add_edit_remove_and_order(self):
        ids = []
        for word in ("first", "second", "third"):
            response = await self.client.post("/sessions/s1/queue", params={"agent_id": "agent"},
                                              json={"content": text(word)})
            self.assertEqual(response.status_code, 200, response.text)
            ids.append(response.json()["item"]["id"])
        response = await self.client.patch(f"/sessions/s1/queue/{ids[1]}", params={"agent_id": "agent"},
                                           json={"content": text("second, edited")})
        self.assertEqual(response.status_code, 200)
        response = await self.client.delete(f"/sessions/s1/queue/{ids[0]}", params={"agent_id": "agent"})
        self.assertEqual(response.status_code, 200)
        listing = (await self.client.get("/sessions/s1/queue", params={"agent_id": "agent"})).json()["items"]
        self.assertEqual([i["content"][0]["text"] for i in listing], ["second, edited", "third"])
        response = await self.client.delete(f"/sessions/s1/queue/{ids[0]}", params={"agent_id": "agent"})
        self.assertEqual(response.status_code, 404)
        # The queue survives a restart of the hub.
        again = composer.QueueStore(self.store.path)
        self.assertEqual([i["id"] for i in again.items("s1", "owner")], ids[1:])
        self.assertEqual(again.items("s1", "somebody-else"), [])
        self.assertEqual(self.store.path.stat().st_mode & 0o777, 0o600)


class FakeHub:
    """The status and chat routes of the hub, for the dispatcher."""

    def __init__(self):
        self.status = "running"
        self.started: list[str] = []
        self.chat_status = 200

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path.endswith("/status"):
            if self.status == "missing":
                return httpx.Response(404, json={"detail": "missing"})
            return httpx.Response(200, json={"status": self.status})
        if request.method == "POST" and request.url.path == "/api/chat/":
            body = json.loads(request.content)
            if self.chat_status != 200:
                return httpx.Response(self.chat_status, json={"detail": "refused"})
            self.started.append(body["input"]["content"][0]["text"])
            self.status = "running"
            return httpx.Response(200, json={"status": "started", "session_id": body["session_id"]})
        return httpx.Response(404)


class DispatcherTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="as-dispatch-")
        self.addCleanup(self.temp.cleanup)
        self.store = composer.QueueStore(Path(self.temp.name) / "queue.json")
        self.hub = FakeHub()
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(self.hub.handler),
                                        base_url="http://hub/api")
        self.addAsyncCleanup(self.client.aclose)
        self.dispatcher = composer.Dispatcher(self.store, self.client)
        for word in ("one", "two", "three"):
            await self.store.add("s1", "agent", "owner", "owner", text(word))

    async def test_a_resume_item_waits_in_front(self):
        await self.store.add("s1", "agent", "owner", "resume", text("read the note"), front=True)
        self.assertEqual(self.store.items("s1", "owner")[0]["name"], "resume")
        self.assertEqual(self.store.items("s1", "owner")[0]["content"][0]["text"], "read the note")

    async def test_items_start_one_at_a_time_in_order(self):
        await self.dispatcher.tick()
        self.assertEqual(self.hub.started, [])  # the reply still runs
        for expected in (["one"], ["one", "two"], ["one", "two", "three"]):
            self.hub.status = "idle"
            await self.dispatcher.tick()
            self.assertEqual(self.hub.started, expected)
            await self.dispatcher.tick()  # the turn runs: nothing more starts
            self.assertEqual(self.hub.started, expected)
        self.assertEqual(self.store.items("s1", "owner"), [])

    async def test_a_turn_that_never_showed_running_holds_the_next_item_for_the_grace_time(self):
        self.hub.status = "idle"
        await self.dispatcher.tick()
        self.hub.status = "idle"  # the turn ended before the next poll
        await self.dispatcher.tick()
        self.assertEqual(self.hub.started, ["one"])
        sent, _ = self.dispatcher.inflight["s1"]
        self.dispatcher.inflight["s1"] = (sent - composer.START_GRACE_SECONDS - 1, False)
        await self.dispatcher.tick()
        self.assertEqual(self.hub.started, ["one", "two"])

    async def test_conflict_keeps_the_item_and_an_error_holds_the_queue(self):
        self.hub.status, self.hub.chat_status = "idle", 409
        await self.dispatcher.tick()
        self.assertEqual(len(self.store.items("s1", "owner")), 3)
        self.assertIsNone(self.store.items("s1", "owner")[0]["error"])
        self.hub.chat_status = 500
        await self.dispatcher.tick()
        first = self.store.items("s1", "owner")[0]
        self.assertIn("HTTP 500", first["error"])
        self.hub.chat_status = 200
        await self.dispatcher.tick()
        self.assertEqual(self.hub.started, [])  # held until the owner edits or removes it
        await self.store.edit("s1", "owner", first["id"], text("one, fixed"))
        await self.dispatcher.tick()
        self.assertEqual(self.hub.started, ["one, fixed"])

    async def test_a_full_run_cap_keeps_the_item_without_an_error(self):
        self.hub.status, self.hub.chat_status = "idle", 429
        await self.dispatcher.tick()
        self.assertEqual(self.hub.started, [])
        first = self.store.items("s1", "owner")[0]
        self.assertIsNone(first["error"])
        self.hub.chat_status = 200
        await self.dispatcher.tick()
        self.assertEqual(self.hub.started, ["one"])

    async def test_a_network_error_puts_the_item_back_at_the_head(self):
        self.hub.status = "idle"

        def broken(request):
            if request.method == "POST":
                raise httpx.ConnectError("hub restarting")
            return self.hub.handler(request)
        self.dispatcher.client = httpx.AsyncClient(transport=httpx.MockTransport(broken), base_url="http://hub/api")
        self.addAsyncCleanup(self.dispatcher.client.aclose)
        await self.dispatcher.tick()
        self.assertEqual([i["content"][0]["text"] for i in self.store.items("s1", "owner")], ["one", "two", "three"])

    async def test_a_deleted_session_drops_its_queue(self):
        self.hub.status = "missing"
        await self.dispatcher.tick()
        self.assertEqual(self.store.pending(), [])


if __name__ == "__main__":
    unittest.main()
