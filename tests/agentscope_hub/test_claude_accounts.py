"""The Claude account pool of the hub (``agentscope_hub/claude_accounts.py``)
and its use in ``cli_models.ClaudeSession``.

A fake ``claude`` (``fake_claude.py``) stands in for the CLI, so nothing
here signs in or calls a model. Every path (config, state, run folder) is a
temporary folder, so the live hub is not touched.

    ~/.local/share/agentscope/venv/bin/python -m unittest discover -s tests/agentscope_hub -v
"""
from __future__ import annotations

import asyncio
from contextlib import ExitStack
import json
import os
import shutil
import stat
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(tempfile.mkdtemp(prefix="hub-accounts-test-"))
FAKE = Path(__file__).with_name("fake_claude.py")
LOG = ROOT / "fake.log"
(ROOT / "run").mkdir(mode=0o700)
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from agentscope.message import Msg, TextBlock, ThinkingBlock  # noqa: E402

from agentscope_hub import claude_accounts as ca  # noqa: E402
from agentscope_hub import cli_models as cm  # noqa: E402
from agentscope_hub.cli_models import (  # noqa: E402
    REGISTRY,
    ClaudeCodeChatModel,
    ClaudeCodeCredential,
    CLIUnavailableError,
)

TOKEN_A = "sk-ant-oat01-" + "a" * 30
TOKEN_B = "sk-ant-oat01-" + "b" * 30
ISOLATION = ExitStack()


def setUpModule() -> None:
    global REGISTRY
    # Discovery can import the hub through another test module first.
    # Patch resolved paths, not just environment variables at import time.
    env = {k: v for k, v in os.environ.items() if k not in {
        "ANTHROPIC_API_KEY", "FAKE_CLAUDE_LIMITED", "FAKE_CLAUDE_BADAUTH",
        "FAKE_CLAUDE_CREDITS", "FAKE_CLAUDE_CREDITS_STAY_LIMITED", "FAKE_CLAUDE_MODEL_LIMITED"}}
    env.update(FAKE_CLAUDE_LOG=str(LOG))
    ISOLATION.enter_context(patch.dict(os.environ, env, clear=True))
    for module, name, value in (
        (ca, "CONFIG_DIR", ROOT / "config"),
        (ca, "STATE_DIR", ROOT / "state"),
        (ca, "ACCOUNTS_FILE", ROOT / "config" / "claude-accounts.json"),
        (ca, "TOKENS_DIR", ROOT / "config" / "claude-accounts"),
        (ca, "STATE_FILE", ROOT / "state" / "claude-accounts-state.json"),
        (ca, "EXECUTABLE", str(FAKE)),
        (ca, "FLOWS", {}),
        (cm, "STATE_DIR", ROOT / "state"),
        (cm, "RUN_DIR", ROOT / "run"),
        (cm, "REGISTRY", cm.Registry()),
    ):
        ISOLATION.enter_context(patch.object(module, name, value))
    REGISTRY = cm.REGISTRY


def reset() -> None:
    for path in (ca.ACCOUNTS_FILE, ca.STATE_FILE):
        path.unlink(missing_ok=True)
    shutil.rmtree(ca.TOKENS_DIR, ignore_errors=True)
    LOG.unlink(missing_ok=True)
    for key in ("FAKE_CLAUDE_LIMITED", "FAKE_CLAUDE_BADAUTH",
                "FAKE_CLAUDE_CREDITS", "FAKE_CLAUDE_CREDITS_STAY_LIMITED", "FAKE_CLAUDE_MODEL_LIMITED"):
        os.environ.pop(key, None)


def log_lines() -> list[dict]:
    if not LOG.exists():
        return []
    return [json.loads(line) for line in LOG.read_text().splitlines()]


FABLE = "claude-fable-5-2"
FABLE_LIMIT = ("You've hit your Fable limit · resets Nov 21, 9pm (America/Sao_Paulo). Switch to another model, "
               "or manage usage credits at https://claude.ai/settings/usage?from=cc_cli_limit_message, to continue.")


async def turn(session: str, text: str, name: str = "claude-opus-5-5") -> tuple[str, str]:
    """One model call; returns (reply text, activity lines)."""
    model = ClaudeCodeChatModel(credential=ClaudeCodeCredential(executable=str(FAKE)), model=name)
    model.bind(session_id=session, agent_name="tester", workspace_dir=str(ROOT / "work"))
    messages = [Msg(name="system", role="system", content=[TextBlock(text="You are a test.")]),
                Msg(name="user", role="user", content=[TextBlock(text=text)])]
    stream = await model(messages=messages)
    reply, lines = "", ""
    async for chunk in stream:
        if chunk.is_last:
            continue  # AgentScope's closing chunk repeats the whole reply
        for block in chunk.content:
            if isinstance(block, TextBlock):
                reply += block.text
            elif isinstance(block, ThinkingBlock):
                lines += block.thinking
    return reply, lines


async def wait_for(check, timeout: float = 10.0) -> None:
    end = time.monotonic() + timeout
    while not check():
        if time.monotonic() > end:
            raise AssertionError("timed out")
        await asyncio.sleep(0.05)


class PoolTest(unittest.TestCase):
    def setUp(self) -> None:
        reset()

    def test_default_login_is_always_listed_and_first(self) -> None:
        self.assertEqual([a.id for a in ca.accounts()], [ca.DEFAULT_ID])
        self.assertEqual(ca.pick().id, ca.DEFAULT_ID)

    def test_order_limit_and_environment(self) -> None:
        a = ca.add_token("Work", TOKEN_A)
        b = ca.add_token("", TOKEN_B)
        self.assertEqual(b.label, "Account 2")
        self.assertEqual(stat.S_IMODE(ca.token_path(a.id).stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(ca.TOKENS_DIR.stat().st_mode), 0o700)
        ca.reorder([b.id, a.id])
        self.assertEqual([x.id for x in ca.accounts()], [b.id, a.id, ca.DEFAULT_ID])
        self.assertEqual(ca.pick().id, b.id)
        ca.mark_limited(b.id, "You've hit your session limit · resets 6pm (America/Sao_Paulo)")
        self.assertEqual(ca.pick().id, a.id)
        ca.update(a.id, enabled=False)
        self.assertEqual(ca.pick().id, ca.DEFAULT_ID)
        env = ca.env_for(a, {"CLAUDE_CODE_OAUTH_TOKEN": "old", "ANTHROPIC_API_KEY": "key", "PATH": "/bin"})
        self.assertEqual(env, {"CLAUDE_CODE_OAUTH_TOKEN": TOKEN_A, "PATH": "/bin"})
        env = ca.env_for(ca.get(ca.DEFAULT_ID), {"CLAUDE_CODE_OAUTH_TOKEN": "old", "PATH": "/bin"})
        self.assertEqual(env, {"PATH": "/bin"})
        ca.clear(b.id)
        self.assertEqual(ca.pick().id, b.id)

    def test_listing_never_holds_a_token(self) -> None:
        ca.add_token("Work", TOKEN_A)
        text = json.dumps(ca.listing())
        self.assertNotIn(TOKEN_A, text)
        self.assertNotIn("oat01", text)

    def test_remove(self) -> None:
        a = ca.add_token("Work", TOKEN_A)
        ca.remove(a.id)
        self.assertFalse(ca.token_path(a.id).exists())
        self.assertEqual([x.id for x in ca.accounts()], [ca.DEFAULT_ID])
        with self.assertRaises(ValueError):
            ca.remove(ca.DEFAULT_ID)

    def test_bad_token_is_refused(self) -> None:
        with self.assertRaises(ValueError):
            ca.add_token("Work", "not-a-token")

    def test_reset_times(self) -> None:
        now = time.time()
        self.assertEqual(ca.reset_time("Claude AI usage limit reached|1793158800", now), 1793158800.0)
        later = ca.reset_time("You've hit your session limit · resets 6pm (America/Sao_Paulo)", now)
        self.assertTrue(now < later <= now + 86400)
        # No reset time: a plan limit waits longer than a plain rate limit.
        plan = ca.mark_limited(ca.DEFAULT_ID, "Weekly usage limit reached")
        self.assertAlmostEqual(plan - time.time(), ca.UNKNOWN_RESET, delta=5)
        rate = ca.mark_limited(ca.DEFAULT_ID, "429 Too Many Requests")
        self.assertAlmostEqual(rate - time.time(), ca.RATE_LIMIT_PAUSE, delta=5)

    def test_refusal_kinds(self) -> None:
        self.assertEqual(ca.refusal("", "rate_limit"), "limit")
        self.assertEqual(ca.refusal("", "authentication_failed"), "auth")
        self.assertEqual(ca.refusal("Invalid API key · Please run /login"), "auth")
        self.assertEqual(ca.refusal("You've hit your weekly limit"), "limit")
        self.assertIsNone(ca.refusal("Prompt is too long"))
        self.assertIsNone(ca.limit_from_usage({"status": "rejected", "overageStatus": "allowed", "resetsAt": 5}))
        self.assertEqual(ca.limit_from_usage({"status": "rejected", "overageStatus": "rejected", "resetsAt": 5}), 5.0)
        self.assertTrue(ca.credits_can_take_over(
            {"status": "rejected", "overageStatus": "allowed", "isUsingOverage": False}))
        self.assertFalse(ca.credits_can_take_over(
            {"status": "rejected", "overageStatus": "allowed", "isUsingOverage": True}))
        self.assertFalse(ca.credits_can_take_over(
            {"status": "rejected", "overageStatus": "rejected", "overageDisabledReason": "out_of_credits"}))
        # A plan-limit message must not lock the account until its reset date
        # while credits or usage credits can still pay.
        short = ca.mark_limited(ca.DEFAULT_ID, "You've hit your weekly limit · resets Nov 9, 11pm (America/Sao_Paulo)",
                                credits_pay=True)
        self.assertAlmostEqual(short - time.time(), ca.RATE_LIMIT_PAUSE, delta=5)

    def test_model_limit_is_not_an_account_limit(self) -> None:
        fable = {"status": "rejected", "rateLimitType": "seven_day_overage_included", "unifiedWindows": {
            "seven_day": {"status": "allowed"}, "seven_day_overage_included": {"status": "rejected"}}}
        self.assertEqual(ca.refusal(FABLE_LIMIT, "rate_limit"), "limit")
        self.assertEqual(ca.refusal("Fable 5 requires usage credits. Switch to another model to continue."), "limit")
        self.assertTrue(ca.model_scoped(FABLE_LIMIT, fable))
        self.assertTrue(ca.model_scoped(FABLE_LIMIT, None))
        self.assertTrue(ca.model_scoped("", fable))
        self.assertFalse(ca.model_scoped("You've hit your session limit · resets 6pm", {"rateLimitType": "five_hour"}))
        # A full 5-hour or 7-day window limits every model of the account.
        both = {**fable, "unifiedWindows": {**fable["unifiedWindows"], "seven_day": {"status": "rejected"}}}
        self.assertFalse(ca.model_scoped(FABLE_LIMIT, both))
        until = ca.mark_model_limited(ca.DEFAULT_ID, FABLE, FABLE_LIMIT, time.time() + 3600)
        self.assertGreater(until, time.time() + 3000)
        self.assertEqual(ca.pick().id, ca.DEFAULT_ID)
        self.assertEqual(ca.model_for(ca.DEFAULT_ID, FABLE), ca.MODEL_FALLBACK)
        self.assertEqual(ca.model_for(ca.DEFAULT_ID, "claude-sonnet-5-5"), "claude-sonnet-5-5")
        self.assertEqual(ca.model_for(ca.DEFAULT_ID, FABLE, now=until + 1), FABLE)
        row = ca.listing()["accounts"][0]
        self.assertEqual(row["status"], "ready")
        self.assertIn(f"{FABLE} is at its limit until", row["detail"])
        ca.clear(ca.DEFAULT_ID)
        self.assertEqual(ca.model_for(ca.DEFAULT_ID, FABLE), FABLE)


class SessionTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        reset()

    async def asyncTearDown(self) -> None:
        await REGISTRY.close()
        REGISTRY.sessions.clear()

    async def test_turn_uses_the_first_ready_account(self) -> None:
        ca.add_token("Work", TOKEN_A)
        ca.reorder([ca.accounts()[1].id, ca.DEFAULT_ID])
        reply, _ = await turn("s-first", "hi")
        self.assertEqual(reply, f"hello from {TOKEN_A}")
        state = ca.listing()["accounts"][0]
        self.assertEqual(state["turns"], 1)
        self.assertEqual(state["usage"]["unifiedWindows"]["five_hour"]["utilization"], 0.25)

    async def test_limit_moves_the_turn_to_the_next_account(self) -> None:
        a = ca.add_token("Work", TOKEN_A)
        b = ca.add_token("Spare", TOKEN_B)
        os.environ["FAKE_CLAUDE_LIMITED"] = f"default,{TOKEN_A}"
        reply, lines = await turn("s-switch", "do the task")
        self.assertEqual(reply, f"hello from {TOKEN_B}")
        self.assertNotIn("hit your session limit", reply)
        self.assertIn("The turn continues on 'Spare'", lines)
        starts = [e for e in log_lines() if "argv" in e]
        self.assertEqual([e["account"] for e in starts], ["default", TOKEN_A, TOKEN_B])
        session = starts[0]["argv"]
        self.assertNotIn("--resume", session)
        native = starts[1]["resume"]
        self.assertTrue(native)
        self.assertEqual(starts[2]["resume"], native)  # the same conversation on each account
        inputs = [e["input"] for e in log_lines() if "input" in e]
        self.assertEqual(len(inputs), 3)
        self.assertIn("do the task", inputs[2])
        self.assertIn("same turn on another account", inputs[2])
        rows = {r["id"]: r for r in ca.listing()["accounts"]}
        self.assertEqual(rows["default"]["status"], "limited")
        self.assertEqual(rows[a.id]["status"], "limited")
        self.assertGreater(rows[a.id]["limited_until"], time.time() + 3000)  # from the rate_limit_event
        self.assertEqual(rows[b.id]["status"], "ready")

    async def test_every_account_limited_raises_before_the_first_chunk(self) -> None:
        ca.add_token("Work", TOKEN_A)
        os.environ["FAKE_CLAUDE_LIMITED"] = f"default,{TOKEN_A}"
        with self.assertRaises(CLIUnavailableError) as caught:
            await turn("s-none", "do the task")
        self.assertIn("every Claude account is at its usage limit", str(caught.exception))
        starts = len([e for e in log_lines() if "argv" in e])
        # The next call is refused before a process starts or input is used.
        with self.assertRaises(CLIUnavailableError):
            await turn("s-none", "again")
        self.assertEqual(len([e for e in log_lines() if "argv" in e]), starts)

    async def test_refused_login_marks_the_account(self) -> None:
        a = ca.add_token("Work", TOKEN_A)
        ca.reorder([a.id, ca.DEFAULT_ID])
        os.environ["FAKE_CLAUDE_BADAUTH"] = TOKEN_A
        reply, lines = await turn("s-auth", "hi")
        self.assertEqual(reply, "hello from default")
        self.assertIn("its login was refused", lines)
        row = next(r for r in ca.listing()["accounts"] if r["id"] == a.id)
        self.assertEqual(row["status"], "login")

    async def test_credits_keep_the_turn_on_the_same_account(self) -> None:
        os.environ["FAKE_CLAUDE_CREDITS"] = "default"
        reply, lines = await turn("s-credits", "do the task")
        self.assertEqual(reply, "hello from default")
        self.assertIn("still has credits", lines)
        self.assertNotIn("hit your weekly limit", reply)
        row = next(r for r in ca.listing()["accounts"] if r["id"] == ca.DEFAULT_ID)
        self.assertEqual(row["status"], "ready")
        inputs = [e["input"] for e in log_lines() if "input" in e]
        self.assertEqual(len(inputs), 2)
        self.assertEqual(len([e for e in log_lines() if "argv" in e]), 1)

    async def test_credits_that_still_refuse_wait_minutes_not_the_plan_reset(self) -> None:
        ca.add_token("Spare", TOKEN_B)
        os.environ["FAKE_CLAUDE_CREDITS"] = "default"
        os.environ["FAKE_CLAUDE_CREDITS_STAY_LIMITED"] = "1"
        reply, lines = await turn("s-credits-fail", "do the task")
        self.assertEqual(reply, f"hello from {TOKEN_B}")
        self.assertIn("still has credits", lines)
        self.assertIn("The turn continues on 'Spare'", lines)
        row = next(r for r in ca.listing()["accounts"] if r["id"] == ca.DEFAULT_ID)
        self.assertEqual(row["status"], "limited")
        self.assertGreater(row["limited_until"], time.time() + 60)
        self.assertLess(row["limited_until"], time.time() + ca.RATE_LIMIT_PAUSE + 30)

    async def test_model_limit_switches_the_model_on_the_same_account(self) -> None:
        spare = ca.add_token("Spare", TOKEN_B)
        os.environ["FAKE_CLAUDE_MODEL_LIMITED"] = FABLE
        reply, lines = await turn("s-model", "do the task", FABLE)
        self.assertEqual(reply, "hello from default")
        self.assertNotIn("Fable limit", reply)
        self.assertIn(f"{FABLE} is at its limit until", lines)
        self.assertIn(f"The turn continues on {ca.MODEL_FALLBACK} on the same account", lines)
        starts = [e for e in log_lines() if "argv" in e]
        self.assertEqual([(e["account"], e["model"]) for e in starts],
                         [("default", FABLE), ("default", ca.MODEL_FALLBACK)])
        self.assertTrue(starts[1]["resume"])  # the same conversation on the other model
        inputs = [e["input"] for e in log_lines() if "input" in e]
        self.assertIn("same turn on another Claude model", inputs[-1])
        self.assertIn("do the task", inputs[-1])
        rows = {r["id"]: r for r in ca.listing()["accounts"]}
        self.assertEqual(rows["default"]["status"], "ready")
        self.assertIn(FABLE, rows["default"]["detail"])
        self.assertEqual(rows[spare.id]["turns"], 0)
        # The next turns use the other model at once, with no refused request.
        reply, lines = await turn("s-model", "next", FABLE)
        self.assertEqual(reply, "hello from default")
        reply, lines = await turn("s-model-2", "new session", FABLE)
        self.assertEqual(reply, "hello from default")
        self.assertNotIn("at its limit", lines)
        starts = [e for e in log_lines() if "argv" in e]
        self.assertEqual([(e["account"], e["model"]) for e in starts[2:]], [("default", ca.MODEL_FALLBACK)])
        # When the limit ends, the selected model is back.
        os.environ.pop("FAKE_CLAUDE_MODEL_LIMITED")
        ca.clear(ca.DEFAULT_ID)
        reply, _ = await turn("s-model", "fable again", FABLE)
        self.assertEqual(reply, "hello from default")
        starts = [e for e in log_lines() if "argv" in e]
        self.assertEqual((starts[-1]["model"], starts[-1]["resume"] is not None), (FABLE, True))

    async def test_model_limit_on_the_fallback_model_limits_the_account(self) -> None:
        os.environ["FAKE_CLAUDE_MODEL_LIMITED"] = f"{FABLE},{ca.MODEL_FALLBACK}"
        with self.assertRaises(CLIUnavailableError):
            await turn("s-model-both", "do the task", FABLE)
        starts = [e for e in log_lines() if "argv" in e]
        self.assertEqual([e["model"] for e in starts], [FABLE, ca.MODEL_FALLBACK])
        row = ca.listing()["accounts"][0]
        self.assertEqual(row["status"], "limited")

    async def test_freed_account_takes_the_next_turn(self) -> None:
        a = ca.add_token("Work", TOKEN_A)
        ca.reorder([a.id, ca.DEFAULT_ID])
        ca.mark_limited(a.id, "limit reached", time.time() + 3600)
        reply, _ = await turn("s-back", "one")
        self.assertEqual(reply, "hello from default")
        ca.clear(a.id)
        reply, _ = await turn("s-back", "two")
        self.assertEqual(reply, f"hello from {TOKEN_A}")
        starts = [e for e in log_lines() if "argv" in e]
        self.assertEqual(starts[-1]["account"], TOKEN_A)
        self.assertTrue(starts[-1]["resume"])

    async def test_account_test_turn(self) -> None:
        result = await ca.test(ca.DEFAULT_ID)
        self.assertTrue(result["ok"], result)
        row = ca.listing()["accounts"][0]
        self.assertEqual(row["identity"]["email"], "owner@example.com")
        self.assertTrue(row["tested"]["ok"])
        os.environ["FAKE_CLAUDE_LIMITED"] = "default"
        result = await ca.test(ca.DEFAULT_ID)
        self.assertFalse(result["ok"])
        self.assertEqual(ca.listing()["accounts"][0]["status"], "limited")


class LoginTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        reset()

    async def test_sign_in_stores_the_token(self) -> None:
        flow = await ca.start_login("Personal")
        await wait_for(lambda: flow.state == "waiting")
        self.assertTrue(flow.url.startswith("https://claude.com/cai/oauth/authorize?"))
        self.assertNotIn("\x1b", flow.url)
        await flow.submit("good-code")
        await wait_for(lambda: flow.final)
        self.assertEqual(flow.state, "done", flow.error)
        account = ca.get(flow.result)
        self.assertEqual(account.label, "Personal")
        path = ca.token_path(account.id)
        self.assertEqual(path.read_text().strip(), "sk-ant-oat01-" + "A" * 40 + "_fake-" + "b" * 20)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertNotIn("oat01", json.dumps(flow.public()))
        start = log_lines()[0]
        self.assertNotEqual(start["config"], str(Path.home() / ".claude"))  # ~/.claude does not change
        self.assertIsNone(start["display"])  # no browser opens on this machine
        await wait_for(lambda: flow._fd is None and not Path(start["config"]).exists())

    async def test_sign_in_again_replaces_the_token(self) -> None:
        a = ca.add_token("Work", TOKEN_A)
        ca.mark_auth(a.id, "Invalid API key")
        flow = await ca.start_login("", a.id)
        await wait_for(lambda: flow.state == "waiting")
        await flow.submit("good-code")
        await wait_for(lambda: flow.final)
        self.assertEqual(flow.result, a.id)
        self.assertEqual([x.id for x in ca.accounts()], [ca.DEFAULT_ID, a.id])
        self.assertEqual(ca.get(a.id).label, "Work")
        self.assertEqual(ca.pick(skip={ca.DEFAULT_ID}).id, a.id)

    async def test_wrong_code_fails_with_the_cli_message(self) -> None:
        flow = await ca.start_login("Personal")
        await wait_for(lambda: flow.state == "waiting")
        await flow.submit("bad-code")
        await wait_for(lambda: flow.final)
        self.assertEqual(flow.state, "failed")
        self.assertIn("Invalid code", flow.error)
        self.assertEqual([x.id for x in ca.accounts()], [ca.DEFAULT_ID])

    async def test_cancel(self) -> None:
        flow = await ca.start_login("Personal")
        await wait_for(lambda: flow.state == "waiting")
        flow.cancel()
        self.assertEqual(flow.state, "cancelled")
        with self.assertRaises(ValueError):
            await flow.submit("good-code")
        await wait_for(lambda: flow._fd is None)


def tearDownModule() -> None:
    ISOLATION.close()
    shutil.rmtree(ROOT, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
