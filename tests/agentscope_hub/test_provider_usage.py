"""Parsers for Codex, Grok and Antigravity usage on the accounts page.

No network and no token. A missing value stays unknown.

    ~/.local/share/agentscope/venv/bin/python -m unittest tests.agentscope_hub.test_provider_usage -v
"""
from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from agentscope_hub import provider_usage as pu  # noqa: E402


def _stamp(text: str) -> int:
    return int(datetime.fromisoformat(text).timestamp())


class ProviderUsageTests(unittest.TestCase):
    def setUp(self) -> None:
        self._cache, self._at = pu._CACHE, pu._CACHE_AT
        pu._CACHE, pu._CACHE_AT = None, 0.0

    def tearDown(self) -> None:
        pu._CACHE, pu._CACHE_AT = self._cache, self._at

    def test_codex_full_window_hides_account_id(self) -> None:
        card = pu.parse_codex({
            "ordinaryUsageAllowed": False,
            "accountId": "secret-account",
            "planType": "promax",
            "rateLimits": {
                "primary": {"usedPercent": 100, "windowDurationMins": 10080, "resetsAt": 1794210114},
                "secondary": None,
            },
            "credits": {"hasCredits": False, "unlimited": False, "balance": "0"},
        })
        self.assertEqual(card["status"], "limited")
        self.assertEqual(card["usage"]["windows"][0]["name"], "7 days")
        self.assertEqual(card["usage"]["windows"][0]["utilization"], 1.0)
        self.assertEqual(card["usage"]["windows"][0]["resetsAt"], 1794210114)
        self.assertIn("No credits.", card["detail"])
        text = json.dumps(card)
        self.assertNotIn("secret-account", text)
        self.assertNotIn("accountId", text)

    def test_codex_credits_stay_ready_when_the_window_is_full(self) -> None:
        payload = {
            "ordinaryUsageAllowed": False,
            "accountId": "secret-account",
            "rateLimits": {
                "primary": {"usedPercent": 100, "windowDurationMins": 10080, "resetsAt": 1794210114},
                "spendControlReached": False,
                "credits": {"hasCredits": True, "unlimited": False},
            },
        }
        self.assertIs(pu.credits_open_flag(payload), True)
        card = pu.parse_codex(payload)
        self.assertEqual(card["status"], "ready")
        self.assertIn("Credits are available.", card["detail"])
        self.assertNotIn("secret-account", json.dumps(card))
        blocked = {
            "ordinaryUsageAllowed": False,
            "rateLimits": {
                "spendControlReached": True,
                "credits": {"hasCredits": True, "unlimited": False},
                "primary": {"usedPercent": 100, "windowDurationMins": 10080, "resetsAt": 10},
            },
        }
        self.assertIs(pu.credits_open_flag(blocked), False)
        self.assertEqual(pu.parse_codex(blocked)["status"], "limited")
        self.assertIsNone(pu.credits_open_flag({}))

    def test_codex_five_hour_partial(self) -> None:
        card = pu.parse_codex({
            "ordinaryUsageAllowed": True,
            "rateLimits": {"primary": {"usedPercent": 40, "windowDurationMins": 300, "resetsAt": 10}},
        })
        self.assertEqual(card["status"], "ready")
        self.assertEqual(card["usage"]["windows"][0]["name"], "5 h")
        self.assertAlmostEqual(card["usage"]["windows"][0]["utilization"], 0.4)

    def test_codex_missing_is_unknown(self) -> None:
        card = pu.parse_codex({})
        self.assertEqual(card["status"], "unknown")
        self.assertEqual(card["usage"]["windows"], [])

    def test_grok_weekly_and_products_drop_payment(self) -> None:
        card = pu.parse_grok({"config": {
            "currentPeriod": {"type": "USAGE_PERIOD_TYPE_WEEKLY"},
            "creditUsagePercent": 6.0,
            "productUsage": [
                {"product": "GrokBuild", "usagePercent": 4.0},
                {"product": "GrokBot", "usagePercent": 2.0},
            ],
            "billingPeriodEnd": "2026-11-06T19:39:30.965+00:00",
            "prepaidBalance": {"secret": 1},
            "topUpMethod": "TOP_UP_METHOD_SAVED_PAYMENT_METHOD",
            "email": "person@example.com",
        }})
        self.assertEqual(card["status"], "ready")
        self.assertEqual([item["name"] for item in card["usage"]["windows"]], ["7 days", "Grok Build", "Grok Bot"])
        self.assertAlmostEqual(card["usage"]["windows"][0]["utilization"], 0.06)
        self.assertEqual(
            card["usage"]["windows"][0]["resetsAt"],
            _stamp("2026-11-06T19:39:30.965000+00:00"),
        )
        text = json.dumps(card)
        self.assertNotIn("prepaid", text)
        self.assertNotIn("topUp", text)
        self.assertNotIn("person@example.com", text)
        self.assertNotIn("secret", text)

    def test_grok_missing_is_unknown(self) -> None:
        card = pu.parse_grok({"config": {"prepaidBalance": {"amount": 0}}})
        self.assertEqual(card["status"], "unknown")
        self.assertEqual(card["usage"]["windows"], [])

    def test_antigravity_inverts_remaining_fraction(self) -> None:
        card = pu.parse_antigravity({"groups": [{
            "displayName": "Claude and GPT models",
            "description": "secret model note",
            "buckets": [
                {"bucketId": "3p-weekly", "window": "weekly", "remainingFraction": 1,
                 "resetTime": "2026-11-13T18:30:04Z"},
                {"bucketId": "3p-5h", "window": "5h", "remainingFraction": 0.25,
                 "resetTime": "2026-11-06T23:30:04Z"},
            ],
        }]})
        by_name = {item["name"]: item for item in card["usage"]["windows"]}
        self.assertEqual(by_name["7 days"]["utilization"], 0.0)
        self.assertAlmostEqual(by_name["5 h"]["utilization"], 0.75)
        self.assertEqual(by_name["7 days"]["resetsAt"], _stamp("2026-11-13T18:30:04+00:00"))
        self.assertEqual(card["status"], "ready")
        self.assertEqual(card["detail"], "Claude and GPT models")
        self.assertNotIn("secret", json.dumps(card))

    def test_antigravity_empty_bucket_is_limited(self) -> None:
        card = pu.parse_antigravity({"groups": [{"buckets": [
            {"window": "weekly", "remainingFraction": 0, "resetTime": "2026-11-13T18:30:04Z"},
        ]}]})
        self.assertEqual(card["status"], "limited")
        self.assertEqual(card["usage"]["windows"][0]["utilization"], 1.0)

    def test_antigravity_missing_is_unknown(self) -> None:
        card = pu.parse_antigravity({"groups": [{"buckets": [{"window": "weekly"}]}]})
        self.assertEqual(card["status"], "unknown")
        self.assertEqual(card["usage"]["windows"], [])

    def test_antigravity_gemini_beats_full_claude_rows(self) -> None:
        # The summary group can stay full while every Gemini model is exhausted.
        card = pu.parse_antigravity({"buckets": [
            {"modelId": "claude-opus-5-5-high", "remainingFraction": 1,
             "resetTime": "2026-11-28T23:29:40Z", "tokenType": "WTUS"},
            {"modelId": "gpt-oss-120b-medium", "remainingFraction": 1,
             "resetTime": "2026-11-28T23:29:40Z"},
            {"modelId": "gemini-3.5-flash-lite", "remainingFraction": 0,
             "resetTime": "2026-11-28T19:58:42Z"},
            {"modelId": "gemini-4-hydrogen-sonar", "remainingFraction": 0,
             "resetTime": "2026-11-28T19:58:42Z"},
        ]})
        self.assertEqual(card["status"], "limited")
        self.assertEqual(card["detail"], "Gemini models")
        self.assertEqual(len(card["usage"]["windows"]), 1)
        window = card["usage"]["windows"][0]
        self.assertEqual(window["name"], "Gemini")
        self.assertEqual(window["utilization"], 1.0)
        self.assertEqual(window["resetsAt"], _stamp("2026-11-28T19:58:42+00:00"))
        text = json.dumps(card)
        self.assertNotIn("claude", text)
        self.assertNotIn("gpt-oss", text)
        self.assertNotIn("WTUS", text)

    def test_antigravity_gemini_partial_is_ready(self) -> None:
        card = pu.parse_antigravity({"buckets": [
            {"modelId": "claude-opus-5-5-high", "remainingFraction": 0},
            {"modelId": "gemini-3.5-flash-lite", "remainingFraction": 0.4,
             "resetTime": "2026-11-28T19:58:42Z"},
        ]})
        self.assertEqual(card["status"], "ready")
        self.assertAlmostEqual(card["usage"]["windows"][0]["utilization"], 0.6)

    def test_antigravity_split_gemini_rows_stay_separate(self) -> None:
        card = pu.parse_antigravity({"buckets": [
            {"modelId": "gemini-3.5-flash-lite", "remainingFraction": 0,
             "resetTime": "2026-11-28T19:58:42Z"},
            {"modelId": "gemini-2.5-flash", "remainingFraction": 0.5,
             "resetTime": "2026-11-28T23:00:00Z"},
        ]})
        self.assertEqual(card["status"], "limited")
        names = [item["name"] for item in card["usage"]["windows"]]
        self.assertEqual(names, ["gemini-3.5-flash-lite", "gemini-2.5-flash"])

    def test_antigravity_claude_only_model_list_is_unknown(self) -> None:
        card = pu.parse_antigravity({"buckets": [
            {"modelId": "claude-opus-5-5-high", "remainingFraction": 1},
        ]})
        self.assertEqual(card["status"], "unknown")
        self.assertEqual(card["usage"]["windows"], [])

    def test_cache_and_failure_text(self) -> None:
        calls = {"n": 0}

        def fake():
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("sk-secret-token")
            return pu.card("codex", "ready")

        with patch.object(pu, "_READERS", (("codex", fake),)):
            first = pu.snapshot(now=1000)
            second = pu.snapshot(now=1030)
            third = pu.snapshot(now=1061)
        self.assertEqual(calls["n"], 2)
        self.assertEqual(first["providers"][0]["status"], "unknown")
        self.assertEqual(first["providers"][0]["detail"], "Usage is not available.")
        self.assertEqual(second, first)  # from the cache; only the API step is read again
        self.assertIn(first["providers"][0]["api"]["state"], {"available", "in use", "exhausted", "no key"})
        self.assertEqual(third["providers"][0]["status"], "ready")
        self.assertNotIn("sk-secret-token", json.dumps(first) + json.dumps(third))

    def test_missing_cli_is_off(self) -> None:
        with patch.object(pu.shutil, "which", return_value=None):
            self.assertEqual(pu.read_codex()["status"], "off")

    def test_antigravity_sends_cli_user_agent(self) -> None:
        payload = {"groups": [{"displayName": "Claude and GPT models", "buckets": [
            {"window": "weekly", "remainingFraction": 1, "resetTime": "2026-11-13T18:30:04Z"},
        ]}]}

        class Resp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return json.dumps(payload).encode()

        seen = {}

        def fake_urlopen(req, timeout=10):
            seen["ua"] = req.get_header("User-agent")
            return Resp()

        with patch.object(pu, "_agy_secret", return_value={
            "token": {"access_token": "x" * 30, "expiry": "2099-01-01T00:00:00Z"},
        }), patch.object(pu.shutil, "which", side_effect=lambda name: "/bin/secret-tool" if name == "secret-tool" else None), \
                patch.object(pu.urllib.request, "urlopen", fake_urlopen):
            card = pu.read_antigravity()
        self.assertEqual(seen["ua"], "antigravity")
        self.assertEqual(card["status"], "ready")
        self.assertEqual(card["usage"]["windows"][0]["utilization"], 0.0)


class GrokSignInTest(unittest.TestCase):
    """The 6-hour OIDC access token must not show as a sign-out (2026-11-24)."""

    OLD, NEW = "o" * 40, "n" * 40
    BILLING = {"config": {"usageLimits": []}}

    def setUp(self) -> None:
        self.disk = {"token": self.OLD, "expiry": 1000.0}
        self.runs: list[str] = []

    def login(self):
        return self.disk["token"], self.disk["expiry"]

    def cli(self, *, refreshes: bool):
        def run(argv, **kwargs):
            self.runs.append(kwargs["env"]["GROK_AUTH_EARLY_INVALIDATION_SECS"])
            if refreshes:
                self.disk.update(token=self.NEW, expiry=time.time() + 21600)
        return run

    def read(self, *, refreshes: bool, billing):
        with patch.object(pu, "_grok_login", self.login), \
                patch.object(pu.shutil, "which", return_value="/bin/grok"), \
                patch.object(pu.subprocess, "run", self.cli(refreshes=refreshes)), \
                patch.object(pu, "_grok_billing", billing), \
                patch.object(pu, "parse_grok", lambda body: pu.card("grok", "ready")):
            return pu._safe("grok", pu.read_grok)

    def test_expired_token_is_refreshed_before_the_request(self) -> None:
        seen = []

        def billing(token):
            seen.append(token)
            if token != self.NEW:
                raise pu._Auth
            return self.BILLING

        card = self.read(refreshes=True, billing=billing)
        self.assertEqual(card["status"], "ready")
        self.assertEqual(seen, [self.NEW])
        self.assertEqual(self.runs, ["300"])

    def test_valid_token_does_not_run_the_cli(self) -> None:
        self.disk["expiry"] = time.time() + 3600
        card = self.read(refreshes=True, billing=lambda token: self.BILLING)
        self.assertEqual(card["status"], "ready")
        self.assertEqual(self.runs, [])

    def test_refused_token_forces_one_refresh(self) -> None:
        self.disk["expiry"] = time.time() + 3600
        seen = []

        def billing(token):
            seen.append(token)
            if token == self.OLD:
                raise pu._Auth
            return self.BILLING

        card = self.read(refreshes=True, billing=billing)
        self.assertEqual(card["status"], "ready")
        self.assertEqual(seen, [self.OLD, self.NEW])
        self.assertEqual(self.runs, [str(pu._GROK_FORCE)])

    def test_failed_refresh_asks_for_a_sign_in(self) -> None:
        def billing(token):
            raise pu._Auth

        card = self.read(refreshes=False, billing=billing)
        self.assertEqual(card["status"], "login")
        self.assertEqual(card["detail"], "Sign in again.")
        self.assertEqual(self.runs, ["300", str(pu._GROK_FORCE)])

    def test_refresh_command_names_no_token(self) -> None:
        with patch.object(pu, "_grok_login", self.login), \
                patch.object(pu.shutil, "which", return_value="/bin/grok"), \
                patch.object(pu.subprocess, "run", self.cli(refreshes=True)):
            line = pu.refresh_grok(1800)
        self.assertTrue(line.startswith("Refreshed. The Grok access token is valid until "), line)
        self.assertNotIn(self.NEW, line)
        self.assertEqual(self.runs, ["1800"])

    def test_login_reads_key_and_expiry(self) -> None:
        with tempfile.TemporaryDirectory() as home:
            path = Path(home) / ".grok"
            path.mkdir()
            (path / "auth.json").write_text(json.dumps({"https://auth.x.ai::id": {
                "key": self.OLD, "refresh_token": "r" * 40, "expires_at": "2026-11-24T14:16:33.555946809Z",
            }}))
            with patch.object(pu.Path, "home", return_value=Path(home)):
                token, expiry = pu._grok_login()
        self.assertEqual(token, self.OLD)
        self.assertEqual(int(expiry), int(datetime.fromisoformat("2026-11-24T14:16:33+00:00").timestamp()))


if __name__ == "__main__":
    unittest.main()
