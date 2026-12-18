"""Credit watch: almost exhausted providers and the resume schedules.

Fixture usage only. No provider call, no hub and no schedule is made.

    ~/.local/share/agentscope/venv/bin/python -m unittest tests.agentscope_hub.test_credit_watch -v
"""
from __future__ import annotations

import asyncio
import importlib.util
import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from agentscope_hub import credit_watch as cw  # noqa: E402

NOW = 1_800_000_000.0
T = 0.9


def sub(utilization=None, resets=None, status="allowed", *, limited_until=None, extra=None, model_limits=None,
        overage="rejected", account_status=None):
    """One Claude subscription account row in the shape of ``credit_watch.claude_rows``."""
    windows = {}
    if utilization is not None or resets is not None:
        row = {"status": status}
        if utilization is not None:
            row["utilization"] = utilization
        if resets is not None:
            row["resetsAt"] = resets
        windows["seven_day"] = row
    windows.update(extra or {})
    usage = {"overageStatus": overage, "isUsingOverage": False, "unifiedWindows": windows} if windows else None
    return {"kind": "token", "status": account_status or ("limited" if limited_until else "ready"),
            "limited_until": limited_until, "usage": usage, "model_limits": model_limits or {}}


def api(status="ready"):
    return {"kind": "api", "status": status, "limited_until": None, "usage": None, "model_limits": {}}


class ClaudeVerdictTests(unittest.TestCase):
    def test_one_high_one_low_does_not_trigger(self):
        v = cw.claude_verdict([sub(0.95, NOW + 3600), sub(0.2, NOW + 7200)], NOW, T)
        self.assertEqual(v.state, "ok")
        self.assertIsNone(v.recovers_at)

    def test_all_high_triggers_with_earliest_reset(self):
        rows = [sub(0.95, NOW + 7200), sub(0.91, NOW + 3600), sub(limited_until=NOW + 5400)]
        v = cw.claude_verdict(rows, NOW, T)
        self.assertEqual(v.state, "almost_exhausted")
        self.assertEqual(v.recovers_at, NOW + 3600)
        self.assertEqual((v.accounts, v.high), (3, 3))

    def test_account_frees_at_latest_of_its_high_windows(self):
        both = sub(0.95, NOW + 9000, extra={"five_hour": {"utilization": 0.97, "resetsAt": NOW + 1000}})
        v = cw.claude_verdict([both], NOW, T)
        self.assertEqual(v.recovers_at, NOW + 9000)

    def test_unknown_utilization_does_not_trigger(self):
        rows = [sub(0.95, NOW + 3600), sub(None, NOW + 3600), sub()]
        v = cw.claude_verdict(rows, NOW, T)
        self.assertEqual(v.state, "unknown")
        self.assertNotEqual(v.state, "almost_exhausted")
        self.assertEqual(v.unknown, 2)

    def test_api_key_that_can_take_over_does_not_trigger(self):
        v = cw.claude_verdict([sub(0.95, NOW + 3600), api("ready")], NOW, T)
        self.assertEqual(v.state, "ok")

    def test_api_key_after_a_billing_refusal_cannot_take_over(self):
        spent = dict(api("ready"), limited_until=NOW - 3600, limit_message="Credit balance is too low")
        self.assertEqual(cw.claude_verdict([sub(0.95, NOW + 3600), spent], NOW, T).state, "almost_exhausted")
        old = dict(spent, limited_until=NOW - cw.API_BILLING_MEMORY - 10)
        self.assertEqual(cw.claude_verdict([sub(0.95, NOW + 3600), old], NOW, T).state, "ok")
        rate = dict(spent, limit_message="429 too many requests")
        self.assertEqual(cw.claude_verdict([sub(0.95, NOW + 3600), rate], NOW, T).state, "ok")

    def test_candidate_models(self):
        fable = {"seven_day_overage_included": {"utilization": 0.1, "resetsAt": NOW + 4000}}
        rows = [sub(0.3, extra=fable, model_limits={"claude-sonnet-5-5": NOW + 10, "old": NOW - 10})]
        cards = {"agy": card("agy", "ready", [{"name": "gemini-4-neon-high", "utilization": 0.1}])}
        found = cw.candidate_models(cards, rows, NOW)
        self.assertIn("claude-fable-5-2", found["claude"])
        self.assertIn("claude-sonnet-5-5", found["claude"])
        self.assertNotIn("old", found["claude"])
        self.assertEqual(found["agy"], {"gemini-4-neon-high"})

    def test_held_api_key_and_signed_out_account_do_not_count(self):
        rows = [sub(0.95, NOW + 3600), api("limited"), api("nokey"), sub(0.1, account_status="login"),
                sub(0.1, account_status="off")]
        v = cw.claude_verdict(rows, NOW, T)
        self.assertEqual(v.state, "almost_exhausted")
        self.assertEqual(v.accounts, 1)

    def test_no_usable_account_is_unavailable(self):
        self.assertEqual(cw.claude_verdict([sub(account_status="off")], NOW, T).state, "unavailable")

    def test_spent_window_is_fresh_again(self):
        v = cw.claude_verdict([sub(0.99, NOW - 10)], NOW, T)
        self.assertEqual(v.state, "unknown")

    def test_rejected_window_counts_as_full(self):
        v = cw.claude_verdict([sub(None, NOW + 600, status="rejected")], NOW, T)
        self.assertEqual((v.state, v.recovers_at), ("almost_exhausted", NOW + 600))

    def test_high_window_without_reset_has_no_recovery_time(self):
        v = cw.claude_verdict([sub(0.95)], NOW, T)
        self.assertEqual((v.state, v.recovers_at), ("almost_exhausted", None))

    def test_usage_credits_can_pay(self):
        v = cw.claude_verdict([sub(0.99, NOW + 600, overage="allowed")], NOW, T)
        self.assertEqual(v.state, "ok")

    def test_threshold_is_configurable(self):
        rows = [sub(0.85, NOW + 600)]
        self.assertEqual(cw.claude_verdict(rows, NOW, 0.9).state, "ok")
        self.assertEqual(cw.claude_verdict(rows, NOW, 0.8).state, "almost_exhausted")

    def test_model_window_counts_only_for_its_model(self):
        fable = {"seven_day_overage_included": {"utilization": 1, "resetsAt": NOW + 4000, "status": "rejected"}}
        rows = [sub(0.3, NOW + 9000, extra=fable), sub(0.4, NOW + 9000, extra=fable)]
        self.assertEqual(cw.claude_verdict(rows, NOW, T).state, "ok")
        self.assertEqual(cw.claude_verdict(rows, NOW, T, "claude-opus-5-5").state, "ok")
        v = cw.claude_verdict(rows, NOW, T, "claude-fable-5-2")
        self.assertEqual((v.state, v.recovers_at), ("almost_exhausted", NOW + 4000))

    def test_model_lock_counts_only_for_its_model(self):
        rows = [sub(0.2, NOW + 9000, model_limits={"claude-fable-5-2": NOW + 3000})]
        self.assertEqual(cw.claude_verdict(rows, NOW, T).state, "ok")
        self.assertEqual(cw.claude_verdict(rows, NOW, T, "claude-fable-5-2").recovers_at, NOW + 3000)


def card(provider, status, windows):
    return {"id": provider, "status": status, "usage": {"windows": windows}}


class CardVerdictTests(unittest.TestCase):
    def test_codex_high_window(self):
        c = card("codex", "ready", [{"name": "5 h", "utilization": 0.2, "resetsAt": NOW + 100},
                                     {"name": "7 days", "utilization": 0.93, "resetsAt": NOW + 5000}])
        v = cw.combine("codex", None, [cw.card_level("codex", c, NOW, T)])
        self.assertEqual((v.state, v.recovers_at), ("almost_exhausted", NOW + 5000))

    def test_codex_credits_take_over(self):
        c = card("codex", "ready", [{"name": "7 days", "utilization": 1.0, "resetsAt": NOW + 5000}])
        self.assertEqual(cw.card_level("codex", c, NOW, T, takes_over=True).kind, "low")

    def test_unknown_card_and_missing_card(self):
        self.assertEqual(cw.card_level("grok", card("grok", "unknown", []), NOW, T).kind, "unknown")
        self.assertEqual(cw.card_level("grok", None, NOW, T).kind, "unknown")
        self.assertEqual(cw.card_level("grok", card("grok", "login", []), NOW, T).kind, "unusable")

    def test_limited_card_is_high(self):
        c = card("grok", "limited", [{"name": "7 days", "utilization": 1.0, "resetsAt": NOW + 800}])
        self.assertEqual(cw.card_level("grok", c, NOW, T).free_at, NOW + 800)

    def test_gemini_model_windows(self):
        c = card("agy", "ready", [{"name": "gemini-4-neon-high", "utilization": 0.95, "resetsAt": NOW + 100},
                                   {"name": "gemini-4-argon-high", "utilization": 0.1, "resetsAt": NOW + 900}])
        self.assertEqual(cw.card_level("agy", c, NOW, T).kind, "low")
        self.assertEqual(cw.card_level("agy", c, NOW, T, "gemini-4-neon-high").kind, "high")
        self.assertEqual(cw.card_level("agy", c, NOW, T, "gemini-4-argon-high").kind, "low")

    def test_evaluate_lists_provider_then_models(self):
        out = cw.evaluate({}, [sub(0.95, NOW + 100)], NOW, T, {"claude": {"claude-fable-5-2"}})
        self.assertEqual([v.model for v in out["claude"]], [None, "claude-fable-5-2"])
        self.assertEqual(out["codex"][0].state, "unknown")


def member(sid, provider="claude", model="claude-opus-5-5", active=True, current=()):
    return cw.Member(sid, f"agent{sid}", provider, model, set(current), active)


class TeamTests(unittest.TestCase):
    def verdicts(self, claude="almost_exhausted", fable=None):
        out = {p: [cw.Verdict(p, None, "ok")] for p in cw.PROVIDERS}
        out["claude"] = [cw.Verdict("claude", None, claude, NOW + 3600, 2, 2)]
        if fable:
            out["claude"].append(cw.Verdict("claude", "claude-fable-5-2", fable, NOW + 1800, 2, 2))
        return out

    def test_member_on_provider_marks_team(self):
        team = cw.Team("team1", member("lead", "codex", "gpt-6.2-sol"), [member("m1")])
        found = cw.affected([team], self.verdicts())
        self.assertEqual([(t.id, v.provider) for t, v in found], [("team1", "claude")])

    def test_current_cascade_step_marks_team(self):
        team = cw.Team("team1", member("lead", "codex", "gpt-6.2-sol"),
                       [member("m1", "agy", "gemini-4-neon-high", current={"claude"})])
        self.assertEqual(len(cw.affected([team], self.verdicts())), 1)

    def test_inactive_team_and_other_provider_are_left(self):
        idle = cw.Team("idle", member("lead", active=False), [member("m1", active=False)])
        other = cw.Team("other", member("lead2", "codex", "gpt-6.2-sol"), [])
        self.assertEqual(cw.affected([idle, other], self.verdicts()), [])

    def test_model_verdict_only_for_that_model(self):
        fable = cw.Team("fable", member("lead", "codex", "gpt-6.2-sol"), [member("m1", model="claude-fable-5-2")])
        opus = cw.Team("opus", member("lead2", "codex", "gpt-6.2-sol"), [member("m2")])
        found = cw.affected([fable, opus], self.verdicts(claude="ok", fable="almost_exhausted"))
        self.assertEqual([(t.id, v.model) for t, v in found], [("fable", "claude-fable-5-2")])

    def test_provider_of_session_config(self):
        chat = SimpleNamespace(type="claude_code_cli_credential", model_class="claude_code_cli",
                               model="claude-fable-5-2")
        self.assertEqual(cw.provider_of(SimpleNamespace(chat_model_config=chat)), ("claude", "claude-fable-5-2"))
        self.assertEqual(cw.provider_of(None), (None, None))


class ScheduleTextTests(unittest.TestCase):
    def test_names_are_stable(self):
        v = cw.Verdict("claude", None, "almost_exhausted", NOW + 3600.7)
        a = cw.schedule_name(v, "0123456789abcdef0123")
        self.assertEqual(a, f"auto-credits-claude-0123456789ab-{int(NOW + 3600)}")
        self.assertEqual(a, cw.schedule_name(cw.Verdict("claude", None, "almost_exhausted", NOW + 3600.2),
                                             "0123456789abcdef0123"))
        poll = cw.schedule_name(cw.Verdict("codex", None, "almost_exhausted", None), "t1")
        self.assertEqual(poll, "auto-credits-codex-t1-poll")
        fable = cw.schedule_name(cw.Verdict("claude", "claude-fable-5-2", "almost_exhausted", NOW), "t1")
        self.assertTrue(fable.startswith("auto-credits-claude-claude-fable-5-2-t1-"))

    def test_fire_window(self):
        v = cw.Verdict("claude", None, "almost_exhausted", NOW + 3600)
        start, end, cron = cw.fire_window(v, NOW)
        self.assertAlmostEqual(start.timestamp(), NOW + 3600 + cw.FIRE_DELAY, delta=60)
        self.assertEqual(cron, f"{start.minute} * * * *")
        self.assertEqual(str(start.tzinfo), cw.ZONE)
        self.assertGreater(end, start)
        start, end, _cron = cw.fire_window(cw.Verdict("grok", None, "almost_exhausted", None), NOW)
        self.assertAlmostEqual(start.timestamp(), NOW + cw.POLL_START, delta=60)
        self.assertEqual(end - start, timedelta(seconds=cw.WINDOW_POLL, minutes=5))

    def test_past_recovery_fires_soon(self):
        start, _end, _cron = cw.fire_window(cw.Verdict("claude", None, "almost_exhausted", NOW - 5000), NOW)
        self.assertAlmostEqual(start.timestamp(), NOW + 120, delta=60)

    def test_description_has_no_secret(self):
        v = cw.Verdict("claude", None, "almost_exhausted", NOW + 3600, 3, 3)
        text = cw.description("auto-credits-claude-t1-1", v, "sess01", "agent01")
        self.assertIn("resume --provider claude --name auto-credits-claude-t1-1 --session sess01 --agent agent01",
                      text)
        self.assertIn("Do not delete or change this schedule", text)
        for bad in ("sk-", "@", "token", "default", "api-", "e-mail"):
            self.assertNotIn(bad, text)
        with self.assertRaises(ValueError):
            cw.description("n", v, "sess; rm -rf /", "agent01")

    def test_fire_model_avoids_the_exhausted_provider(self):
        verdicts = {p: [cw.Verdict(p, None, "ok")] for p in cw.PROVIDERS}
        self.assertEqual(cw.fire_model(verdicts, "claude")[0], "codex")
        self.assertEqual(cw.fire_model(verdicts, "codex")[0], "claude")
        verdicts["codex"] = [cw.Verdict("codex", None, "almost_exhausted")]
        self.assertEqual(cw.fire_model(verdicts, "grok")[0], "claude")

    def test_schedule_record_passes_scheduler_validation(self):
        from agentscope.app._manager import SchedulerManager

        made = []

        class Storage:
            async def list_credentials(self, user):
                return [SimpleNamespace(id="cred1", data={"type": "codex_cli_credential"})]

            async def upsert_schedule(self, user, record):
                made.append(record)

        class Scheduler:
            validate_schedule = staticmethod(SchedulerManager.validate_schedule)

            async def notify_changed(self, schedule_id):
                made.append(schedule_id)

        app = SimpleNamespace(state=SimpleNamespace(storage=Storage(), scheduler_manager=Scheduler()))
        v = cw.Verdict("claude", None, "almost_exhausted", NOW + 3600)
        start, end, cron = cw.fire_window(v, NOW)
        sid = asyncio.run(cw.AppPort(app).create(name="auto-credits-claude-t1-1", text="x", agent_id="a1",
                                                 cron=cron, start=start, end=end, model=cw.FIRE_MODELS[0]))
        record = made[0]
        self.assertEqual(sid, record.id)
        self.assertEqual((record.data.timezone, record.data.ended_at), (cw.ZONE, end))
        self.assertEqual(record.data.chat_model_config.model, "gpt-6-luna")
        self.assertEqual(record.data.chat_model_config.parameters, {"effort": "low"})


class AppPortTeamTests(unittest.TestCase):
    def test_teams_read_sessions_and_activity(self):
        recent = datetime.now(timezone.utc).replace(tzinfo=None)  # the SQL storage keeps naive UTC
        old = recent - timedelta(days=3)

        def session(agent, model_class, model, changed):
            chat = SimpleNamespace(type=f"{model_class}_credential", model_class=model_class, model=model)
            return SimpleNamespace(agent_id=agent, updated_at=changed, config=SimpleNamespace(chat_model_config=chat))

        sessions = {"lead": session("mgr", "codex_cli", "gpt-6.2-sol", old),
                    "m1": session("w1", "claude_code_cli", "claude-fable-5-2", recent),
                    "lead2": session("mgr", "claude_code_cli", "claude-opus-5-5", old)}

        class Storage:
            async def list_teams(self, user):
                return [SimpleNamespace(id="t1", session_id="lead", leader_agent_id="mgr", data=SimpleNamespace(
                            members=[SimpleNamespace(session_id="m1", agent_id="w1")])),
                        SimpleNamespace(id="t2", session_id="lead2", leader_agent_id=None,
                                        data=SimpleNamespace(members=[]))]

            async def get_session(self, user, agent, sid):
                return sessions.get(sid)

        port = cw.AppPort(SimpleNamespace(state=SimpleNamespace(storage=Storage())))
        teams = asyncio.run(port.teams(12, {"lead": {"claude"}}, set()))
        self.assertEqual([t.id for t in teams], ["t1"])  # t2 has no leader agent id to read
        team = teams[0]
        self.assertTrue(team.active())
        self.assertEqual(team.uses(), {("codex", "gpt-6.2-sol"), ("claude", "claude-fable-5-2"), ("claude", None)})
        self.assertFalse(team.leader.active)
        running = asyncio.run(port.teams(12, {}, {"lead"}))[0]
        self.assertTrue(running.leader.active)


class FakePort:
    def __init__(self, teams):
        self._teams = teams
        self.records = []
        self.deleted = []
        self.fired_ids = set()

    async def teams(self, active_hours, live, running):
        return self._teams

    async def schedules(self):
        return list(self.records)

    async def fired(self, schedule_id):
        return schedule_id in self.fired_ids

    async def create(self, *, name, text, agent_id, cron, start, end, model):
        record = SimpleNamespace(id=f"s{len(self.records) + len(self.deleted)}", updated_at=datetime.now(timezone.utc),
                                 data=SimpleNamespace(name=name, description=text, enabled=True, ended_at=end,
                                                      agent_id=agent_id, cron=cron))
        self.records.append(record)
        return record.id

    async def delete(self, schedule_id):
        self.deleted.append(schedule_id)
        self.records = [r for r in self.records if r.id != schedule_id]


class WatcherTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        patcher = patch.object(cw, "CONFIG_FILE", Path(self.tmp.name) / "credit-watch.json")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)
        env = patch.dict(os.environ, {}, clear=False)
        env.start()
        os.environ.pop("AGENTSCOPE_HUB_CREDIT_THRESHOLD", None)
        self.addCleanup(env.stop)
        self.claude = [sub(0.95, NOW + 3600), sub(0.97, NOW + 7200)]
        self.team = cw.Team("teamA1234567890", member("lead"), [member("m1")])
        self.port = FakePort([self.team, cw.Team("idleteam", member("x", active=False), [])])

    def watcher(self):
        return cw.Watcher(self.port, cards=lambda now: {}, claude=lambda now: self.claude,
                          live=lambda: ({}, set()), codex_pays=lambda now: False)

    def test_one_schedule_per_provider_team_and_reset(self):
        w = self.watcher()
        state = asyncio.run(w.tick(NOW))
        self.assertEqual(len(self.port.records), 1)
        record = self.port.records[0]
        self.assertEqual(record.data.name, f"auto-credits-claude-teamA1234567-{int(NOW + 3600)}")
        self.assertEqual(record.data.agent_id, "agentlead")
        self.assertIn("--session lead --agent agentlead", record.data.description)
        self.assertIn(record.data.name, state["schedules"])
        asyncio.run(w.tick(NOW + 90))
        asyncio.run(w.tick(NOW + 180))
        self.assertEqual(len(self.port.records), 1)

    def test_no_schedule_when_one_account_is_low(self):
        self.claude = [sub(0.95, NOW + 3600), sub(0.1, NOW + 7200)]
        asyncio.run(self.watcher().tick(NOW))
        self.assertEqual(self.port.records, [])

    def test_settings_file_and_environment(self):
        cw.CONFIG_FILE.write_text('{"threshold": 0.8, "refresh": 0, "interval": 5}')
        conf = cw.settings()
        self.assertEqual((conf.threshold, conf.refresh, conf.interval), (0.8, 0.0, 30.0))
        with patch.dict(os.environ, {"AGENTSCOPE_HUB_CREDIT_THRESHOLD": "0.95"}):
            self.assertEqual(cw.settings().threshold, 0.95)

    def test_refresh_zero_reads_only_the_cache(self):
        cw.CONFIG_FILE.write_text('{"refresh": 0}')
        w = cw.Watcher(self.port)
        with patch("agentscope_hub.provider_usage.snapshot", side_effect=AssertionError("read")), \
                patch("agentscope_hub.provider_usage.cached", return_value={"providers": [{"id": "grok"}]}):
            self.assertEqual(list(w._cached_cards(NOW)), ["grok"])

    def test_disabled_watch_makes_no_schedule(self):
        cw.CONFIG_FILE.write_text('{"enabled": false}')
        state = asyncio.run(self.watcher().tick(NOW))
        self.assertEqual(self.port.records, [])
        self.assertEqual(state["providers"][0]["state"], "almost_exhausted")

    def test_changed_reset_replaces_a_schedule_that_did_not_fire(self):
        w = self.watcher()
        asyncio.run(w.tick(NOW))
        first = self.port.records[0].id
        self.claude = [sub(0.95, NOW + 20000), sub(0.97, NOW + 30000)]
        asyncio.run(w.tick(NOW + 90))
        self.assertEqual(self.port.deleted, [first])
        self.assertEqual([r.data.name for r in self.port.records],
                         [f"auto-credits-claude-teamA1234567-{int(NOW + 20000)}"])

    def test_a_fired_schedule_keeps_its_poll(self):
        w = self.watcher()
        asyncio.run(w.tick(NOW))
        self.port.fired_ids.add(self.port.records[0].id)
        self.claude = [sub(0.95, NOW + 20000), sub(0.97, NOW + 30000)]
        asyncio.run(w.tick(NOW + 90))
        self.assertEqual(len(self.port.records), 1)
        self.assertEqual(self.port.deleted, [])

    def test_model_window_schedules_only_the_team_on_that_model(self):
        fable = {"seven_day_overage_included": {"utilization": 1, "resetsAt": NOW + 4000, "status": "rejected"}}
        self.claude = [sub(0.3, NOW + 9000, extra=fable)]
        self.port._teams = [cw.Team("fableteam", member("lead", "codex", "gpt-6.2-sol"),
                                    [member("m1", model="claude-fable-5-2")]),
                            cw.Team("opusteam", member("lead2", "codex", "gpt-6.2-sol"), [member("m2")])]
        asyncio.run(self.watcher().tick(NOW))
        self.assertEqual([r.data.name for r in self.port.records],
                         [f"auto-credits-claude-claude-fable-5-2-fableteam-{int(NOW + 4000)}"])
        self.assertIn("--model claude-fable-5-2", self.port.records[0].data.description)

    def test_no_pressure_skips_the_team_scan(self):
        self.claude = [sub(0.2, NOW + 3600)]

        async def boom(*_args):
            raise AssertionError("the team scan ran")

        self.port.teams = boom
        asyncio.run(self.watcher().tick(NOW))

    def test_stale_schedules_are_deleted(self):
        w = self.watcher()
        asyncio.run(w.tick(NOW))
        record = self.port.records[0]
        record.data.enabled = False  # the fire woke the manager
        record.updated_at = datetime.fromtimestamp(NOW - cw.CLEANUP_GRACE - 10, timezone.utc)
        self.claude = [sub(0.2, NOW + 3600)]
        asyncio.run(w.tick(NOW + 90))
        self.assertEqual(self.port.deleted, [record.id])
        self.assertEqual(self.port.records, [])

    def test_public_state_has_no_account_detail(self):
        w = self.watcher()
        asyncio.run(w.tick(NOW))
        with patch("agentscope_hub.provider_usage.cached", return_value=None):
            state = w.public(NOW)
        claude = next(r for r in state["providers"] if r["provider"] == "claude" and r["model"] is None)
        self.assertEqual(claude["state"], "almost_exhausted")
        self.assertEqual(claude["recovers_at"], int(NOW + 3600))
        self.assertIn("almost exhausted, resets at", claude["text"])
        self.assertEqual(set(claude), {"provider", "model", "state", "recovers_at", "accounts", "high",
                                       "unknown", "text"})


def load_schedule_script():
    path = ROOT / "skills" / "manager-schedules" / "scripts" / "schedule.py"
    spec = importlib.util.spec_from_file_location("schedule_helper", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ScheduleHelperTests(unittest.TestCase):
    def setUp(self):
        self.mod = load_schedule_script()
        self.calls = []
        self.watch = {"providers": [{"provider": "claude", "model": None, "state": "ok", "text": "Claude: ok"}]}
        self.accounts = {"accounts": [{"enabled": True, "status": "ready"}]}

        def call(method, path, body=None):
            self.calls.append((method, path, body))
            if path == "/hub-api/credit-watch":
                return self.watch
            if path == "/hub-api/claude-accounts":
                return self.accounts
            if path == "/api/schedule/":
                return {"schedules": [{"id": "sch1", "data": {"name": "auto-credits-claude-t1-1"}}]}
            return {}

        self.mod.call = call

    def run_resume(self):
        out = io.StringIO()
        with redirect_stdout(out):
            code = self.mod.resume("claude", "", "auto-credits-claude-t1-1", "sess1", "agent1")
        return code, out.getvalue()

    def test_resume_wakes_the_manager_when_ready(self):
        code, out = self.run_resume()
        self.assertEqual(code, 0, out)
        self.assertIn(("PATCH", "/api/schedule/sch1", {"enabled": False}), self.calls)
        post = next(c for c in self.calls if c[0] == "POST")
        self.assertEqual(post[1], "/api/sessions/sess1/queue?agent_id=agent1")
        text = post[2]["content"][0]["text"]
        self.assertIn("Claude has usage credits again", text)
        self.assertIn("last completed step", text)
        self.assertNotIn("sk-", text)
        self.assertFalse(any(c[0] == "DELETE" for c in self.calls))

    def test_resume_waits_while_almost_exhausted(self):
        self.watch["providers"][0].update(state="almost_exhausted", text="Claude: almost exhausted, resets at x")
        code, out = self.run_resume()
        self.assertEqual(code, 1)
        self.assertIn("not ready", out)
        self.assertFalse(any(c[0] in ("PATCH", "POST", "DELETE") for c in self.calls))

    def test_resume_waits_while_limited(self):
        self.accounts = {"accounts": [{"enabled": True, "status": "limited", "limited_until": NOW}]}
        code, _out = self.run_resume()
        self.assertEqual(code, 1)
        self.assertFalse(any(c[0] == "POST" for c in self.calls))

    def test_ready_prints_the_watch_line(self):
        self.watch["providers"][0].update(state="almost_exhausted", text="Claude: almost exhausted, resets at x")
        out = io.StringIO()
        with redirect_stdout(out):
            code = self.mod.ready("claude")
        self.assertEqual(code, 0)
        self.assertIn("almost exhausted", out.getvalue())


if __name__ == "__main__":
    unittest.main()
