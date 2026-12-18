"""Owner request, 2026-11-19: less prompt context, start fresh for a new
task, and an explicit model and effort for each spawned member."""
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import jinja2

from agentscope.app._tool import AgentCreate, TeamCreate
from agentscope.app.message_bus import InMemoryMessageBus
from agentscope.app.storage import AgentData, AgentRecord, AsyncSQLAlchemyStorage, ChatModelConfig, SessionConfig
from agentscope.message import SystemMsg, ToolResultState, UserMsg
from agentscope.tool._toolkit import DEFAULT_SKILL_INSTRUCTION

from agentscope_hub import cascade, cli_models as cm, role_models, session_policy, skill_block, sync
from agentscope_hub.service import TEMPLATES

CODING_CLI = Path(__file__).resolve().parents[2]
WORKSPACE_SKILLS = "/state/workspaces/ws/skills/ws"


def rendered_block(names_and_descriptions):
    skills = [SimpleNamespace(name=n, description=d, dir=f"{WORKSPACE_SKILLS}/{n}") for n, d in names_and_descriptions]
    return jinja2.Template(DEFAULT_SKILL_INSTRUCTION).render(skills=skills, skill_viewer="Skill")


def coding_cli_skills():
    found = []
    for path in sorted((CODING_CLI / "skills").glob("*/SKILL.md")):
        meta, _ = sync.front_matter(path.read_text(encoding="utf-8"))
        found.append((meta.get("name") or path.parent.name, meta.get("description") or "x" * 400))
    return found


class SkillBlockTests(unittest.TestCase):
    def setUp(self):
        self.block = rendered_block([("generic-entry", "d" * 500), ("caveman", "c" * 300),
                                     ("generic-entry (2)", "copy" * 100), ("x-posts", "x" * 200)])

    def test_a_legacy_block_only_exposes_the_entrypoint(self):
        out = skill_block.compact(self.block)
        self.assertIn("/skills/generic-entry/SKILL.md", out)
        self.assertNotIn("<description>", out)
        self.assertNotIn("caveman", out)
        self.assertNotIn("x-posts", out)
        self.assertLess(len(out), 180)

    def test_compact_keeps_the_rest_of_the_prompt(self):
        system = "head\n" + self.block + "<workspace>tail</workspace>"
        out = skill_block.compact(system)
        self.assertTrue(out.startswith("head\n<agent-skills>"))
        self.assertTrue(out.endswith("<workspace>tail</workspace>"))
        self.assertEqual(skill_block.compact("no block"), "no block")

    def test_a_rendered_member_prompt_is_under_12_kb(self):
        template = TEMPLATES[0].system_prompt_template.format(
            member_name="hub", team_name="context-diet", leader_name="manager",
            team_description="Cut the context." * 20, member_description="Changes the hub code." * 5)
        workspace = "<workspace>" + "w" * 1600 + "</workspace>"
        skills = coding_cli_skills()
        system = "\n".join([template, rendered_block(skills), workspace]) + "\n\n" + cm.BRIDGE_NOTE
        full = len(system.encode())
        lean = len(skill_block.compact(system).encode())
        self.assertLess(lean, 12_000, (full, lean))
        self.assertLess(lean * 2, full)


class CallTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="as-diet-")
        self.addCleanup(self.temp.cleanup)
        for name in ("RUN_DIR", "STATE_DIR"):
            change = patch.object(cm, name, Path(self.temp.name) / name)
            change.start()
            self.addCleanup(change.stop)
        # The live Codex state (a held plan or API step) must not refuse these turns.
        change = patch.object(cm.codex_api, "STATE_FILE", Path(self.temp.name) / "codex-api-state.json")
        change.start()
        self.addCleanup(change.stop)
        self.registry = cm.Registry()
        change = patch.object(cm, "REGISTRY", self.registry)
        change.start()
        self.addCleanup(change.stop)
        self.session = self.registry.get("chat-1:manager", cm.CodexSession)
        self.addAsyncCleanup(self.session.close)
        self.model = SimpleNamespace(binding={"session_id": "chat-1"}, cwd=lambda: self.temp.name)
        self.system = SystemMsg(name="system", content="Prompt\n" + rendered_block(coding_cli_skills()))

    async def _turn(self, text):
        seen = {}

        async def start_turn(model, turn, system, starting):
            seen.update(turn=turn, system=system, starting=starting)

        async def stream(model):
            self.session.in_turn = False
            yield cm.Activity().text("ok")

        with patch.object(self.session, "start_turn", start_turn), patch.object(self.session, "stream", stream):
            out = await self.session.call(self.model, [self.system, UserMsg(name="user", content=text)], None, None)
            chunks = [chunk async for chunk in out]
        text = "".join(b.text for c in chunks for b in c.content if hasattr(b, "text"))
        return seen, text

    async def test_the_cli_gets_the_short_skill_block(self):
        seen, _ = await self._turn("Fix the door.")
        self.assertIn("<agent-skills>", seen["system"])
        self.assertNotIn("<description>", seen["system"])
        self.assertLess(len(seen["system"]), 6000)

    async def test_owner_clear_ends_every_native_session_of_the_chat(self):
        self.session.data["native_id"] = "thread-old"
        claude = self.registry.get("chat-1:manager", cm.ClaudeSession)
        self.addAsyncCleanup(claude.close)
        claude.data["native_id"] = "claude-old"
        agy_file = Path(cm.STATE_DIR) / "cli-sessions" / f"agy-{self.session.digest}.json"
        agy_file.parent.mkdir(parents=True, exist_ok=True)
        agy_file.write_text(json.dumps({"native_id": "agy-old", "native_ids": {"m": "agy-old"}, "seen": []}))
        seen, text = await self._turn("/clear")
        self.assertEqual(seen, {})  # the command did not reach the CLI
        self.assertEqual(text, cm.CLEAR_REPLY)
        self.assertIsNone(self.session.data["native_id"])
        self.assertIsNone(claude.data["native_id"])
        agy = json.loads(agy_file.read_text())
        self.assertIsNone(agy["native_id"])
        self.assertNotIn("native_ids", agy)
        self.assertEqual(set(agy["seen"]), set(self.session.data["seen"]))
        self.assertFalse(Path(cm.STATE_DIR, "cli-sessions", f"grok-{self.session.digest}.json").exists())
        self.assertEqual(self.registry.runs.active, 0)
        seen, _ = await self._turn("Next task.")
        self.assertTrue(seen["starting"])
        self.assertNotIn("/clear", seen["turn"].text)

    def test_only_an_exact_clear_is_the_command(self):
        self.assertTrue(cm.owner_clear(cm.TurnInput(text=" /clear\n")))
        self.assertTrue(cm.owner_clear(cm.TurnInput(
            text="<earlier-conversation>\nuser: x\n</earlier-conversation>\n/clear")))
        self.assertFalse(cm.owner_clear(cm.TurnInput(text="/clear the cache")))
        self.assertFalse(cm.owner_clear(cm.TurnInput(text="/clear", images=[("image/png", "x")])))


class SameTaskTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="as-same-")
        self.addCleanup(self.temp.cleanup)
        change = patch.object(cm, "STATE_DIR", Path(self.temp.name))
        change.start()
        self.addCleanup(change.stop)
        with sqlite3.connect(Path(self.temp.name) / "agentscope.db") as con:
            con.execute("create table sessions (id text, source text)")
            con.execute("insert into sessions values ('member-session', 'team')")
        self.session = cm.ClaudeSession("member:code")
        self.addAsyncCleanup(self.session.close)
        self.session.data["native_id"] = "old-conversation"
        self.model = SimpleNamespace(binding={"session_id": "member-session"})

    def turn(self, *bodies):
        return cm.TurnInput(text="\n".join(f'<agentscope-notice from="team / manager">\n<team-message from="manager">'
                                           f"\n{b}\n</team-message>\n</agentscope-notice>" for b in bodies))

    async def test_a_same_task_follow_up_keeps_the_conversation(self):
        for body in ("same-task\nFix the failing test.", "  Same-Task  \nDelete your scratch files."):
            self.assertFalse(await self.session._clear_new_member_task(self.model, self.turn(body)))
        self.assertEqual(self.session.data["native_id"], "old-conversation")

    async def test_an_unmarked_message_is_a_new_task(self):
        for turn in (self.turn("New task: same-task is not on the first line."),
                     self.turn("same-task\nfix", "A second message, a new task.")):
            self.session.data["native_id"] = "old-conversation"
            self.assertTrue(await self.session._clear_new_member_task(self.model, turn))
            self.assertIsNone(self.session.data["native_id"])


class RoleDefaultTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        change = patch.object(cascade, "FILE", Path(self.temp.name) / "provider-cascade.json")
        change.start()
        self.addCleanup(change.stop)
        self.storage = await AsyncSQLAlchemyStorage(
            url=f"sqlite+aiosqlite:///{self.temp.name}/test.db").__aenter__()
        self.addAsyncCleanup(self.storage.aclose)
        self.bus = await InMemoryMessageBus().__aenter__()
        self.addAsyncCleanup(self.bus.aclose)

    async def team(self, credentials):
        ids = {}
        for cred in credentials:
            ids[cred.type] = await self.storage.upsert_credential("owner", cred)
        parent = ChatModelConfig(type="claude_code_cli_credential", credential_id=ids["claude_code_cli_credential"],
                                 model="claude-opus-5-5", model_class="claude_code_cli",
                                 parameters={"effort": "xhigh", "workdir": self.temp.name})
        leader = AgentRecord(user_id="owner", data=AgentData(name="manager", system_prompt="Fixture"))
        await self.storage.upsert_agent("owner", leader)
        session = await self.storage.upsert_session("owner", leader.id, SessionConfig(
            workspace_id="ws", chat_model_config=parent, fallback_chat_model_config=parent))
        kwargs = dict(storage=self.storage, message_bus=self.bus,
                      workspace_manager=SimpleNamespace(assign_workspace_id=AsyncMock(return_value="ws")),
                      user_id="owner", session_id=session.id, agent_id=leader.id)
        await TeamCreate(**kwargs)(name="fixture", description="Test team")

        class Create(AgentCreate):
            pass

        role_models.install(Create)
        return Create(**kwargs, sub_agent_templates={t.type: t for t in TEMPLATES}), parent

    async def worker(self, name):
        team = (await self.storage.list_teams("owner"))[0]
        agents = [await self.storage.get_agent("owner", m.agent_id) for m in team.data.members]
        agent = next(a for a in agents if a.data.name == name)
        return (await self.storage.list_sessions("owner", agent.id))[0]

    async def test_an_omitted_selection_gets_the_role_default_and_keeps_the_cascade(self):
        create, _ = await self.team((cm.ClaudeCodeCredential(), cm.CodexCredential(), cm.GrokCredential()))
        for role, (provider, model, effort) in role_models.ROLE_DEFAULTS.items():
            result = await create(name=role, description="fixture", prompt="fixture", subagent_type=role)
            self.assertNotEqual(result.state, ToolResultState.ERROR, result)
            config = (await self.worker(role)).config
            chosen = config.chat_model_config
            self.assertEqual((chosen.type, chosen.model, chosen.parameters["effort"]), (provider, model, effort))
            self.assertEqual(config.provider_cascade[0].model, model)
            self.assertGreater(len(config.provider_cascade), 1)
            self.assertNotEqual(cascade.provider_key(config.fallback_chat_model_config.type),
                                cascade.provider_key(chosen.type))

    async def test_an_explicit_choice_wins_and_default_type_inherits(self):
        create, parent = await self.team((cm.ClaudeCodeCredential(), cm.CodexCredential(), cm.GrokCredential()))
        await create(name="grok", description="fixture", prompt="fixture", subagent_type="grunt",
                     provider="grok_cli_credential", model="grok-4.7")
        self.assertEqual((await self.worker("grok")).config.chat_model_config.model, "grok-4.7")
        await create(name="effort", description="fixture", prompt="fixture", subagent_type="grunt", effort="low")
        chosen = (await self.worker("effort")).config.chat_model_config
        self.assertEqual((chosen.model, chosen.parameters["effort"]), ("claude-opus-5-5", "low"))
        await create(name="plain", description="fixture", prompt="fixture")
        self.assertEqual((await self.worker("plain")).config.chat_model_config, parent)

    async def test_a_default_with_no_credential_inherits_the_leader_model(self):
        create, parent = await self.team((cm.ClaudeCodeCredential(),))
        result = await create(name="grunt", description="fixture", prompt="fixture", subagent_type="grunt")
        self.assertNotEqual(result.state, ToolResultState.ERROR, result)
        self.assertEqual((await self.worker("grunt")).config.chat_model_config, parent)

    def test_every_role_has_a_valid_default(self):
        self.assertEqual(set(role_models.ROLE_DEFAULTS), {t.type for t in TEMPLATES})
        table = (CODING_CLI / "instructions" / "model-routing.instructions.md").read_text(encoding="utf-8")
        for provider, model, effort in role_models.ROLE_DEFAULTS.values():
            kind = cascade.provider_key(provider)
            self.assertIn(model, cascade._known_models(kind))
            self.assertIn(effort, cascade._efforts(kind))
            self.assertIn(f"| {provider} | {model} | {effort}", table)


class PromptTextTests(unittest.TestCase):
    def test_only_the_manager_prompt_has_the_owner_idle_line(self):
        manager = sync.manager_prompt()
        self.assertEqual(manager.count(sync.MANAGER_IDLE_LINE), 1)
        self.assertNotIn(sync.IDLE_LINE, manager)
        runtime = sync.agent_prompt("batman", "Body", "")
        self.assertEqual(runtime.count(sync.IDLE_LINE), 1)
        self.assertNotIn("lessons learned", runtime)

    def test_manager_runtime_and_templates_carry_the_rules(self):
        runtime = sync.agent_prompt("batman", "Body", "")
        manager = sync.agent_prompt("manager", sync.MANAGER, "/x")
        for text in (runtime, manager):
            self.assertIn(sync.MODEL_ROUTING_3D, text)
            self.assertIn("model-routing.instructions.md", text)
            self.assertIn("new Agent call or a new spawn", " ".join(text.split()))
            self.assertIn("call the AgentScope tool `TaskDone`", " ".join(text.split()))
        self.assertIn("`same-task` alone on the first line", " ".join(sync.MANAGER.split()))
        self.assertIn("When you give a plan task to a member, set its owner to the member name "
                      "with TaskUpdate (`owner`).", " ".join(manager.split()))
        self.assertNotIn("set its owner to the member name", " ".join(runtime.split()))
        for template in TEMPLATES:
            prompt = " ".join(template.system_prompt_template.split())
            self.assertIn(sync.MODEL_ROUTING_3D.split("\n")[0], prompt)
            self.assertIn("Keep your plan with the agentscope TaskCreate and TaskUpdate tools, not with a "
                          "native todo list: the owner sees that plan when they click you in the team panel.",
                          prompt)
            self.assertIn("`same-task`", prompt)
            self.assertIn("Use SendMessage and continue_session only for the same task.", prompt)
            self.assertIn('"haiku", low', prompt)
            self.assertIn(session_policy.IDLE_AFTER_RESTART, prompt)


if __name__ == "__main__":
    unittest.main()
