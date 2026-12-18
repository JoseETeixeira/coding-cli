"""AskUser: the question shows in the web UI and the wait does not time out.

Owner report (2026-12-10): "I often do not see a question and the tool times
out." Two causes:

- Claude Code stops an MCP call that sends nothing for 1800 s ("sent no
  response or progress for 1800s; aborting"). ``bridge.py`` now sends progress
  keepalives, and the Claude ``--mcp-config`` entry has a per-server timeout.
- The web UI had no AskUser renderer: a closed "Call tool AskUser" row with
  only "Running". ``webui/build.py`` patch 11 shows the question.
"""
import asyncio
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agentscope_hub import cli_models as cm
from agentscope_hub import questions
from agentscope_hub.webui import build

BRIDGE = Path(cm.__file__).with_name("bridge.py")
RENDERERS = build.SOURCE / "src/components/chat/tool-renderers"


class FakeHost:
    """The hub side of the bridge socket: it answers a call after ``delay``."""

    def __init__(self, path: Path, delay: float) -> None:
        self.path, self.delay = path, delay
        self.server = None

    async def start(self) -> None:
        self.server = await asyncio.start_unix_server(self._client, path=str(self.path))

    async def _client(self, reader, writer) -> None:
        try:
            while line := await reader.readline():
                data = json.loads(line)
                if data.get("op") == "list":
                    reply = {"id": data["id"], "tools": [{"name": "AskUser", "description": "",
                                                          "inputSchema": {"type": "object"}}]}
                else:
                    await asyncio.sleep(self.delay)
                    reply = {"id": data["id"], "content": [{"type": "text", "text": "The owner answered."}]}
                writer.write((json.dumps(reply) + "\n").encode())
                await writer.drain()
        finally:
            # Python 3.12 wait_closed() waits for each open connection.
            writer.close()

    async def close(self) -> None:
        self.server.close()
        await self.server.wait_closed()


class BridgeKeepaliveTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.host = FakeHost(Path(self.temp.name) / "bridge.sock", delay=0.8)
        await self.host.start()
        self.addAsyncCleanup(self.host.close)
        env = {**os.environ, "AGENTSCOPE_BRIDGE_KEEPALIVE": "0.15"}
        self.proc = await asyncio.create_subprocess_exec(
            sys.executable, str(BRIDGE), "--socket", str(self.host.path), env=env,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
        self.addAsyncCleanup(self._stop)
        await self.send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        await self.read_until(1)
        await self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    async def _stop(self):
        if self.proc.returncode is None:
            self.proc.stdin.close()
            await asyncio.wait_for(self.proc.wait(), 5)

    async def send(self, message: dict) -> None:
        self.proc.stdin.write((json.dumps(message) + "\n").encode())
        await self.proc.stdin.drain()

    async def read_until(self, ident) -> list[dict]:
        seen = []
        while True:
            line = await asyncio.wait_for(self.proc.stdout.readline(), 10)
            seen.append(json.loads(line))
            if seen[-1].get("id") == ident:
                return seen

    async def test_a_waiting_call_sends_progress_with_the_client_token(self):
        await self.send({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                         "params": {"name": "AskUser", "arguments": {"question": "Which body?"},
                                    "_meta": {"progressToken": 7}}})
        seen = await self.read_until(2)
        progress = [m for m in seen if m.get("method") == "notifications/progress"]
        self.assertGreaterEqual(len(progress), 2)
        self.assertTrue(all(m["params"]["progressToken"] == 7 for m in progress))
        counts = [m["params"]["progress"] for m in progress]
        self.assertEqual(counts, sorted(set(counts)))  # MCP: progress must increase
        self.assertEqual(seen[-1]["result"]["content"][0]["text"], "The owner answered.")
        # The keepalive stops with the result.
        with self.assertRaises(asyncio.TimeoutError):
            await asyncio.wait_for(self.proc.stdout.readline(), 0.5)

    async def test_a_call_without_a_token_gets_no_progress(self):
        await self.send({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                         "params": {"name": "AskUser", "arguments": {"question": "Which body?"}}})
        seen = await self.read_until(3)
        self.assertEqual([m.get("method") for m in seen], [None])


class ClaudeMcpTimeoutTest(unittest.TestCase):
    def test_the_agentscope_server_has_a_per_server_timeout(self):
        with tempfile.TemporaryDirectory() as temp, \
                patch.object(cm, "STATE_DIR", Path(temp)), patch.object(cm, "RUN_DIR", Path(temp) / "run"):
            model = cm.ClaudeCodeChatModel(credential=cm.ClaudeCodeCredential(), model="claude-opus-5-5")
            cmd = cm.ClaudeSession("askuser:fixture").command(model, "Fixture", temp)
        server = json.loads(cmd[cmd.index("--mcp-config") + 1])["mcpServers"]["agentscope"]
        # Without it, Claude Code stops a silent call after 1800 s.
        self.assertEqual(server["timeout"], 24 * 3600 * 1000)
        self.assertGreater(server["timeout"], questions.TIMEOUT * 1000)


@unittest.skipUnless(RENDERERS.is_dir(), "the upstream frontend checkout is not present")
class AskUserRendererPatchTest(unittest.TestCase):
    def test_patch_11_registers_the_renderer_once(self):
        with tempfile.TemporaryDirectory() as temp:
            work = Path(temp) / "tool-renderers"
            shutil.copytree(RENDERERS, work)
            shutil.copy(RENDERERS.parent / "ASMessageBubble.tsx", Path(temp))
            build.patch_ask_user(work)
            build.patch_ask_user(work)  # a second build changes nothing
            index = (work / "index.tsx").read_text()
            self.assertEqual(index.count("import { AskUserRenderer } from './AskUserRenderer';"), 1)
            self.assertEqual(index.count("\tAskUser: AskUserRenderer,"), 1)
            renderer = (work / "AskUserRenderer.tsx").read_text()
            bubble = (Path(temp) / "ASMessageBubble.tsx").read_text()
        # The closed "Called N tools" group no longer hides an AskUser call.
        self.assertEqual(bubble.count("an AskUser question is never in a closed group"), 1)
        group = bubble[bubble.index("case 'tool_call_group'"):]
        self.assertLess(group.index("pair.call.name === 'AskUser'"), group.index("<Collapsible"))
        # The question and the options are on the row, not in the closed body.
        header = renderer[renderer.index("renderHeader"):renderer.index("renderBody")]
        for part in ("question", "<AskOptions", "click an option", "type in this chat"):
            self.assertIn(part, header)

    def test_the_options_are_buttons_that_use_the_chat_answer_route(self):
        code = build.ASK_USER_RENDERER
        # Each option is a button; a click sends it through the Send now route.
        self.assertIn("<button", code)
        self.assertIn("composerApi", code)
        self.assertIn(".steer(askTarget.sessionId, askTarget.agentId", code)
        # After a click the buttons are off and the choice shows.
        self.assertIn("disabled={!live}", code)
        self.assertIn("You chose:", code)
        # Keys 1-9 answer, but not while the owner types in a field.
        self.assertIn("/^[1-9]$/", code)
        self.assertIn("TEXTAREA", code)
        # A question with no options shows no buttons and keeps the typed hint.
        self.assertIn("options.length > 0 &&", code)
        self.assertIn("'To answer, type in this chat and press Enter.'", code)

    @unittest.skipUnless((RENDERERS.parents[2] / "pages/chat/ChatViewport.tsx").is_file(), "no viewport")
    def test_patch_11_tells_the_renderer_which_session_the_chat_shows(self):
        with tempfile.TemporaryDirectory() as temp:
            src = Path(temp) / "src"
            for rel in ("components/chat/tool-renderers", "pages/chat"):
                shutil.copytree(RENDERERS.parents[2] / rel, src / rel)
            shutil.copy(RENDERERS.parent / "ASMessageBubble.tsx", src / "components/chat")
            work = src / "components/chat/tool-renderers"
            build.patch_ask_user(work)
            build.patch_ask_user(work)
            viewport = (src / "pages/chat/ChatViewport.tsx").read_text()
        self.assertEqual(viewport.count("setAskTarget(agentId, sessionId)"), 1)
        self.assertEqual(viewport.count("import { setAskTarget }"), 1)


class AskUserAnswerRouteTest(unittest.TestCase):
    def test_a_clicked_option_text_answers_the_open_question_once(self):
        book = questions.QuestionBook()
        question = book.ask("s1", "agent", "Which body?", ["Male", "Female"])
        # The click sends the option text through the chat route (composer.py),
        # which calls BOOK.answer: the first answer wins, a second one is closed.
        self.assertEqual(book.answer(question.tag, "Female", "web UI chat"), "answered")
        self.assertEqual(book.answer(question.tag, "Male", "web UI chat"), "closed")
        self.assertEqual(question.answer, "Female")


class AskUserToolTest(unittest.IsolatedAsyncioTestCase):
    async def test_the_owner_answer_returns_and_a_timeout_says_so(self):
        book = questions.QuestionBook()
        tool = questions.make_tool("agent", "s1", book=lambda: book, timeout=5)
        task = asyncio.create_task(tool._func("Which body?", ["Male", "Female"]))
        await asyncio.sleep(0.05)
        question = book.open_for_session("s1")
        self.assertEqual(book.answer(question.tag, "2", "web UI chat"), "answered")
        self.assertIn("Female (option 2)", await task)

        quick = questions.make_tool("agent", "s2", book=lambda: book, timeout=0.05)
        text = await quick._func("Still there?")
        self.assertIn("No answer came", text)
        self.assertIsNone(book.open_for_session("s2"))  # the timeout closes the question

    async def _ask_and_render(self, *args):
        book = questions.QuestionBook()
        tool = questions.make_tool("agent", "s1", book=lambda: book, timeout=5)
        task = asyncio.create_task(tool._func(*args))
        await asyncio.sleep(0.05)
        item = book.open_for_session("s1")
        shown = questions.render(item)
        book.answer(item.tag, "ok", "web UI chat")
        await task
        return shown

    async def test_context_is_shown_with_options(self):
        shown = await self._ask_and_render("Publish now?", ["Publish", "Wait"], "Draft line 1\nDraft line 2")
        self.assertIn("Publish now?\n\nDraft line 1\nDraft line 2", shown)
        self.assertIn("1. Publish", shown)

    async def test_context_is_shown_without_options(self):
        shown = await self._ask_and_render("Publish now?", None, "Draft line 1\nDraft line 2")
        self.assertIn("Publish now?\n\nDraft line 1\nDraft line 2", shown)

    async def test_a_long_draft_is_not_cut(self):
        draft = "x" * 2000 + "\n" + "y" * 2000
        shown = await self._ask_and_render("Publish now?", ["Yes"], draft)
        self.assertIn(draft, shown)

    def test_the_docstring_says_context_is_shown(self):
        tool = questions.make_tool("a", "s")
        doc = json.dumps(tool.input_schema)
        self.assertNotIn("Not shown", doc)
        self.assertIn("show it in full under the question", doc.replace("\\n", " "))


if __name__ == "__main__":
    unittest.main()
