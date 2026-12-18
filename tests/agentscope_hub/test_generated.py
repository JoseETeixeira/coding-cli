"""Generated files: detection, copies, the file route and the chat stream."""
import asyncio
import json
import os
from pathlib import Path
import tempfile
import time
import types
import unittest
from unittest.mock import patch

from agentscope.message import DataBlock, URLSource
from agentscope.model import ChatResponse
from agentscope_hub import cli_models as cm, generated


class GeneratedTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.work = self.root / "work dir"
        self.work.mkdir()
        p = patch.object(generated, "GENERATED", self.root / "state" / "generated")
        p.start()
        self.addCleanup(p.stop)

    def make(self, name: str, data: bytes = b"\x89PNG data", age: float = 0.0) -> Path:
        path = self.work / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        if age:
            past = time.time() - age
            os.utime(path, (past, past))
        return path

    def test_candidates_find_quoted_bare_json_and_directory_paths(self):
        files, dirs = generated.candidates([
            {"file_path": "/a b/one.png", "content": "x"},
            'python make.py --out "/x y/two.glb" && cp three.webp /tmp/out/',
            json.dumps({"images": [{"path": "/r/four.jpeg"}]}),
            "Saved renders/five.mp4. Done",
            "ls *.png",
        ])
        for name in ("/a b/one.png", "/x y/two.glb", "three.webp", "/r/four.jpeg", "renders/five.mp4"):
            self.assertIn(name, files)
        self.assertNotIn("*.png", files)
        self.assertIn("/tmp/out", dirs)

    def test_paths_with_spaces(self):
        files, dirs = generated.candidates([
            "Saved /home/u/Hollow Covenant/art/key art.png and more",
            r"cp a.png /home/u/My\ Renders/b.png",
            'cd "/home/u/Work Dir/renders" && ls',
        ])
        self.assertIn("/home/u/Hollow Covenant/art/key art.png", files)
        self.assertIn("/home/u/My Renders/b.png", files)
        self.assertIn("/home/u/Work Dir/renders", dirs)

    async def test_new_files_show_once_per_version_and_old_files_never(self):
        watch = generated.FileWatch()
        self.make("old.png", age=60)
        watch.start("call-1", {"command": "python gen.py"})
        new = self.make("sub/new.png")
        blocks = await watch.finish("call-1", f"wrote {new} and old.png", str(self.work), time.time())
        self.assertEqual([b.name for b in blocks], [str(new)])
        block = blocks[0]
        self.assertIsInstance(block.source, URLSource)
        self.assertEqual(block.source.media_type, "image/png")
        copy = Path(block.source.url.path)
        self.assertTrue(copy.is_file())
        self.assertIn(generated.GENERATED.resolve(), copy.parents)

        # The same version again: not shown. A new version: a new copy.
        watch.start("call-2", {"file_path": str(new)})
        self.assertEqual(await watch.finish("call-2", "ok", str(self.work), time.time()), [])
        watch.start("call-3", {"file_path": str(new)})
        new.write_bytes(b"\x89PNG version two")
        later = time.time() + 5
        os.utime(new, (later, later))
        again = await watch.finish("call-3", "ok", str(self.work), time.time())
        self.assertEqual(len(again), 1)
        self.assertNotEqual(again[0].source.url, block.source.url)
        self.assertEqual(copy.read_bytes(), b"\x89PNG data")  # the first copy keeps the first version

    async def test_named_directory_is_listed_and_relative_paths_resolve(self):
        watch = generated.FileWatch()
        watch.start("c", {"command": f'blender -b -P export.py -- "{self.work}/renders"'})
        (self.work / "renders").mkdir()
        frame = self.make("renders/frame_0001.png")
        model = self.make("char.glb", b"glTF....")
        blocks = await watch.finish("c", "exported char.glb", str(self.work), time.time())
        self.assertEqual(sorted(b.name for b in blocks), sorted([str(frame), str(model)]))
        self.assertEqual({b.source.media_type for b in blocks}, {"image/png", "model/gltf-binary"})

    async def test_gltf_copy_takes_its_relative_resources(self):
        self.make("m/tex/albedo.png", age=60)
        self.make("m/mesh.bin", b"\0" * 16, age=60)
        gltf = self.make("m/model.gltf", json.dumps({
            "buffers": [{"uri": "mesh.bin"}],
            "images": [{"uri": "tex/albedo.png"}, {"uri": "../secret.png"}, {"uri": "data:image/png;base64,AA"}],
        }).encode())
        self.make("secret.png", age=60)
        watch = generated.FileWatch()
        watch.start("c", {"file_path": str(gltf)})
        blocks = await watch.finish("c", "", str(self.work), time.time())
        folder = Path(blocks[0].source.url.path).parent
        self.assertTrue((folder / "mesh.bin").is_file())
        self.assertTrue((folder / "tex" / "albedo.png").is_file())
        self.assertFalse((folder.parent / "secret.png").exists())
        self.assertEqual(generated.served(str(folder / "mesh.bin")), folder / "mesh.bin")

    def test_served_allows_only_complete_copies_in_the_generated_folder(self):
        copy = generated.snapshot(self.make("a.png"))
        self.assertEqual(generated.served(str(copy)), copy.resolve())
        self.assertEqual(generated.served(str(copy).lstrip("/")), copy.resolve())
        self.assertIsNone(generated.served(str(self.work / "a.png")))
        self.assertIsNone(generated.served(str(copy.parent / ".." / ".." / ".." / "work dir" / "a.png")))
        staging = generated.GENERATED / ".partial" / "b.png"
        staging.parent.mkdir(parents=True)
        staging.write_bytes(b"x")
        self.assertIsNone(generated.served(str(staging)))
        text = generated.GENERATED / "notes.txt"
        text.write_text("x")
        self.assertIsNone(generated.served(str(text)))


class ClaudeStreamTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        for target, name, value in ((cm, "STATE_DIR", self.root), (cm, "RUN_DIR", self.root / "run"),
                                    (generated, "GENERATED", self.root / "generated")):
            p = patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.session = cm.ClaudeSession("one")
        self.session.launch = ("", str(self.root))
        self.model = cm.ClaudeCodeChatModel(credential=cm.ClaudeCodeCredential(), model="claude-opus-5-5")

    async def test_tool_result_puts_the_file_between_activity_blocks(self):
        image = self.root / "out.png"

        async def feed():
            rows = [
                {"type": "assistant", "message": {"id": "m1", "content": [
                    {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "python gen.py"}}]}},
            ]
            for row in rows:
                await self.session.inbox.put(("event", self.session.generation, row))
            await asyncio.sleep(0.05)
            image.write_bytes(b"\x89PNG")
            for row in [
                {"type": "user", "message": {"content": [
                    {"type": "tool_result", "tool_use_id": "t1", "content": [{"type": "text", "text": f"saved {image}"}]}]}},
                {"type": "assistant", "message": {"id": "m2", "content": [{"type": "text", "text": "Done."}]}},
                {"type": "result", "subtype": "success", "usage": {}},
            ]:
                await self.session.inbox.put(("event", self.session.generation, row))

        task = asyncio.create_task(feed())
        chunks = [chunk async for chunk in self.session._stream_turn(self.model)]
        await task
        kinds = [type(b).__name__ for c in chunks for b in c.content]
        self.assertEqual(kinds, ["ThinkingBlock", "DataBlock", "TextBlock"])
        data = next(b for c in chunks for b in c.content if isinstance(b, DataBlock))
        self.assertEqual(data.name, str(image))
        # The file is in a chunk of its own, so the agent streams it as a whole block.
        self.assertTrue(any(c.content == [data] for c in chunks))

    async def test_subagent_calls_count_and_agentscope_tools_do_not(self):
        image = self.root / "sub.webp"
        image.write_bytes(b"RIFF")
        other = self.root / "team.png"
        other.write_bytes(b"\x89PNG")
        rows = [
            {"type": "assistant", "parent_tool_use_id": "task", "message": {"id": "s", "content": [
                {"type": "tool_use", "id": "s1", "name": "Write", "input": {"file_path": str(image)}}]}},
            {"type": "user", "parent_tool_use_id": "task", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "s1", "content": "ok"}]}},
            {"type": "assistant", "message": {"id": "a", "content": [
                {"type": "tool_use", "id": "a1", "name": "mcp__agentscope__TeamSay",
                 "input": {"message": f"see {other}"}}]}},
            {"type": "result", "subtype": "success", "usage": {}},
        ]
        for row in rows:
            await self.session.inbox.put(("event", self.session.generation, row))
        # The Write start is the event time. The file is older by less than the slack.
        chunks = [chunk async for chunk in self.session._stream_turn(self.model)]
        names = [b.name for c in chunks for b in c.content if isinstance(b, DataBlock)]
        self.assertEqual(names, [str(image)])


class AgentStreamTest(unittest.IsolatedAsyncioTestCase):
    async def test_url_data_block_closes_open_streams_and_streams_whole(self):
        from agentscope.event import EventType
        from agentscope_hub.service import CLIAgent

        agent = object.__new__(CLIAgent)
        agent.__dict__["state"] = types.SimpleNamespace(reply_id="r1")
        block = DataBlock(id="d1", name="/w/out.glb",
                          source=URLSource(url="file:///s/generated/x/out.glb", media_type="model/gltf-binary"))
        ids = {"text": None, "thinking": "th1", "tools": [], "data": []}
        with patch.object(type(agent), "state", property(lambda self: self.__dict__["state"]), create=True):
            events = [e async for e in agent._convert_chat_response_to_event(
                ids, ChatResponse(content=[block], is_last=False))]
        self.assertEqual([e.type for e in events], [EventType.THINKING_BLOCK_END, EventType.DATA_BLOCK_START,
                                                    EventType.DATA_BLOCK_DELTA, EventType.DATA_BLOCK_END])
        self.assertIsNone(ids["thinking"])
        self.assertEqual(events[1].name, "/w/out.glb")
        self.assertEqual(events[2].url, "file:///s/generated/x/out.glb")



if __name__ == "__main__":
    unittest.main()
