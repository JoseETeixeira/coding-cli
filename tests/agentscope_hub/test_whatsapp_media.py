"""Media with the WhatsApp completion notices (whatsapp_media.py and its use in whatsapp_bridge.py).

ffmpeg and ffprobe are fakes here: no conversion runs and no WhatsApp message goes out.
"""
import asyncio
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from agentscope_hub import questions, whatsapp_media as wm
from agentscope_hub.whatsapp_bridge import PREFIX, Bridge, SessionInfo, Settings, Store, Watcher

MB = 1024 * 1024


class FakeRun:
    """A fake subprocess.run for ffmpeg and ffprobe. Each ffmpeg call writes its output file."""

    def __init__(self, sizes=None, fail=False, codec="h264"):
        self.sizes = list(sizes or [])
        self.fail = fail
        self.codec = codec
        self.calls = []

    def __call__(self, args, **kwargs):
        self.calls.append(list(args))
        if args[0].endswith("ffprobe"):
            return subprocess.CompletedProcess(args, 0, stdout=self.codec + "\n", stderr="")
        if self.fail:
            return subprocess.CompletedProcess(args, 1, stdout=b"", stderr=b"bad input")
        size = self.sizes.pop(0) if self.sizes else 1000
        Path(args[-1]).write_bytes(b"x" * size)
        return subprocess.CompletedProcess(args, 0, stdout=b"", stderr=b"")

    def ffmpeg_calls(self):
        return [call for call in self.calls if call[0].endswith("ffmpeg")]


def which(name):
    return f"/usr/bin/{name}"


class Home(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="as-wa-media-")
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.home = root / "home"
        self.outside = root / "outside"
        for folder in ("game/captures", "game/concept", "work/blender", ".config/agentscope-hub/whatsapp", ".ssh"):
            (self.home / folder).mkdir(parents=True)
        self.outside.mkdir()

    def file(self, rel, size=10, age=0.0, root=None):
        path = (root or self.home) / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * size)
        when = time.time() - age
        os.utime(path, (when, when))
        return path


class MediaLineTests(unittest.TestCase):
    def test_forms_of_the_line(self):
        cases = {
            "Done.\nMedia: /a/b.png, /a/c.mp4\n": ["/a/b.png", "/a/c.mp4"],
            "**Media:** `/a/b.png`, `/a/c.mp4`.": ["/a/b.png", "/a/c.mp4"],
            "- Media: `~/x.png`": ["~/x.png"],
            "Media: /old.png\nmore\nmedia: /new.png": ["/new.png"],
            "Media: none": ["none"],
            "Media:": [],
        }
        for report, expected in cases.items():
            with self.subTest(report):
                self.assertEqual(wm.media_line(report), expected)

    def test_no_line(self):
        self.assertIsNone(wm.media_line("The social media plan is done.\nSee /a/b.png"))
        self.assertEqual(wm.cited("See /a/b.png and `/c/d.MP4`, also (/e/f.webp). Not /g/h.py or x.png"),
                         ["/a/b.png", "/c/d.MP4", "/e/f.webp"])


class ChoiceTests(Home):
    def test_media_line_wins_and_keeps_its_order(self):
        a = self.file("game/captures/a.png", age=50)
        b = self.file("game/captures/b.png", age=10)
        clip = self.file("game/captures/walk.webm")
        report = f"Cited {self.home}/game/captures/other.png\nMedia: {a}, {b}, {clip}"
        choice = wm.choose(report, home=self.home)
        self.assertEqual(choice.source, "media_line")
        self.assertEqual(choice.images, [a.resolve(), b.resolve()])
        self.assertEqual(choice.videos, [clip.resolve()])

    def test_a_media_line_with_no_usable_path_sends_nothing(self):
        cited = self.file("game/captures/cited.png")
        choice = wm.choose(f"See {cited}\nMedia: none, /missing/x.png", home=self.home)
        self.assertTrue(choice.empty())
        self.assertEqual(choice.refused, ["none", "x.png"])

    def test_fallback_newest_first_with_limits(self):
        stills = [self.file(f"game/captures/s{i}.png", age=100 - i) for i in range(6)]
        clips = [self.file("game/captures/old.mp4", age=90), self.file("game/captures/new.gif", age=1)]
        report = "Results: " + " ".join(str(p) for p in stills + clips)
        choice = wm.choose(report, home=self.home)
        self.assertEqual(choice.source, "cited")
        self.assertEqual(choice.images, [p.resolve() for p in reversed(stills[2:])])  # 4 newest
        self.assertEqual(choice.videos, [clips[1].resolve()])  # 1 video, the newest (a gif)

    def test_concept_and_blender_paths_drop_when_a_native_capture_exists(self):
        native = self.file("game/captures/ingame.png", age=100)
        concept = self.file("game/concept/sheet.png")
        render = self.file("work/blender/render.png")
        choice = wm.choose(f"{concept} {render} {native}", home=self.home)
        self.assertEqual(choice.images, [native.resolve()])
        only = wm.choose(f"{concept}", home=self.home)
        self.assertEqual(only.images, [concept.resolve()])  # nothing native: kept, as the rule says

    def test_refused_paths(self):
        secret = self.file(".config/agentscope-hub/whatsapp/qr.png")
        key = self.file(".ssh/id.png")
        out = self.file("escape.png", root=self.outside)
        link = self.home / "game/captures/link.png"
        link.symlink_to(out)
        inner = self.home / "game/captures/inner.png"
        inner.symlink_to(self.file("game/captures/real.png"))
        fake = self.home / "game/captures/notes.png"
        fake.symlink_to(self.file("game/captures/notes.txt"))
        empty = self.file("game/captures/empty.png", size=0)
        missing = self.home / "game/captures/missing.png"
        report = "Media: " + ", ".join(str(p) for p in (secret, key, out, link, fake, empty, missing, inner, "/proc/x.png",
                                                       "relative/a.png"))
        choice = wm.choose(report, home=self.home)
        self.assertEqual(choice.images, [(self.home / "game/captures/real.png").resolve()])
        self.assertEqual(len(choice.refused), 9)
        self.assertFalse(any("/" in name for name in choice.refused))  # names only


class ConverterTests(Home):
    def converter(self, run):
        return wm.Converter(cache=Path(self.temp.name) / "cache", run=run, which=which)

    def test_small_png_and_h264_mp4_go_as_they_are(self):
        run = FakeRun()
        conv = self.converter(run)
        png = self.file("game/captures/a.png", size=100)
        mp4 = self.file("game/captures/a.mp4", size=100)
        self.assertEqual(conv.prepare_image(png), (png, False))
        self.assertEqual(conv.prepare_video(mp4), (mp4, False))
        self.assertEqual(run.ffmpeg_calls(), [])

    def test_large_or_webp_stills_scale_down_to_jpg(self):
        run = FakeRun(sizes=[1000, 1000])
        conv = self.converter(run)
        for still in (self.file("game/captures/big.png", size=6 * MB), self.file("game/captures/a.webp")):
            out, cached = conv.prepare_image(still)
            self.assertTrue(cached)
            self.assertEqual(out.suffix, ".jpg")
            self.assertEqual(out.parent, conv.cache)
        self.assertIn("scale='min(1920,iw)':-2", run.ffmpeg_calls()[0])
        self.assertEqual(os.stat(conv.cache).st_mode & 0o777, 0o700)

    def test_webm_gif_hevc_and_large_mp4_convert_to_short_mp4(self):
        clips = [self.file("game/captures/a.webm"), self.file("game/captures/a.gif"),
                 self.file("game/captures/big.mp4", size=17 * MB)]
        run = FakeRun()
        conv = self.converter(run)
        for clip in clips:
            out, cached = conv.prepare_video(clip)
            self.assertTrue(cached, clip.name)
            self.assertEqual(out.suffix, ".mp4")
        args = run.ffmpeg_calls()[0]
        for flag in (["-t", "60"], ["-c:v", "libx264"], ["-pix_fmt", "yuv420p"], ["-c:a", "aac"]):
            self.assertTrue(any(args[i:i + 2] == flag for i in range(len(args))), flag)
        self.assertIn("scale=-2:'min(720,trunc(ih/2)*2)'", args)
        hevc = FakeRun(codec="hevc")
        out, cached = self.converter(hevc).prepare_video(self.file("game/captures/hevc.mp4"))
        self.assertTrue(cached)

    def test_an_output_over_the_limit_tries_480p_then_gives_up(self):
        run = FakeRun(sizes=[17 * MB, 1000])
        conv = self.converter(run)
        out, cached = conv.prepare_video(self.file("game/captures/a.webm"))
        self.assertTrue(cached)
        self.assertIn("scale=-2:'min(480,trunc(ih/2)*2)'", run.ffmpeg_calls()[1])
        self.assertEqual(len(list(conv.cache.iterdir())), 1)  # the first, too large, output is gone
        run = FakeRun(sizes=[17 * MB, 17 * MB])
        self.assertEqual(self.converter(run).prepare_video(self.file("game/captures/b.webm")), (None, False))

    def test_ffmpeg_failure_or_absence(self):
        conv = self.converter(FakeRun(fail=True))
        self.assertEqual(conv.prepare_video(self.file("game/captures/a.webm")), (None, False))
        self.assertEqual(conv.prepare_image(self.file("game/captures/a.webp")), (None, False))
        self.assertEqual(list(conv.cache.iterdir()), [])
        none = wm.Converter(cache=conv.cache, run=FakeRun(), which=lambda name: None)
        self.assertEqual(none.prepare_video(self.file("game/captures/b.webm")), (None, False))

    def test_cleanup_by_age_and_size_and_discard_only_in_the_cache(self):
        conv = self.converter(FakeRun())
        cache = conv._dir()
        old = self.file("old.mp4", size=10, age=25 * 3600, root=cache)
        big1 = self.file("a.mp4", size=200, age=300, root=cache)
        big2 = self.file("b.mp4", size=200, age=200, root=cache)
        new = self.file("c.mp4", size=200, age=100, root=cache)
        self.assertEqual(conv.cleanup(limit=450), 2)
        self.assertFalse(old.exists())
        self.assertFalse(big1.exists())
        self.assertTrue(big2.exists() and new.exists())
        keep = self.file("game/captures/keep.mp4")
        conv.discard(keep)
        self.assertTrue(keep.exists())
        conv.discard(new)
        self.assertFalse(new.exists())


class BridgeMediaTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="as-wa-bridge-media-")
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.home = root / "home"
        (self.home / "game/captures").mkdir(parents=True)
        self.still = self.home / "game/captures/sword.png"
        self.still.write_bytes(b"png")
        self.clip = self.home / "game/captures/swing.webm"
        self.clip.write_bytes(b"webm")
        self.run = FakeRun()
        self.converter = wm.Converter(cache=root / "cache", run=self.run, which=which)
        self.settings = Settings()
        self.store = Store(root / "bridge.json")
        self.bridge = Bridge(None, self.store, settings=lambda: self.settings, book=lambda: questions.QuestionBook(),
                             converter=self.converter, choose=lambda report: wm.choose(report, home=self.home))
        self.info = SessionInfo("lead", "agent-manager", agent_name="manager", team_name="arms", leader=True)

    async def settle(self):
        for _ in range(20):
            await asyncio.sleep(0.01)
            if not self.bridge._tasks:
                return

    async def test_notice_then_stills_and_video_with_marked_captions(self):
        report = f"The sword is done.\n\nMedia: {self.still}, {self.clip}"
        self.assertTrue(await self.bridge.notify_turn(self.info, "team_report", "m1", report))
        await self.settle()
        texts = [item["text"] for item in self.bridge.outbox]
        self.assertIn("Team arms (manager) — the turn is done.", texts[0])
        media = [item for item in self.bridge.outbox if item.get("media")]
        self.assertEqual([m["media"]["kind"] for m in media], ["image", "video"])
        self.assertTrue(all(m["text"].startswith(f"{PREFIX} ") for m in media))
        self.assertIn("#s1 still 1/1: sword.png", media[0]["text"])
        self.assertIn("#s1 video: swing.webm", media[1]["text"])
        self.assertEqual(media[0]["media"]["path"], str(self.still.resolve()))  # sent as it is
        converted = Path(media[1]["media"]["path"])
        self.assertEqual(converted.parent, self.converter.cache)
        batch = await self.bridge.take(0)
        wire = [m for m in batch["messages"] if "media" in m]
        self.assertEqual(set(wire[1]["media"]), {"path", "kind", "name"})  # no cleanup path on the wire
        for message in batch["messages"]:
            self.bridge.sent(message["id"], f"wa-{message['id'][:6]}")
        self.assertFalse(converted.exists())  # the cache copy is deleted after the send
        self.assertTrue(self.still.exists())  # the original never is
        events = [(e["kind"], e["detail"]) for e in self.store.data["events"] if e["kind"] == "media"]
        self.assertEqual(events, [("media", "#s1 sword.png"), ("media", "#s1 swing.webm")])
        self.assertTrue(all(wa in self.store.sent_ids() for wa in [f"wa-{m['id'][:6]}" for m in wire]))

    async def test_failed_send_also_deletes_the_cache_copy(self):
        await self.bridge.notify_turn(self.info, "team_report", "m1", f"Media: {self.clip}")
        await self.settle()
        batch = await self.bridge.take(0)
        (media,) = [m for m in batch["messages"] if "media" in m]
        path = Path(media["media"]["path"])
        self.bridge.sent(media["id"], None, "MediaRefused")
        self.assertFalse(path.exists())
        self.assertEqual(self.store.data["events"][-1]["kind"], "send_failed")

    async def test_ffmpeg_failure_sends_the_path_and_the_link(self):
        self.run.fail = True
        await self.bridge.notify_turn(self.info, "team_report", "m1", f"Media: {self.clip}")
        await self.settle()
        last = self.bridge.outbox[-1]
        self.assertIsNone(last.get("media"))
        self.assertIn("could not be prepared", last["text"])
        self.assertIn(str(self.clip.resolve()), last["text"])
        self.assertIn("/chat/agent-manager/lead", last["text"])

    async def test_the_switch_and_a_report_without_media(self):
        self.settings.media = False
        await self.bridge.notify_turn(self.info, "team_report", "m1", f"Media: {self.still}")
        await self.settle()
        self.assertFalse(any(item.get("media") for item in self.bridge.outbox))
        self.settings.media = True
        await self.bridge.notify_turn(self.info, "team_report", "m2", "Only text. No capture.")
        await self.settle()
        self.assertFalse(any(item.get("media") for item in self.bridge.outbox))

    async def test_refused_media_makes_an_event_with_names_only(self):
        await self.bridge.notify_turn(self.info, "team_report", "m1", "Media: /etc/passwd.png")
        await self.settle()
        (event,) = [e for e in self.store.data["events"] if e["kind"] == "media_refused"]
        self.assertEqual(event["detail"], "#s1 passwd.png")

    async def test_plan_task_media_comes_from_the_task_description(self):
        class Port:
            def __init__(self, tasks):
                self.tasks = tasks

            def running_ids(self):
                return set()

            async def team_tasks(self, hours):
                return self.tasks

        self.bridge.port = Port([(self.info, [{"id": "1", "subject": "Sword", "state": "in_progress",
                                               "description": ""}])])
        watcher = Watcher(self.bridge, settle=0)
        await watcher.tick(now=100)
        self.bridge.port.tasks = [(self.info, [{"id": "1", "subject": "Sword", "state": "completed",
                                                "description": f"Media: {self.still}"}])]
        self.assertEqual(await watcher.tick(now=200), ["plan_task"])
        await self.settle()
        self.assertEqual([i["media"]["name"] for i in self.bridge.outbox if i.get("media")], ["sword.png"])

    def test_settings_keep_the_media_switch(self):
        from agentscope_hub import whatsapp_bridge as wb

        path = Path(self.temp.name) / "cfg" / "settings.json"
        self.assertTrue(wb.load_settings(path).media)
        self.assertFalse(wb.save_settings({"media": False}, path).media)
        self.assertFalse(wb.load_settings(path).media)
        self.assertFalse(wb.load_settings(path).public()["media"])


if __name__ == "__main__":
    unittest.main()
