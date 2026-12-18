"""The API-credit step after the subscriptions (owner request, 2026-11-19).

Claude: the subscription accounts, then ``claude_accounts.API_ID`` (the
Anthropic API key), then the next provider. Codex: the ChatGPT plan, then
Codex credits on that login, then ``codex_api`` (the OpenAI API key), then
the next provider.

Fake CLIs (``fake_claude.py``, ``fake_codex_api.py``) stand in for both
providers. Every path is a temporary folder, and the keys are test strings.
"""
from __future__ import annotations

import json
import logging
import os
import stat
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from agentscope.agent import ModelConfig
from agentscope.message import Msg, TextBlock, ThinkingBlock

from agentscope_hub import claude_accounts as ca
from agentscope_hub import cli_models as cm
from agentscope_hub import codex_api
from agentscope_hub import provider_usage as pu
from agentscope_hub.service import CLIAgent

REAL_CREDITS_PROBE = codex_api._credits_probe  # ApiStepBase replaces it

HERE = Path(__file__).parent
FAKE_CLAUDE = HERE / "fake_claude.py"
FAKE_CODEX = HERE / "fake_codex_api.py"
ANTHROPIC_KEY = "sk-ant-api03-" + "K" * 40 + "_test"  # the fake claude calls this key "api"
KEY_2 = "sk-ant-api03-" + "L" * 40 + "_k2"  # "api_k2"
KEY_3 = "sk-ant-api03-" + "M" * 40 + "_k3"  # "api_k3"
OPENAI_KEY = "sk-proj-" + "Q" * 40 + "_test"
FAKE_ENV = ("FAKE_CLAUDE_LIMITED", "FAKE_CLAUDE_BADAUTH", "FAKE_CLAUDE_CREDITS", "FAKE_CLAUDE_CREDITS_STAY_LIMITED",
            "FAKE_CLAUDE_MODEL_LIMITED", "FAKE_CLAUDE_API_BILLING", "FAKE_CODEX_PLAN_LIMIT", "FAKE_CODEX_API_QUOTA",
            "FAKE_CODEX_WARNING", "FAKE_CODEX_CRASH",
            "ANTHROPIC_API_KEY", "CODEX_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN")


class _Records(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())


async def run_turn(model: cm.CLIChatModel, session: str, text: str) -> tuple[str, str]:
    """One model call; returns (reply text, activity lines)."""
    model.bind(session_id=session, agent_name="tester", workspace_dir=str(model._root / "work"))
    messages = [Msg(name="system", role="system", content=[TextBlock(text="You are a test.")]),
                Msg(name="user", role="user", content=[TextBlock(text=text)])]
    stream = await model(messages=messages)
    reply, lines = "", ""
    async for chunk in stream:
        if chunk.is_last:
            continue
        for block in chunk.content:
            if isinstance(block, TextBlock):
                reply += block.text
            elif isinstance(block, ThinkingBlock):
                lines += block.thinking
    return reply, lines


class ApiStepBase(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="hub-api-credits-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "run").mkdir(mode=0o700)
        (self.root / "config").mkdir(mode=0o700)
        self.source = self.root / "dot-codex"
        for name in ("config.toml", "AGENTS.md", "auth.json", "models_cache.json"):
            (self.source / name).parent.mkdir(exist_ok=True)
            (self.source / name).write_text("x")
        for name in ("skills", "sessions", "ipc"):
            (self.source / name).mkdir()
        self.claude_log = self.root / "claude.log"
        self.codex_log = self.root / "codex.log"
        env = {k: v for k, v in os.environ.items() if k not in FAKE_ENV}
        env.update(FAKE_CLAUDE_LOG=str(self.claude_log), FAKE_CODEX_LOG=str(self.codex_log), OPENAI_API_KEY=OPENAI_KEY)
        for target in (
            patch.dict(os.environ, env, clear=True),
            patch.object(ca, "CONFIG_DIR", self.root / "config"),
            patch.object(ca, "STATE_DIR", self.root / "state"),
            patch.object(ca, "ACCOUNTS_FILE", self.root / "config" / "claude-accounts.json"),
            patch.object(ca, "TOKENS_DIR", self.root / "config" / "claude-accounts"),
            patch.object(ca, "STATE_FILE", self.root / "state" / "claude-accounts-state.json"),
            patch.object(ca, "EXECUTABLE", str(FAKE_CLAUDE)),
            patch.object(cm, "STATE_DIR", self.root / "state"),
            patch.object(cm, "RUN_DIR", self.root / "run"),
            patch.object(cm, "REGISTRY", cm.Registry()),
            patch.object(codex_api, "HOME", self.root / "state" / "codex-api-home"),
            patch.object(codex_api, "STATE_FILE", self.root / "state" / "codex-api-state.json"),
            patch.object(codex_api, "SOURCE", self.source),
            patch.object(codex_api, "_credits_probe", return_value=False),
        ):
            target.start()
            self.addCleanup(target.stop)
        # The earlier single key file; the hub start moves it into the store.
        key = ca.api_key_file()
        key.write_text(ANTHROPIC_KEY + "\n")
        key.chmod(0o600)
        self.assertEqual(ca.migrate_legacy_key(), ca.API_ID)
        self.records = _Records()
        logging.getLogger().addHandler(self.records)
        self.addCleanup(logging.getLogger().removeHandler, self.records)

    async def asyncTearDown(self) -> None:
        await cm.REGISTRY.close()

    def claude(self, name: str = "claude-opus-5-5") -> cm.ClaudeCodeChatModel:
        model = cm.ClaudeCodeChatModel(credential=cm.ClaudeCodeCredential(executable=str(FAKE_CLAUDE)), model=name)
        model._root = self.root
        return model

    def codex(self, name: str = "gpt-6.2-astra") -> cm.CodexChatModel:
        model = cm.CodexChatModel(credential=cm.CodexCredential(executable=str(FAKE_CODEX)), model=name)
        model._root = self.root
        return model

    @staticmethod
    def lines(path: Path) -> list[dict]:
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def assert_no_key(self, *texts: str) -> None:
        """The keys are not in argv, the fake logs, the hub log, the state or the page data."""
        files = [self.claude_log, self.codex_log, ca.STATE_FILE, codex_api.STATE_FILE,
                 ca.api_keys_dir() / "keys.json"]
        blob = "\n".join([*texts, *self.records.lines, *(p.read_text() for p in files if p.exists()),
                          json.dumps(ca.listing()), json.dumps(codex_api.public())])
        for entry in self.lines(self.claude_log) + self.lines(self.codex_log):
            blob += json.dumps(entry.get("argv") or [])
        for key in (ANTHROPIC_KEY, KEY_2, KEY_3, OPENAI_KEY):
            self.assertNotIn(key, blob)
            self.assertNotIn(key[7:], blob)


class ClaudeApiStepTest(ApiStepBase):
    async def test_subscription_limit_moves_the_same_turn_to_the_api(self) -> None:
        os.environ["FAKE_CLAUDE_LIMITED"] = "default"
        reply, lines = await run_turn(self.claude(), "c-api", "do the task")
        self.assertEqual(reply, "hello from api")
        self.assertIn("The turn continues on 'Anthropic API credits'", lines)
        starts = [e for e in self.lines(self.claude_log) if "argv" in e]
        self.assertEqual([e["account"] for e in starts], ["default", "api"])
        self.assertTrue(starts[1]["resume"])  # the same conversation
        inputs = [e["input"] for e in self.lines(self.claude_log) if "input" in e]
        self.assertIn("do the task", inputs[-1])
        self.assertIn("same turn on another account", inputs[-1])
        rows = {r["id"]: r for r in ca.listing()["accounts"]}
        self.assertEqual(list(rows)[-1], ca.API_ID)  # always the last step
        self.assertEqual(rows[ca.API_ID]["status"], "ready")
        self.assertEqual(rows[ca.API_ID]["turns"], 1)
        self.assert_no_key(reply, lines)

    async def test_billing_refusal_moves_the_turn_to_the_next_provider(self) -> None:
        os.environ["FAKE_CLAUDE_LIMITED"] = "default"
        os.environ["FAKE_CLAUDE_API_BILLING"] = "1"
        messages = "do the task"
        reply, served, error = "", "", ""
        for model in (self.claude(), self.codex()):  # the cascade: claude, then codex
            try:
                reply, _lines = await run_turn(model, "c-billing", messages)
            except cm.CLIUnavailableError as exc:
                error = str(exc)
                continue
            served = model.type
            break
        self.assertEqual(served, "codex_cli")
        self.assertEqual(reply, "codex plan answered")
        self.assertIn("Credit balance is too low", error)
        row = next(r for r in ca.listing()["accounts"] if r["id"] == ca.API_ID)
        self.assertEqual(row["status"], "limited")
        self.assertGreater(row["limited_until"], time.time() + ca.API_RECHECK - 60)
        self.assertIsNone(ca.pick())
        self.assert_no_key(error)

    async def test_live_included_usage_clears_an_old_plan_hold(self) -> None:
        now = time.time()
        codex_api._update(plan_limited_until=now + 3600, plan_limited_at=now - 120)
        api_until = codex_api.mark_exhausted("Quota exceeded")
        payload = {"ordinaryUsageAllowed": True, "rateLimits": {
            "spendControlReached": False, "credits": {"hasCredits": False},
        }}
        with patch.object(codex_api, "_credits_probe", REAL_CREDITS_PROBE), \
                patch.object(pu, "codex_rate_limits", return_value=payload):
            self.assertEqual(codex_api.route(now), "plan")
        self.assertEqual(codex_api.plan_until(now), 0)
        self.assertEqual(codex_api.api_until(now), api_until)
        self.assertIs(codex_api._state()["credits_open"], False)
        reply, _ = await run_turn(self.codex(), "x-plan-reopened", "hello")
        self.assertEqual(reply, "codex plan answered")

    def test_stale_or_blocked_account_snapshot_keeps_the_hold(self) -> None:
        now = time.time()
        until = now + 3600
        payload = {"ordinaryUsageAllowed": True, "rateLimits": {"spendControlReached": False}}
        codex_api._update(plan_limited_until=until, plan_limited_at=now - 5)
        codex_api.reconcile_plan(payload, now)
        self.assertEqual(codex_api.plan_until(now), until)
        codex_api._update(plan_limited_at=now - 120)
        for snapshot in ({}, {**payload, "ordinaryUsageAllowed": False},
                         {**payload, "rateLimits": {"spendControlReached": True}}):
            codex_api.reconcile_plan(snapshot, now)
            self.assertEqual(codex_api.plan_until(now), until)

    async def test_recheck_after_the_exhausted_time(self) -> None:
        os.environ["FAKE_CLAUDE_LIMITED"] = "default"
        until = ca.mark_limited(ca.API_ID, "Credit balance is too low")
        self.assertGreater(until, time.time() + ca.API_RECHECK - 60)
        ca.mark_limited(ca.DEFAULT_ID, "You've hit your session limit", time.time() + 7200)
        with self.assertRaises(cm.CLIUnavailableError):
            await run_turn(self.claude(), "c-recheck", "first")
        later = until + 1
        self.assertEqual(ca.pick(now=later).id, ca.API_ID)
        with patch.object(ca.time, "time", return_value=later):
            self.assertEqual(ca.pick().id, ca.API_ID)
        ca._update(ca.API_ID, limited_until=time.time() - 1)  # the recheck time is over
        reply, _ = await run_turn(self.claude(), "c-recheck", "second")
        self.assertEqual(reply, "hello from api")

    async def test_explicit_model_stays_on_the_api(self) -> None:
        os.environ["FAKE_CLAUDE_LIMITED"] = "default"
        await run_turn(self.claude("claude-fable-5-2"), "c-model", "hi")
        starts = [e for e in self.lines(self.claude_log) if "argv" in e]
        self.assertEqual([(e["account"], e["model"]) for e in starts],
                         [("default", "claude-fable-5-2"), ("api", "claude-fable-5-2")])

    def test_key_file_must_be_private_and_present(self) -> None:
        account = ca.get(ca.API_ID)
        ca.api_key_path(ca.API_ID).chmod(0o644)
        self.assertEqual(ca.status_of(account, {}, time.time())[0], "nokey")
        self.assertEqual(ca.env_for(account, {}).get("ANTHROPIC_API_KEY"), "")
        ca.api_key_path(ca.API_ID).chmod(0o600)
        ca.api_keys_dir().chmod(0o755)  # a folder that other users can read
        self.assertEqual(ca.status_of(account, {}, time.time())[0], "nokey")
        ca.api_keys_dir().chmod(0o700)
        self.assertEqual(ca.env_for(account, {"CLAUDE_CODE_OAUTH_TOKEN": "x"}),
                         {"ANTHROPIC_API_KEY": ANTHROPIC_KEY})
        # A subscription account never gets the key.
        self.assertNotIn("ANTHROPIC_API_KEY", ca.env_for(ca.get(ca.DEFAULT_ID), {"ANTHROPIC_API_KEY": "y"}))
        ca.api_key_path(ca.API_ID).unlink()
        self.assertEqual(ca.status_of(account, {}, time.time())[0], "nokey")
        ca.update(ca.API_ID, enabled=False)
        self.assertEqual(ca.status_of(ca.get(ca.API_ID), {}, time.time())[0], "off")


class CodexApiStepTest(ApiStepBase):
    async def test_plan_limit_moves_the_same_turn_to_the_api(self) -> None:
        os.environ["FAKE_CODEX_PLAN_LIMIT"] = "1"
        reply, lines = await run_turn(self.codex(), "x-api", "do the task")
        self.assertEqual(reply, "codex api answered")
        self.assertIn("The turn continues on the OpenAI API credits", lines)
        plan, api = self.lines(self.codex_log)
        self.assertFalse(plan["api"])
        self.assertTrue(api["api"])
        self.assertEqual(api["home"], str(codex_api.HOME))
        self.assertIsNone(plan["home"])
        self.assertNotIn("memories.generate_memories=false", plan["argv"])
        self.assertEqual(api["argv"][:3], ["exec", "-c", "memories.generate_memories=false"])
        self.assertEqual(api["resume"], "00000000-0000-4000-8000-0000000000aa")  # the same thread
        self.assertIn("same turn on the OpenAI API credits", api["prompt"])
        self.assertIn("do the task", api["prompt"])
        self.assertGreater(codex_api.plan_until(), time.time() + 2 * 3600)  # "try again in 2 hours 5 minutes"
        self.assertEqual(codex_api.public()["state"], "in use")
        # The next turn goes to the API at once, until the plan reset.
        reply, lines = await run_turn(self.codex(), "x-api", "next task")
        self.assertEqual(reply, "codex api answered")
        self.assertIn("This turn uses the OpenAI API credits", lines)
        self.assertEqual([e["api"] for e in self.lines(self.codex_log)], [False, True, True])
        self.assert_no_key(reply, lines)

    async def test_api_quota_moves_the_turn_to_the_next_provider(self) -> None:
        os.environ["FAKE_CODEX_PLAN_LIMIT"] = "1"
        os.environ["FAKE_CODEX_API_QUOTA"] = "1"
        with self.assertRaises(cm.CLIUnavailableError) as caught:
            await run_turn(self.codex(), "x-quota", "do the task")
        self.assertIn("Quota exceeded", str(caught.exception))
        self.assertGreater(codex_api.api_until(), time.time() + ca.API_RECHECK - 60)
        self.assertEqual(codex_api.public()["state"], "exhausted")
        self.assertIsNone(codex_api.route())
        starts = len(self.lines(self.codex_log))
        with self.assertRaises(cm.CLIUnavailableError):  # refused before a process starts
            await run_turn(self.codex(), "x-quota", "again")
        self.assertEqual(len(self.lines(self.codex_log)), starts)
        self.assert_no_key(str(caught.exception))

    async def test_recheck_after_the_exhausted_time(self) -> None:
        codex_api.mark_plan_limited("You've hit your usage limit. Try again in 3 hours.")
        until = codex_api.mark_exhausted("Quota exceeded. Check your plan and billing details.")
        self.assertIsNone(codex_api.route())
        self.assertEqual(codex_api.route(now=until + 1), "api")
        codex_api._update(api_exhausted_until=time.time() - 1)
        reply, _ = await run_turn(self.codex(), "x-recheck", "hi")
        self.assertEqual(reply, "codex api answered")
        codex_api._update(plan_limited_until=time.time() - 1)
        self.assertEqual(codex_api.route(), "plan")
        reply, _ = await run_turn(self.codex(), "x-recheck", "hi again")
        self.assertEqual(reply, "codex plan answered")

    async def test_explicit_model_stays_on_the_api(self) -> None:
        os.environ["FAKE_CODEX_PLAN_LIMIT"] = "1"
        await run_turn(self.codex("gpt-6-luna"), "x-model", "hi")
        self.assertEqual([(e["api"], e["model"]) for e in self.lines(self.codex_log)],
                         [(False, "gpt-6-luna"), (True, "gpt-6-luna")])

    def test_api_home_links_the_shared_setup_but_not_the_login(self) -> None:
        home = codex_api.prepare()
        self.assertEqual(stat.S_IMODE(home.stat().st_mode), 0o700)
        names = {p.name for p in home.iterdir()}
        self.assertEqual(names, {"config.toml", "AGENTS.md", "skills", "sessions"})
        for name in names:
            self.assertEqual((home / name).resolve(), (self.source / name).resolve())
        env = codex_api.environment({"CODEX_API_KEY": "stale", "PATH": "/bin"}, api=False)
        self.assertNotIn("CODEX_API_KEY", env)
        self.assertNotIn("CODEX_HOME", env)
        env = codex_api.environment({"PATH": "/bin"}, api=True)
        self.assertEqual(env["CODEX_API_KEY"], OPENAI_KEY)
        self.assertEqual(env["CODEX_HOME"], str(home))

    async def test_codex_credits_run_before_the_api(self) -> None:
        os.environ["FAKE_CODEX_PLAN_LIMIT"] = "1"
        codex_api.mark_plan_limited("You've hit your usage limit. Try again in 3 hours.")
        codex_api.mark_exhausted("Quota exceeded. Check your plan and billing details.")
        with patch.object(codex_api, "_credits_probe", return_value=True):
            self.assertEqual(codex_api.route(), "plan")
            self.assertEqual(codex_api.public()["state"], "exhausted")
            codex_api._update(api_exhausted_until=time.time() - 1)
            self.assertEqual(codex_api.public()["state"], "available")
            reply, lines = await run_turn(self.codex(), "x-credits", "do the task")
        self.assertEqual(reply, "codex api answered")
        # The included window is already held, so the first start is the credit step.
        # That step still refuses, and only then does the turn use the API.
        self.assertEqual([e["api"] for e in self.lines(self.codex_log)], [False, True])
        self.assertNotIn("CODEX_API_KEY", self.lines(self.codex_log)[0]["argv"])
        self.assertIn("The turn continues on the OpenAI API credits", lines)
        self.assert_no_key(reply, lines)

    async def test_a_fresh_plan_limit_tries_credits_once(self) -> None:
        os.environ["FAKE_CODEX_PLAN_LIMIT"] = "1"
        with patch.object(codex_api, "_credits_probe", return_value=True):
            reply, lines = await run_turn(self.codex(), "x-credits-fresh", "do the task")
        self.assertEqual(reply, "codex api answered")
        self.assertEqual([e["api"] for e in self.lines(self.codex_log)], [False, False, True])
        self.assertIn("The turn continues on those credits", lines)
        self.assertIn("same turn on those credits", self.lines(self.codex_log)[1]["prompt"])
        self.assertIn("The turn continues on the OpenAI API credits", lines)
        self.assert_no_key(reply, lines)

    def test_no_key_keeps_the_old_order(self) -> None:
        del os.environ["OPENAI_API_KEY"]
        codex_api.mark_plan_limited("You've hit your usage limit.")
        self.assertIsNone(codex_api.route())
        self.assertEqual(codex_api.public()["state"], "no key")
        self.assertIn("OPENAI_API_KEY is not set", codex_api.unavailable_message())

    def test_provider_cards_show_the_api_step(self) -> None:
        with patch.object(pu, "_READERS", (("codex", lambda: pu.card("codex", "ready")),)), \
                patch.object(pu, "_CACHE", None):
            row = pu.snapshot(now=5)["providers"][0]
        self.assertEqual(row["api"]["state"], "available")
        self.assertNotIn(OPENAI_KEY, json.dumps(row))


class CodexWarningFallbackTest(ApiStepBase):
    """2026-11-26: Codex sent a warning item ("could not update marketplace"),
    then the API quota refusal. The warning counted as the first output, so the
    refusal came out of the stream after the provider chain and the reply failed."""

    def turn(self, model: cm.CLIChatModel, text: str = "do the task") -> list[Msg]:
        model.bind(session_id="x-warn", agent_name="tester", workspace_dir=str(self.root / "work"))
        return [Msg(name="system", role="system", content=[TextBlock(text="You are a test.")]),
                Msg(name="user", role="user", content=[TextBlock(text=text)])]

    async def test_a_warning_before_the_quota_refusal_raises_from_the_model_call(self) -> None:
        os.environ.update(FAKE_CODEX_PLAN_LIMIT="1", FAKE_CODEX_API_QUOTA="1", FAKE_CODEX_WARNING="1")
        model = self.codex()
        messages = self.turn(model)
        with self.assertRaises(cm.CLIUnavailableError) as caught:
            await model(messages=messages)  # the model call itself, not the stream
        self.assertIn("Quota exceeded", str(caught.exception))
        session = cm.REGISTRY.get(model.session_key(messages), cm.CodexSession)
        self.assertEqual(session.data["seen"], [])  # the input is kept for the next CLI
        self.assertFalse(session.lock.locked())

    async def test_a_warning_before_the_quota_refusal_moves_the_turn_to_claude(self) -> None:
        os.environ.update(FAKE_CODEX_PLAN_LIMIT="1", FAKE_CODEX_API_QUOTA="1", FAKE_CODEX_WARNING="1")
        codex, claude = self.codex(), self.claude()
        agent = CLIAgent(name="tester", system_prompt="You are a test.", model=codex,
                         model_config=ModelConfig(fallback_model=claude))
        messages = self.turn(codex)
        claude.bind(session_id="x-warn", agent_name="tester", workspace_dir=str(self.root / "work"))
        stream = await agent._call_model(messages, [])
        chunks = [chunk async for chunk in stream if not chunk.is_last]  # as run_turn
        text = "".join(b.text for c in chunks for b in c.content if isinstance(b, TextBlock))
        lines = "".join(b.thinking for c in chunks for b in c.content if isinstance(b, ThinkingBlock))
        self.assertEqual(text, "hello from default")
        self.assertIn("Codex cannot take this turn. The turn continues on Claude Code", lines)
        self.assertNotIn("could not update marketplace", lines)  # a refused CLI shows nothing
        inputs = [e["input"] for e in self.lines(self.claude_log) if "input" in e]
        self.assertIn("do the task", inputs[-1])
        self.assertIs(agent.model, codex)
        self.assert_no_key(text, lines)

    async def test_another_error_after_a_warning_still_stops_the_turn(self) -> None:
        os.environ.update(FAKE_CODEX_WARNING="1", FAKE_CODEX_CRASH="1")
        codex = self.codex()
        agent = CLIAgent(name="tester", system_prompt="You are a test.", model=codex,
                         model_config=ModelConfig(fallback_model=self.claude()))
        with self.assertRaisesRegex(RuntimeError, "stream disconnected"):
            await agent._call_model(self.turn(codex), [])
        self.assertEqual(self.lines(self.claude_log), [])  # no other CLI ran

    async def test_a_warning_shows_with_the_output(self) -> None:
        os.environ["FAKE_CODEX_WARNING"] = "1"
        reply, lines = await run_turn(self.codex(), "x-warn-ok", "hi")
        self.assertEqual(reply, "codex plan answered")
        self.assertIn("✗ Codex could not update marketplace", lines)

    def test_a_failed_credits_read_is_unknown(self) -> None:
        # 2026-11-26 15:27:01: the probe stop raised TimeoutExpired, and the
        # pre-check of the turn failed with it.
        stuck = subprocess.TimeoutExpired(["codex", "app-server"], 2)
        with patch.object(pu, "codex_rate_limits", side_effect=stuck):
            self.assertIsNone(REAL_CREDITS_PROBE())
        codex_api.mark_plan_limited("You've hit your usage limit. Try again in 3 hours.")
        with patch.object(codex_api, "_credits_probe", REAL_CREDITS_PROBE), \
                patch.object(pu, "codex_rate_limits", side_effect=stuck):
            self.assertEqual(codex_api.route(), "api")

    def test_a_process_that_does_not_stop_does_not_raise(self) -> None:
        class Stuck:
            pid, stdin, stdout = 1 << 30, None, None

            def poll(self):
                return None

            def terminate(self):
                pass

            def kill(self):
                pass

            def wait(self, timeout=None):
                raise subprocess.TimeoutExpired("codex", timeout)

        with patch.object(pu.os, "killpg") as killpg:
            pu._stop(Stuck())
        self.assertEqual(killpg.call_count, 2)


class ApiKeyStoreTest(ApiStepBase):
    """More than one Anthropic API key (owner request, 2026-11-19)."""

    def ids(self) -> list[str]:
        return [a.id for a in ca.chain()]

    def add_two(self) -> tuple[str, str]:
        return ca.add_api_key("Second", KEY_2).id, ca.add_api_key("", KEY_3).id

    def test_migration_moves_the_old_file_as_the_first_key(self) -> None:
        self.assertFalse(ca.api_key_file().exists())
        folder, path = ca.api_keys_dir(), ca.api_key_path(ca.API_ID)
        self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(path.read_text().strip(), ANTHROPIC_KEY)
        self.assertIsNone(ca.migrate_legacy_key())  # nothing left to move
        # A key file that appears again (for example the earlier README step)
        # goes to the store as the first key, and a copy of a stored key is not added twice.
        second, _third = self.add_two()
        legacy = ca.api_key_file()
        legacy.write_text(KEY_2 + "\n")
        legacy.chmod(0o600)
        self.assertEqual(ca.migrate_legacy_key(), second)
        self.assertFalse(legacy.exists())
        self.assertEqual(len(ca.api_accounts()), 3)
        # A key file that other users can read stays and is not used.
        ca.remove(ca.API_ID)
        legacy.write_text(ANTHROPIC_KEY + "\n")
        legacy.chmod(0o644)
        self.assertIsNone(ca.migrate_legacy_key())
        self.assertTrue(legacy.exists())
        legacy.chmod(0o600)
        self.assertEqual(ca.migrate_legacy_key(), ca.API_ID)
        self.assertEqual([a.id for a in ca.api_accounts()][0], ca.API_ID)
        self.assert_no_key()

    def test_add_list_order_and_remove(self) -> None:
        second, third = self.add_two()
        self.assertEqual(self.ids(), [ca.DEFAULT_ID, ca.API_ID, second, third])
        for ident in (second, third):
            self.assertEqual(stat.S_IMODE(ca.api_key_path(ident).stat().st_mode), 0o600)
        rows = {r["id"]: r for r in ca.listing()["accounts"]}
        self.assertEqual((rows[second]["label"], rows[second]["last4"], rows[second]["kind"]), ("Second", "L_k2", "api"))
        self.assertEqual(rows[third]["label"], "API key 3")
        self.assertTrue(ca.listing()["api_keys"])
        # Only keys that start with sk-ant-; no Claude Code token; no copy.
        for bad in ("sk-proj-" + "x" * 40, "hello", "sk-ant-oat01-" + "a" * 40, KEY_2):
            with self.assertRaises(ValueError) as caught:
                ca.add_api_key("bad", bad)
            self.assertNotIn(bad[-10:], str(caught.exception))
        # The order: the keys move among themselves, always after the subscriptions.
        ca.reorder([third, ca.DEFAULT_ID, second, ca.API_ID])
        self.assertEqual(self.ids(), [ca.DEFAULT_ID, third, second, ca.API_ID])
        ca.update(third, "Renamed", enabled=False)
        self.assertEqual((ca.get(third).label, ca.status_of(ca.get(third), {}, time.time())[0]), ("Renamed", "off"))
        ca._update(second, turns=4)
        ca.remove(second)
        self.assertEqual(self.ids(), [ca.DEFAULT_ID, third, ca.API_ID])
        self.assertFalse(ca.api_key_path(second).exists())
        self.assertNotIn(second, ca._state())
        with self.assertRaises(KeyError):
            ca.remove(second)
        self.assert_no_key()

    async def test_page_route_and_terminal_command_never_return_the_key(self) -> None:
        import subprocess
        import sys

        import httpx
        from fastapi import FastAPI

        from agentscope_hub import service

        app = FastAPI()
        service._account_routes(app)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://hub") as client:
            reply = await client.post("/hub-api/claude-accounts/api-keys", json={"label": "Page", "key": KEY_2})
            self.assertEqual(reply.status_code, 200, reply.text)
            texts = [reply.text]
            new = [r for r in reply.json()["accounts"] if r["label"] == "Page"]
            self.assertEqual(new[0]["last4"], "L_k2")
            bad = await client.post("/hub-api/claude-accounts/api-keys", json={"label": "x", "key": "sk-" + "z" * 30})
            self.assertEqual(bad.status_code, 400)
            texts += [bad.text, (await client.get("/hub-api/claude-accounts")).text]
            page = (await client.get("/claude-accounts")).text
            self.assertIn('id="api-key"', page)
            self.assertIn('type="password"', page)
        env = {**os.environ, "AGENTSCOPE_HUB_CONFIG": str(ca.CONFIG_DIR), "AGENTSCOPE_HUB_STATE": str(ca.STATE_DIR)}
        root = Path(__file__).resolve().parents[2]
        run = subprocess.run([sys.executable, "-m", "agentscope_hub.add_api_key", "--label", "Terminal"],
                             input=KEY_3 + "\n", capture_output=True, text=True, cwd=root, env=env, timeout=60)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("…M_k3", run.stdout)
        listed = subprocess.run([sys.executable, "-m", "agentscope_hub.add_api_key", "--list"],
                                capture_output=True, text=True, cwd=root, env=env, timeout=60)
        self.assertIn("Terminal", listed.stdout)
        self.assertEqual([a.label for a in ca.api_accounts()], [ca.API_LABEL, "Page", "Terminal"])
        self.assertEqual(stat.S_IMODE(ca.api_key_path(ca.api_accounts()[2].id).stat().st_mode), 0o600)
        self.assert_no_key(*texts, run.stdout, run.stderr, listed.stdout, listed.stderr)

    async def test_billing_hold_of_one_key_moves_the_same_turn_to_the_next_key(self) -> None:
        second, third = self.add_two()
        os.environ["FAKE_CLAUDE_LIMITED"] = "default"
        os.environ["FAKE_CLAUDE_API_BILLING"] = "api"
        reply, lines = await run_turn(self.claude(), "c-keys", "do the task")
        self.assertEqual(reply, "hello from api_k2")
        self.assertIn("The turn continues on 'Second'", lines)
        starts = [e for e in self.lines(self.claude_log) if "argv" in e]
        self.assertEqual([e["account"] for e in starts], ["default", "api", "api_k2"])
        self.assertTrue(starts[2]["resume"])
        rows = {r["id"]: r for r in ca.listing()["accounts"]}
        self.assertEqual(rows[ca.API_ID]["status"], "limited")
        self.assertGreater(rows[ca.API_ID]["limited_until"], time.time() + ca.API_RECHECK - 60)
        self.assertEqual((rows[second]["status"], rows[third]["status"]), ("ready", "ready"))
        self.assertEqual(ca.pick().id, second)
        self.assert_no_key(reply, lines)

    async def test_refused_key_stays_out_until_a_test_passes(self) -> None:
        second, _third = self.add_two()
        os.environ["FAKE_CLAUDE_LIMITED"] = "default"
        os.environ["FAKE_CLAUDE_BADAUTH"] = "api"
        reply, lines = await run_turn(self.claude(), "c-refused", "do the task")
        self.assertEqual(reply, "hello from api_k2")
        self.assertIn("the API refused its key", lines)
        row = next(r for r in ca.listing()["accounts"] if r["id"] == ca.API_ID)
        self.assertEqual(row["status"], "refused")
        self.assertEqual(ca.pick().id, second)
        result = await ca.test(ca.API_ID)  # still refused
        self.assertFalse(result["ok"])
        self.assertEqual(ca.status_of(ca.get(ca.API_ID), ca._state()[ca.API_ID], time.time())[0], "refused")
        del os.environ["FAKE_CLAUDE_BADAUTH"]  # for example, the owner fixed the key in the console
        result = await ca.test(ca.API_ID)
        self.assertTrue(result["ok"], result)
        self.assertEqual(ca.pick().id, ca.API_ID)
        # A new key for the row also clears the state.
        ca.mark_auth(second, "Invalid API key")
        ca.add_api_key("", "sk-ant-api03-" + "N" * 40 + "_k4", second)
        self.assertEqual(ca.status_of(ca.get(second), ca._state()[second], time.time())[0], "ready")
        self.assertEqual(ca.get(second).label, "Second")
        self.assert_no_key(reply, lines, json.dumps(result))

    async def test_all_keys_held_moves_the_turn_to_the_next_provider(self) -> None:
        self.add_two()
        os.environ["FAKE_CLAUDE_LIMITED"] = "default"
        os.environ["FAKE_CLAUDE_API_BILLING"] = "1"
        reply, served, error = "", "", ""
        for model in (self.claude(), self.codex()):
            try:
                reply, _lines = await run_turn(model, "c-all", "do the task")
            except cm.CLIUnavailableError as exc:
                error = str(exc)
                continue
            served = model.type
            break
        self.assertEqual((served, reply), ("codex_cli", "codex plan answered"))
        starts = [e["account"] for e in self.lines(self.claude_log) if "argv" in e]
        self.assertEqual(starts, ["default", "api", "api_k2", "api_k3"])
        self.assertIsNone(ca.pick())
        self.assertIn("Credit balance is too low", error)
        self.assert_no_key(error)


if __name__ == "__main__":
    unittest.main()
