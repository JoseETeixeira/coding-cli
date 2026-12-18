"""The WhatsApp self-chat bridge (whatsapp_bridge.py) and the hub AskUser tool (questions.py).

No test logs in to WhatsApp or starts the sidecar. The Node side has its own
tests: ``cd agentscope_hub/whatsapp && npm test``.
"""
import asyncio
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi import FastAPI

from agentscope.app.deps import get_current_user_id, get_message_bus, get_session_service, get_storage
from agentscope.app.message_bus import InMemoryMessageBus, MessageBusKeys

from agentscope_hub import composer, questions, whatsapp_bridge as wb, whatsapp_media
from agentscope_hub.whatsapp_bridge import PREFIX, Bridge, SessionInfo, Settings, Store, Watcher


def own(text, wa_id="m1", quoted=None, **over):
    payload = {"id": wa_id, "text": text, "quoted_id": quoted, "self_chat": True, "from_me": True}
    payload.update(over)
    return payload


class FakePort:
    def __init__(self):
        self.infos: dict[str, SessionInfo] = {}
        self.reports: dict[str, tuple[str, str]] = {}
        self.running: set[str] = set()
        self.queued: list[tuple[str, str, str]] = []
        self.created: list[tuple[str, str]] = []
        self.tasks: list = []

    def running_ids(self):
        return set(self.running)

    async def info(self, session_id):
        return self.infos.get(session_id)

    async def last_report(self, session_id):
        return self.reports.get(session_id, ("", ""))

    async def active(self, hours):
        """As AppPort.active: top-level sessions that the owner started (team leaders included)."""
        rows = [info for info in self.infos.values() if not info.member and info.origin == "user"]
        for info in rows:
            info.running = info.session_id in self.running
        return rows

    async def running_members(self, info):
        return [self.infos[s].agent_name for s in info.member_sessions if s in self.running]

    async def team_tasks(self, hours):
        return self.tasks

    async def queue(self, session_id, agent_id, text):
        self.queued.append((session_id, agent_id, text))

    async def new_session(self, agent_name, text):
        self.created.append((agent_name, text))
        return SessionInfo("new-session", "agent-manager", agent_name=agent_name)


def team(port: FakePort):
    leader = SessionInfo("lead", "agent-manager", agent_name="manager", name="credit watch", team_id="t1",
                         team_name="credit-watch", leader=True, leader_session_id="lead",
                         leader_agent_id="agent-manager", member_sessions=["mem"])
    member = SessionInfo("mem", "agent-coder", agent_name="coder", team_id="t1", team_name="credit-watch",
                         member=True, leader_session_id="lead", leader_agent_id="agent-manager")
    owner = SessionInfo("solo", "agent-manager", agent_name="manager", name="hub logs", origin="user")
    fired = SessionInfo("fire", "agent-manager", agent_name="manager", origin="schedule")
    for info in (leader, member, owner, fired):
        port.infos[info.session_id] = info
    return leader, member, owner


class Base(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="as-whatsapp-")
        self.addCleanup(self.temp.cleanup)
        self.dir = Path(self.temp.name)
        self.book = questions.QuestionBook(self.dir / "questions.json")
        self.settings = Settings()
        self.port = FakePort()
        self.store = Store(self.dir / "bridge.json")
        self.bridge = Bridge(self.port, self.store, settings=lambda: self.settings, book=lambda: self.book,
                             converter=whatsapp_media.Converter(cache=self.dir / "cache"))
        self.book.listeners.append(self.bridge.on_question)

    def texts(self):
        return [item["text"] for item in self.bridge.outbox]

    async def drain(self):
        """Hand the outbox to a fake sidecar, which acks each message with a WhatsApp id."""
        batch = await self.bridge.take(0)
        ids = []
        for number, message in enumerate(batch["messages"]):
            wa_id = f"bot-{len(self.store.data['sent'])}-{number}"
            self.bridge.sent(message["id"], wa_id)
            ids.append(wa_id)
        return batch, ids


class SelfChatFilterTests(unittest.TestCase):
    def test_only_own_messages_of_the_self_chat_pass(self):
        self.assertTrue(wb.accept(own("status")))
        cases = {
            "other chat": own("hi", self_chat=False),
            "group": own("hi", group=True),
            "someone else": own("hi", from_me=False),
            "own message in another chat": own("hi", self_chat=False, from_me=True),
            "status": own("hi", status=True),
            "no flags": {"id": "x", "text": "hi"},
            "empty": own("   "),
            "not a dict": ["status"],
        }
        for name, payload in cases.items():
            with self.subTest(name):
                self.assertFalse(wb.accept(payload))

    def test_own_output_is_dropped(self):
        self.assertFalse(wb.accept(own(f"{PREFIX} Status")))
        self.assertFalse(wb.accept(own(f"  {PREFIX} help")))
        self.assertFalse(wb.accept(own("plain", wa_id="bot1"), sent_ids={"bot1"}))


class ParseTests(unittest.TestCase):
    def test_commands(self):
        cases = {
            "new: fix the hub logs": ("new", "fix the hub logs", ""),
            "NEW:fix it": ("new", "fix it", ""),
            "/new  fix it\nsecond line": ("new", "fix it\nsecond line", ""),
            "new:": ("new", "", ""),
            "status": ("status", "", ""),
            "/Status ": ("status", "", ""),
            "help": ("help", "", ""),
            "?": ("help", "", ""),
            "#q7 yes, use the dark colours": ("question", "yes, use the dark colours", "q7"),
            "#Q12: option 2": ("question", "option 2", "q12"),
            "#s3 continue with step 2": ("session", "continue with step 2", "s3"),
            "#s3": ("session", "", "s3"),
            "news about the build": ("plain", "news about the build", ""),
            "what is the status of the team?": ("plain", "what is the status of the team?", ""),
            "  ": ("empty", "", ""),
        }
        for text, expected in cases.items():
            with self.subTest(text):
                command = wb.parse(text)
                self.assertEqual((command.kind, command.text, command.tag), expected)


class InboundTests(Base):
    async def test_every_bot_message_has_the_mark_and_quotes_the_request(self):
        team(self.port)
        await self.bridge.handle_inbound(own("help", "w1"))
        batch, _ = await self.drain()
        (message,) = batch["messages"]
        self.assertTrue(message["text"].startswith(PREFIX + " "))
        self.assertEqual(message["quote"], "w1")
        self.assertIn("new: <text>", message["text"])
        self.assertIn("#s", message["text"])  # the active sessions have tags

    async def test_dropped_and_duplicate_messages_do_nothing(self):
        self.assertEqual(await self.bridge.handle_inbound(own("hi", from_me=False)), "dropped")
        self.assertEqual(await self.bridge.handle_inbound(own(f"{PREFIX} Status")), "dropped")
        self.assertEqual(self.bridge.outbox, [])
        self.assertNotIn("hi", str(self.store.data["events"]))
        self.assertEqual(await self.bridge.handle_inbound(own("status", "d1")), "status")
        self.assertEqual(await self.bridge.handle_inbound(own("status", "d1")), "duplicate")

    async def test_a_sent_bot_message_id_is_never_read_as_a_request(self):
        await self.bridge.handle_inbound(own("status", "s1"))
        _, (bot_id,) = await self.drain()
        self.assertEqual(await self.bridge.handle_inbound(own("plain text", bot_id)), "dropped")

    async def test_new_starts_a_manager_session_and_the_reply_routes_to_it(self):
        self.assertEqual(await self.bridge.handle_inbound(own("new: examine the hub logs", "n1")), "new")
        self.assertEqual(self.port.created, [("manager", "examine the hub logs")])
        _, (bot_id,) = await self.drain()
        (text,) = [t for t in self.store.data["events"] if t["kind"] == "new_session"]
        self.assertIn("#s1", text["detail"])
        # A quote-reply to the "Started" message goes to the new session.
        self.assertEqual(await self.bridge.handle_inbound(own("also read the README", "n2", quoted=bot_id)), "routed")
        self.assertEqual(self.port.queued, [("new-session", "agent-manager", "also read the README")])

    async def test_quote_reply_to_a_notice_queues_the_text_in_that_session(self):
        leader, _member, _owner = team(self.port)
        self.port.reports["lead"] = ("msg-1", "Done. The watch runs.")
        await self.bridge.notify_turn(leader, "team_report", "msg-1", "Done. The watch runs.")
        _, (notice_id,) = await self.drain()
        self.assertEqual(await self.bridge.handle_inbound(own("now add a test", "r1", quoted=notice_id)), "routed")
        self.assertEqual(self.port.queued, [("lead", "agent-manager", "now add a test")])
        # A command in a quote-reply is still a command.
        self.assertEqual(await self.bridge.handle_inbound(own("status", "r2", quoted=notice_id)), "status")

    async def test_tag_routes_and_unknown_tags(self):
        leader, _member, _owner = team(self.port)
        tag = self.store.tag(leader.session_id, leader.agent_id)
        self.assertEqual(await self.bridge.handle_inbound(own(f"#{tag} go on", "t1")), "routed")
        self.assertEqual(self.port.queued[-1], ("lead", "agent-manager", "go on"))
        self.assertEqual(await self.bridge.handle_inbound(own("#s99 go on", "t2")), "route_unknown")
        self.assertEqual(await self.bridge.handle_inbound(own("#q99 yes", "t3")), "answer_unknown")

    async def test_plain_text_gets_help_and_active_sessions(self):
        team(self.port)
        self.assertEqual(await self.bridge.handle_inbound(own("hello there", "p1")), "help")
        (text,) = self.texts()
        self.assertIn("Team credit-watch (manager)", text)
        self.assertIn("manager: hub logs", text)
        self.assertNotIn("coder", text)  # a member is not an active top-level session

    async def test_status_lists_teams_running_members_and_open_questions(self):
        team(self.port)
        self.port.running = {"lead", "mem"}
        self.book.ask("mem", "agent-coder", "Which colour?")
        await asyncio.sleep(0)
        self.bridge.outbox.clear()
        await self.bridge.handle_inbound(own("status", "st1"))
        (text,) = self.texts()
        self.assertIn("Team credit-watch (manager) — running; members running: coder", text)
        self.assertIn("*Open questions*: #q1", text)


class QuestionTests(Base):
    async def test_ask_user_waits_for_whatsapp_and_the_first_answer_wins(self):
        team(self.port)
        tool = questions.make_tool("agent-coder", "mem", book=lambda: self.book)
        call = asyncio.create_task(tool._func(question="Which colour?", options=["dark", "light"]))
        await asyncio.sleep(0.01)
        # The question goes to WhatsApp with its tag, the options and the answer help.
        (text,) = self.texts()
        self.assertIn("#q1 from coder in team credit-watch", text)
        self.assertIn("1. dark", text)
        batch, (question_id,) = await self.drain()
        self.assertEqual(await self.bridge.handle_inbound(own("2", "a1", quoted=question_id)), "answer_answered")
        result = await asyncio.wait_for(call, 1)
        self.assertIn("question #q1 (in the WhatsApp chat)", result)
        self.assertIn("light (option 2)", result)
        # A second answer is refused, on WhatsApp and in the web UI.
        self.assertEqual(await self.bridge.handle_inbound(own("#q1 dark", "a2")), "answer_closed")
        self.assertEqual(self.book.answer("q1", "dark", "web UI chat"), "closed")

    async def test_the_web_ui_answer_wins_and_whatsapp_hears_of_it(self):
        team(self.port)
        tool = questions.make_tool("agent-coder", "mem", book=lambda: self.book)
        call = asyncio.create_task(tool._func(question="Ship it?"))
        await asyncio.sleep(0.01)
        self.assertEqual(self.book.answer("q1", "yes", "web UI chat"), "answered")
        self.assertIn("in the web UI chat", await asyncio.wait_for(call, 1))
        self.assertTrue(any("#q1 was answered in the web UI chat" in t for t in self.texts()))
        self.assertEqual(await self.bridge.handle_inbound(own("#q1 no", "b1")), "answer_closed")

    async def test_a_session_route_answers_an_open_question_of_that_session(self):
        _leader, member, _owner = team(self.port)
        tag = self.store.tag(member.session_id, member.agent_id)
        tool = questions.make_tool("agent-coder", "mem", book=lambda: self.book)
        call = asyncio.create_task(tool._func(question="Ship it?"))
        await asyncio.sleep(0.01)
        self.assertEqual(await self.bridge.handle_inbound(own(f"#{tag} yes", "c1")), "answer_answered")
        self.assertIn("yes", await asyncio.wait_for(call, 1))
        self.assertEqual(self.port.queued, [])

    async def test_no_answer_times_out_with_a_note(self):
        tool = questions.make_tool("agent", "solo", book=lambda: self.book, timeout=0.05)
        result = await tool._func(question="Anyone?")
        self.assertIn("No answer came", result)
        self.assertFalse(self.book.get("q1").open())

    async def test_questions_switch_off_sends_nothing(self):
        self.settings.kinds["questions"] = False
        self.book.ask("solo", "agent", "Quiet?")
        await asyncio.sleep(0.01)
        self.assertEqual(self.bridge.outbox, [])

    async def test_tag_numbers_survive_a_restart(self):
        self.book.ask("s", "a", "one")
        self.book.ask("s", "a", "two")
        again = questions.QuestionBook(self.dir / "questions.json")
        self.assertEqual(again.ask("s", "a", "three").tag, "q3")

    def test_the_tool_is_never_offloaded(self):
        tool = questions.make_tool("agent", "solo", book=lambda: self.book)
        self.assertEqual(tool.name, "AskUser")
        self.assertTrue(tool.is_state_injected)
        self.assertNotIn("_agent_state", tool.input_schema.get("properties", {}))


class SteerAnswerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="as-whatsapp-steer-")
        self.addCleanup(self.temp.cleanup)
        self.book = questions.QuestionBook()
        patcher = patch.object(questions, "BOOK", self.book)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.bus = InMemoryMessageBus()
        app = FastAPI()
        composer.add_routes(app, composer.QueueStore(Path(self.temp.name) / "queue.json"))

        class Storage:
            async def get_session(self, user_id, agent_id, session_id):
                return object()

        class Sessions:
            async def get_session_status(self, user_id, agent_id, session_id):
                return "running"

        app.dependency_overrides[get_current_user_id] = lambda: "owner"
        app.dependency_overrides[get_storage] = lambda: Storage()
        app.dependency_overrides[get_message_bus] = lambda: self.bus
        app.dependency_overrides[get_session_service] = lambda: Sessions()
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://hub")
        self.addAsyncCleanup(self.client.aclose)

    async def test_send_now_answers_the_open_question_of_the_session(self):
        question = self.book.ask("s1", "agent", "Ship it?")
        response = await self.client.post("/sessions/s1/steer", params={"agent_id": "agent"},
                                          json={"content": [{"type": "text", "text": "yes"}], "name": "owner"})
        self.assertEqual(response.json(), {"status": "steered", "answered": "q1"})
        self.assertEqual((question.answer, question.answered_by), ("yes", "web UI chat"))
        self.assertEqual(await self.bus.queue_drain(MessageBusKeys.inbox("s1"), max_count=10), [])
        # With no open question the message is a normal steer again.
        response = await self.client.post("/sessions/s1/steer", params={"agent_id": "agent"},
                                          json={"content": [{"type": "text", "text": "more"}], "name": "owner"})
        self.assertIn("block_id", response.json())

    async def test_another_session_keeps_its_question(self):
        question = self.book.ask("s2", "agent", "Ship it?")
        await self.client.post("/sessions/s1/steer", params={"agent_id": "agent"},
                               json={"content": [{"type": "text", "text": "yes"}], "name": "owner"})
        self.assertTrue(question.open())


class NoticeTests(Base):
    REPORT = ("## Result\n\nThe credit watch is live. It makes resume schedules for each team.\n\n"
              "## Open risks\n\n- The Codex card can be stale.\n- No test with a real limit.\n\n## Files\n\n- a.py")

    async def test_leader_turn_sends_a_team_report_when_the_team_is_idle(self):
        team(self.port)
        watcher = Watcher(self.bridge, settle=30)
        self.port.reports["lead"] = ("m1", self.REPORT)
        self.port.running = {"lead", "mem"}
        await watcher.tick(now=1000)
        self.port.running = set()
        self.assertEqual(await watcher.tick(now=1010), [])  # not settled yet
        self.assertEqual(await watcher.tick(now=1040), ["team_report"])
        first, second = self.texts()
        self.assertIn("✅ #s1 Team credit-watch (manager) — the turn is done.", first)
        self.assertIn("The credit watch is live.", first)
        self.assertIn("*Open*:\n• The Codex card can be stale.\n• No test with a real limit.", first)
        self.assertIn("http://localhost:3001/apps/agents/chat/agent-manager/lead", first)
        self.assertIn("*Result*", second)  # the full report is short: a second message
        # The same reply never sends twice.
        self.port.running = {"lead"}
        await watcher.tick(now=1100)
        self.port.running = set()
        await watcher.tick(now=1200)
        self.assertEqual(len(self.texts()), 2)

    async def test_leader_turn_with_a_running_member_sends_nothing(self):
        team(self.port)
        watcher = Watcher(self.bridge, settle=0)
        self.port.reports["lead"] = ("m1", "Waiting for coder.")
        self.port.running = {"lead", "mem"}
        await watcher.tick(now=1)
        self.port.running = {"mem"}
        self.assertEqual(await watcher.tick(now=2), [])
        self.assertEqual(self.bridge.outbox, [])

    async def test_member_and_schedule_turns_send_nothing(self):
        team(self.port)
        watcher = Watcher(self.bridge, settle=0)
        self.port.reports.update({"mem": ("m1", "Coder report."), "fire": ("m2", "Fired.")})
        self.port.running = {"mem", "fire"}
        await watcher.tick(now=1)
        self.port.running = set()
        self.assertEqual(await watcher.tick(now=2), [])
        self.assertEqual(self.bridge.outbox, [])

    async def test_owner_session_turn_and_the_switches(self):
        team(self.port)
        watcher = Watcher(self.bridge, settle=0)
        self.port.reports["solo"] = ("m1", "Short answer.")
        self.settings.kinds["owner_turn"] = False
        self.port.running = {"solo"}
        await watcher.tick(now=1)
        self.port.running = set()
        self.assertEqual(await watcher.tick(now=2), [])
        self.settings.kinds["owner_turn"] = True
        self.port.reports["solo"] = ("m2", "Short answer two.")
        self.port.running = {"solo"}
        await watcher.tick(now=3)
        self.port.running = set()
        self.assertEqual(await watcher.tick(now=4), ["owner_turn"])
        (text,) = self.texts()  # a report as short as the summary has no second message
        self.assertIn("manager: hub logs", text)
        self.settings.enabled = False
        self.port.reports["solo"] = ("m3", "Three.")
        self.port.running = {"solo"}
        await watcher.tick(now=5)
        self.port.running = set()
        self.assertEqual(await watcher.tick(now=6), [])

    async def test_mcp_and_terminal_sessions_send_nothing(self):
        team(self.port)
        watcher = Watcher(self.bridge, settle=0)
        for sid, name in (("mcp", "OpenMU-Godot (MCP)"), ("term", "coding-cli (terminal)")):
            self.port.infos[sid] = SessionInfo(sid, "agent-x", agent_name="godot-dev", name=name, origin="user")
            self.port.reports[sid] = ("m1", "Done.")
        self.port.running = {"mcp", "term"}
        await watcher.tick(now=1)
        self.port.running = set()
        self.assertEqual(await watcher.tick(now=2), [])
        self.assertEqual(self.bridge.outbox, [])

    async def test_a_long_report_sends_a_link_and_no_second_message(self):
        leader, _member, _owner = team(self.port)
        await self.bridge.notify_turn(leader, "team_report", "m9", "First paragraph.\n\n" + "x " * 1000)
        (text,) = self.texts()
        self.assertIn("/chat/agent-manager/lead", text)

    async def test_plan_task_completion_after_the_baseline(self):
        leader, _member, _owner = team(self.port)
        watcher = Watcher(self.bridge, settle=0)
        self.port.tasks = [(leader, [{"id": "1", "subject": "Build the watch", "state": "in_progress"},
                                     {"id": "2", "subject": "Old work", "state": "completed"}])]
        self.assertEqual(await watcher.tick(now=100), [])  # the baseline sends nothing
        self.port.tasks = [(leader, [{"id": "1", "subject": "Build the watch", "state": "completed"},
                                     {"id": "2", "subject": "Old work", "state": "completed"},
                                     {"id": "3", "subject": "New", "state": "completed"}])]
        self.assertEqual(await watcher.tick(now=200), ["plan_task"])
        (text,) = self.texts()
        self.assertIn("plan task(s) completed (3 of 3 done)", text)
        self.assertIn("• Build the watch", text)
        self.assertNotIn("Old work", text)
        self.assertNotIn("• New", text)  # a task that was born completed is not a transition


class SummaryTests(unittest.TestCase):
    def test_summary_and_open_items(self):
        summary, open_items = wb.summarize(NoticeTests.REPORT)
        self.assertEqual(summary, "The credit watch is live. It makes resume schedules for each team.")
        self.assertEqual(open_items, ["The Codex card can be stale.", "No test with a real limit."])

    def test_whatsapp_marks(self):
        self.assertEqual(wb.to_whatsapp("## Title\n**bold** text"), "*Title*\n*bold* text")

    def test_member_link_opens_the_member_in_the_leader_chat(self):
        member = SessionInfo("mem", "agent-coder", member=True, leader_session_id="lead",
                             leader_agent_id="agent-manager")
        self.assertTrue(wb.session_link(member).endswith("/chat/agent-manager/lead/agent-coder"))


class FileTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="as-whatsapp-files-")
        self.addCleanup(self.temp.cleanup)
        self.dir = Path(self.temp.name) / "whatsapp"

    def test_token_and_settings_are_private(self):
        value = wb.token(self.dir / "bridge-token")
        self.assertGreaterEqual(len(value), 32)
        self.assertEqual(wb.token(self.dir / "bridge-token"), value)
        self.assertEqual(stat.S_IMODE(os.stat(self.dir).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(self.dir / "bridge-token").st_mode), 0o600)
        saved = wb.save_settings({"kinds": {"plan_task": False, "bogus": True}, "enabled": True},
                                 self.dir / "settings.json")
        self.assertFalse(saved.kinds["plan_task"])
        self.assertNotIn("bogus", saved.kinds)
        self.assertFalse(wb.load_settings(self.dir / "settings.json").on("plan_task"))
        self.assertTrue(wb.load_settings(self.dir / "settings.json").on("team_report"))
        self.assertEqual(stat.S_IMODE(os.stat(self.dir / "settings.json").st_mode), 0o600)


class RouteTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="as-whatsapp-routes-")
        self.addCleanup(self.temp.cleanup)
        config = Path(self.temp.name) / "whatsapp"
        patcher = patch.object(wb, "CONFIG_DIR", config)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.token = wb.token()
        self.bridge = Bridge(FakePort(), Store(Path(self.temp.name) / "bridge.json"),
                             book=lambda: questions.QuestionBook(),
                             converter=whatsapp_media.Converter(cache=Path(self.temp.name) / "cache"))
        bridge_patch = patch.object(wb, "BRIDGE", self.bridge)
        bridge_patch.start()
        self.addCleanup(bridge_patch.stop)
        root = FastAPI()
        wb.add_routes(root, Path(wb.__file__).parent)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=root), base_url="http://hub")
        self.addAsyncCleanup(self.client.aclose)

    async def test_sidecar_routes_need_the_token(self):
        for method, path in (("POST", "/hub-api/whatsapp/bridge/state"), ("GET", "/hub-api/whatsapp/bridge/outbox"),
                             ("POST", "/hub-api/whatsapp/bridge/inbound"), ("POST", "/hub-api/whatsapp/bridge/sent")):
            with self.subTest(path):
                response = await self.client.request(method, path, json={}, headers={"x-bridge-token": "wrong"})
                self.assertEqual(response.status_code, 403)

    async def test_state_qr_page_and_logout(self):
        headers = {"x-bridge-token": self.token}
        await self.client.post("/hub-api/whatsapp/bridge/state", headers=headers,
                               json={"state": "qr", "qr": "data:image/png;base64,AAAA"})
        state = (await self.client.get("/hub-api/whatsapp")).json()
        self.assertEqual(state["bridge"]["state"], "qr")
        self.assertEqual(state["bridge"]["qr"], "data:image/png;base64,AAAA")
        await self.client.post("/hub-api/whatsapp/bridge/state", headers=headers,
                               json={"state": "connected", "me": "+55 … 0000"})
        state = (await self.client.get("/hub-api/whatsapp")).json()
        self.assertEqual((state["bridge"]["state"], state["bridge"]["me"], state["bridge"]["qr"]),
                         ("connected", "+55 … 0000", ""))
        await self.client.post("/hub-api/whatsapp/logout")
        batch = (await self.client.get("/hub-api/whatsapp/bridge/outbox", params={"wait": 0}, headers=headers)).json()
        self.assertEqual(batch["commands"], [{"op": "logout"}])
        page = await self.client.get("/whatsapp")
        self.assertIn("Message yourself", page.text)

    async def test_inbound_round_trip(self):
        headers = {"x-bridge-token": self.token}
        response = await self.client.post("/hub-api/whatsapp/bridge/inbound", headers=headers, json=own("help", "h1"))
        self.assertEqual(response.json(), {"result": "help"})
        batch = (await self.client.get("/hub-api/whatsapp/bridge/outbox", params={"wait": 0}, headers=headers)).json()
        (message,) = batch["messages"]
        self.assertEqual(message["quote"], "h1")
        await self.client.post("/hub-api/whatsapp/bridge/sent", headers=headers,
                               json={"id": message["id"], "wa_id": "bot-1"})
        self.assertIn("bot-1", self.bridge.store.sent_ids())


if __name__ == "__main__":
    unittest.main()
