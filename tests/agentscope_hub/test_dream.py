"""Dream writes a lesson to the skill the agent used, then names the sessions to remove."""
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from agentscope_hub import dream


WHEN = datetime(2026, 11, 5, 12, 0, tzinfo=timezone.utc)


def _tree(root: Path) -> None:
    skill = root / "skills" / "door" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("# Door\n\nOpen the door.\n", encoding="utf-8")
    guarded = root / "skills" / "karpathy-guidelines" / "SKILL.md"
    guarded.parent.mkdir(parents=True)
    guarded.write_text("# Guarded\n", encoding="utf-8")
    prompt = root / "prompts" / "execute-task.prompt.md"
    prompt.parent.mkdir(parents=True)
    prompt.write_text("# Execute\n\nDo the task.\n", encoding="utf-8")
    (root / "skills" / "generic-entry").mkdir(parents=True)
    (root / "skills" / "generic-entry" / "SKILL.md").write_text(
        "# Entry\n\nStart here.\n", encoding="utf-8")


def _run(root: Path, sessions, prompt="# Agent\n\nRead skills/generic-entry/SKILL.md.\n"):
    dreams = root / "dreams"
    return dream.run_dream("batman", prompt, sessions, root=root, dreams_dir=dreams, now=WHEN)


class DreamTests(unittest.TestCase):
    def test_a_correction_updates_the_skill_the_agent_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _tree(root)
            result = _run(root, [{
                "id": "s1", "name": "Door", "running": False,
                "messages": [
                    {"role": "user", "text": "Fix the door mesh.", "tools": []},
                    {"role": "assistant", "text": "I read the skill.",
                     "tools": ['{"path": "skills/door/SKILL.md"}']},
                    {"role": "user", "text": "Do not edit the agent file.", "tools": []},
                ],
            }])
            text = (root / "skills" / "door" / "SKILL.md").read_text(encoding="utf-8")
            self.assertIn("## Dream lessons", text)
            self.assertIn("2026-11-05: Do not edit the agent file.", text)
            self.assertEqual(result["updated"][0]["path"], "skills/door/SKILL.md")
            self.assertEqual(result["clear_ids"], ["s1"])
            self.assertTrue(Path(result["note"]).is_file())
            self.assertIn("Fix the door mesh.", Path(result["note"]).read_text(encoding="utf-8"))
            again = _run(root, [{
                "id": "s2", "name": "Door again", "running": False,
                "messages": [
                    {"role": "user", "text": "Fix the door mesh.", "tools": []},
                    {"role": "assistant", "text": "Done.",
                     "tools": ["skills/door/SKILL.md"]},
                    {"role": "user", "text": "Do not edit the agent file.", "tools": []},
                ],
            }])
            self.assertEqual(text.count("Do not edit the agent file."),
                             (root / "skills" / "door" / "SKILL.md").read_text(encoding="utf-8")
                             .count("Do not edit the agent file."))
            self.assertEqual(again["updated"], [])

    def test_a_lesson_lands_before_the_next_section(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _tree(root)
            path = root / "skills" / "door" / "SKILL.md"
            path.write_text("# T\n\n## Dream lessons\n\n- 2026-11-01: Old rule.\n\n## Other\n\nStay.\n",
                            encoding="utf-8")
            _run(root, [{
                "id": "s1", "name": "Door", "running": False,
                "messages": [
                    {"role": "user", "text": "Fix the hinge.", "tools": []},
                    {"role": "assistant", "text": "", "tools": ["skills/door/SKILL.md"]},
                    {"role": "user", "text": "Keep the hinge on the left.", "tools": []},
                ],
            }])
            text = path.read_text(encoding="utf-8")
            self.assertLess(text.index("Keep the hinge on the left."), text.index("## Other"))
            self.assertIn("Stay.", text)

    def test_a_workflow_prompt_receives_the_correction(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _tree(root)
            result = _run(root, [{
                "id": "s1", "name": "Task", "running": False,
                "messages": [
                    {"role": "user", "text": "Run the approved task.", "tools": []},
                    {"role": "assistant", "text": "I follow the prompt.",
                     "tools": ["prompts/execute-task.prompt.md"]},
                    {"role": "user", "text": "Always report the command output.", "tools": []},
                ],
            }])
            text = (root / "prompts" / "execute-task.prompt.md").read_text(encoding="utf-8")
            self.assertIn("Always report the command output.", text)
            self.assertEqual(result["updated"][0]["path"], "prompts/execute-task.prompt.md")

    def test_a_durable_rule_uses_the_agent_skill_when_no_file_was_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _tree(root)
            _run(root, [{
                "id": "s1", "name": "Rule", "running": False,
                "messages": [
                    {"role": "user", "text": "Always write the report before you stop.", "tools": []},
                ],
            }])
            text = (root / "skills" / "generic-entry" / "SKILL.md").read_text(encoding="utf-8")
            self.assertIn("Always write the report before you stop.", text)

    def test_a_running_session_stays_and_a_secret_is_not_a_lesson(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _tree(root)
            result = _run(root, [
                {"id": "live", "name": "Live", "running": True, "messages": [
                    {"role": "user", "text": "Always explode the database now.", "tools": ["skills/door/SKILL.md"]},
                ]},
                {"id": "idle", "name": "Idle", "running": False, "messages": [
                    {"role": "user", "text": "Always set token=abc and keep it.", "tools": ["skills/door/SKILL.md"]},
                    {"role": "user", "text": "Change the button color.", "tools": []},
                ]},
            ])
            door = (root / "skills" / "door" / "SKILL.md").read_text(encoding="utf-8")
            self.assertNotIn("explode", door)
            self.assertNotIn("token=abc", door)
            self.assertNotIn("token=abc", Path(result["note"]).read_text(encoding="utf-8"))
            self.assertIn("Change the button color.", door)
            self.assertEqual(result["kept"], ["live"])
            self.assertEqual(result["clear_ids"], ["idle"])
            guarded = (root / "skills" / "karpathy-guidelines" / "SKILL.md").read_text(encoding="utf-8")
            self.assertEqual(guarded, "# Guarded\n")

    def test_a_path_trick_does_not_leave_the_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _tree(root)
            outside = root.parent / "evil-skill"
            result = _run(root, [{
                "id": "s1", "name": "Trick", "running": False,
                "messages": [
                    {"role": "assistant", "text": "", "tools": ["skills/../../evil/SKILL.md"]},
                    {"role": "user", "text": "Do not follow this path.", "tools": []},
                ],
            }], prompt="No skill path here.\n")
            self.assertFalse(outside.exists())
            self.assertEqual(result["updated"], [])
            self.assertIn("Do not follow this path.", result["noted"])

    def test_no_idle_session_writes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _tree(root)
            result = _run(root, [{"id": "live", "name": "Live", "running": True, "messages": []}])
            self.assertEqual(result["status"], "running")
            self.assertIsNone(result["note"])
            self.assertEqual(result["clear_ids"], [])

    def test_message_pages_come_back_oldest_first(self):
        class Page:
            def __init__(self, id, role, text, tools=""):
                self.id = id
                self.role = role
                self.content = [{"type": "text", "text": text}]
                if tools:
                    self.content.append({"type": "tool_call", "input": tools})

            def get_text_content(self):
                return "\n".join(block["text"] for block in self.content if block["type"] == "text")

        class Storage:
            def __init__(self):
                self.calls = 0

            async def list_messages(self, user, session, limit=50, before=None, **kwargs):
                self.calls += 1
                if before is None:
                    return [Page("m2", "assistant", "second", "skills/door/SKILL.md")], True
                return [Page("m1", "user", "first")], False

        import asyncio
        messages = asyncio.run(dream.load_messages(Storage(), "owner", "s1"))
        self.assertEqual([item["text"] for item in messages], ["first", "second"])
        self.assertEqual(messages[1]["tools"], ["skills/door/SKILL.md"])

    def test_stop_cli_drops_only_the_idle_session_files(self):
        import asyncio

        class Session:
            def __init__(self, key, in_turn, folder: Path):
                self.key = key
                self.in_turn = in_turn
                self.stopped = False
                self.state_path = folder / "cli-sessions" / "state.json"
                self.files_dir = folder / "cli-sessions" / "files"
                self.state_path.parent.mkdir(parents=True)
                self.state_path.write_text("{}", encoding="utf-8")
                self.files_dir.mkdir()
                (self.files_dir / "a.txt").write_text("a", encoding="utf-8")

            async def stop_process(self, grace=1.0):
                self.stopped = True

        class Registry:
            def __init__(self, sessions):
                self.sessions = sessions

        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            idle = Session("s1:batman", False, folder)
            live = Session("s2:batman", True, folder / "live")
            registry = Registry({"a": idle, "b": live})
            stopped = asyncio.run(dream.stop_cli(registry, {"s1"}))
            self.assertEqual(stopped, ["s1"])
            self.assertTrue(idle.stopped)
            self.assertFalse(idle.state_path.exists())
            self.assertFalse(live.stopped)
            self.assertTrue(live.state_path.exists())
            self.assertNotIn("a", registry.sessions)



class CountMessagesTests(unittest.TestCase):
    """The Dream gate compares the event log with every hub message, with no cap."""

    def test_count_has_no_cap_and_skips_repeated_ids(self):
        import asyncio
        from types import SimpleNamespace

        rows = [SimpleNamespace(id=f"m{n:05d}") for n in range(2500)]

        class Storage:
            async def list_messages(self, user_id, session_id, limit=200, before=None):
                end = len(rows) if before is None else int(before[1:])
                start = max(0, end - limit)
                # One repeated row at each page border, as a cursor can give.
                page = rows[start:min(end + 1, len(rows))]
                return page, start > 0

        self.assertEqual(asyncio.run(dream.count_messages(Storage(), "owner", "s1")), 2500)

    def test_count_of_an_empty_session_is_zero(self):
        import asyncio

        class Storage:
            async def list_messages(self, user_id, session_id, limit=200, before=None):
                return [], False

        self.assertEqual(asyncio.run(dream.count_messages(Storage(), "owner", "s1")), 0)


if __name__ == "__main__":
    unittest.main()
