"""Read-only usage for the CLIs that follow Claude on the accounts page.

The account list polls every 5 seconds. These reads stay on a 60 second
cache so that poll does not call Codex, Grok or Antigravity.

No token, email, account id, top-up method or prepaid balance leaves this
module. A missing value stays unknown. It is not zero.
"""
from __future__ import annotations

import json
import os
import re
import selectors
import shutil
import signal
import subprocess
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from agentscope_hub import codex_api, gmt3

# Same model names as PROVIDER_CHAIN in cli_models.py.
SPECS = {
    "codex": ("Codex", "gpt-6.2-astra"),
    "grok": ("Grok", "grok-4.7"),
    "agy": ("Antigravity", "gemini-4-argon-high"),
}
_TTL = 60.0
_LOCK = threading.Lock()
_CACHE: dict | None = None
_CACHE_AT = 0.0
_UA: str | None = None
# Same margin as the Grok CLI default. A margin above the 6-hour token life forces a refresh.
_GROK_EARLY = 300
_GROK_FORCE = 86400

# The summary call returns only the Claude and GPT group. Gemini quota is here.
_AGY_QUOTA = "https://daily-cloudcode-pa.googleapis.com/v1internal:retrieveUserQuota"
_GROK_BILLING = "https://cli-chat-proxy.grok.com/v1/billing?format=credits"
_PERIODS = {
    "USAGE_PERIOD_TYPE_WEEKLY": "7 days",
    "USAGE_PERIOD_TYPE_DAILY": "1 day",
    "USAGE_PERIOD_TYPE_MONTHLY": "month",
}
_PRODUCTS = {"GrokBuild": "Grok Build", "GrokBot": "Grok Bot"}
_AGY_WINDOWS = {"weekly": "7 days", "5h": "5 h", "five_hour": "5 h"}


class _Auth(Exception):
    """The provider rejected the login. The message stays empty."""


def card(name: str, status: str, detail: str = "", windows: list | None = None) -> dict:
    label, model = SPECS[name]
    row = {
        "id": name,
        "label": label,
        "model": model,
        "status": status,
        "usage": {"windows": windows or []},
        "checked_at": int(time.time()),
    }
    if detail:
        row["detail"] = detail
    return row


def _window(name: str, used: float, resets_at: float | None) -> dict | None:
    if isinstance(used, bool) or not isinstance(used, (int, float)) or used < 0 or used > 1:
        return None
    row: dict = {"name": name, "utilization": round(float(used), 4)}
    if isinstance(resets_at, (int, float)) and not isinstance(resets_at, bool) and resets_at > 0:
        row["resetsAt"] = int(resets_at)
    return row


def epoch(value) -> float | None:
    """Unix seconds from a number or an RFC3339 string. Nanoseconds are cut."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str) or not value.strip():
        return None
    text = re.sub(r"(\.\d{6})\d+", r"\1", value.strip().replace("Z", "+00:00"))
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _mins_name(mins) -> str:
    if mins == 300:
        return "5 h"
    if mins == 10080:
        return "7 days"
    if isinstance(mins, bool) or not isinstance(mins, (int, float)) or mins <= 0:
        return "window"
    if mins % 1440 == 0:
        days = int(mins // 1440)
        return "1 day" if days == 1 else f"{days} days"
    if mins % 60 == 0:
        return f"{int(mins // 60)} h"
    return f"{int(mins)} min"


def _credit_line(credits: dict) -> str:
    if credits.get("unlimited") is True:
        return "Credits do not have a limit."
    if credits.get("hasCredits") is True:
        balance = credits.get("balance")
        if isinstance(balance, str) and re.fullmatch(r"\d+(\.\d+)?", balance) and balance != "0":
            return f"Credits: {balance}."
        return "Credits are available."
    if credits.get("hasCredits") is False:
        return "No credits."
    return ""


def credits_open_flag(payload: dict) -> bool | None:
    """True when Codex credits can pay. A missing field stays unknown.

    Included plan usage and these credits are separate. A full plan window
    does not hide credits. ``spendControlReached`` does. The balance stays here.
    """
    if not isinstance(payload, dict):
        return None
    limits = payload.get("rateLimits") if isinstance(payload.get("rateLimits"), dict) else {}
    if limits.get("spendControlReached") is True:
        return False
    credits = payload.get("credits") if isinstance(payload.get("credits"), dict) else None
    if not isinstance(credits, dict):
        credits = limits.get("credits") if isinstance(limits.get("credits"), dict) else None
    if not isinstance(credits, dict):
        return None
    if credits.get("unlimited") is True or credits.get("hasCredits") is True:
        return True
    if credits.get("hasCredits") is False or credits.get("unlimited") is False:
        return False
    return None


def parse_codex(payload: dict) -> dict:
    """Plan windows use usedPercent (0–100). Credits are a separate line."""
    if not isinstance(payload, dict):
        payload = {}
    limits = payload.get("rateLimits") if isinstance(payload.get("rateLimits"), dict) else {}
    windows = []
    for key in ("primary", "secondary"):
        row = limits.get(key)
        if not isinstance(row, dict):
            continue
        pct = row.get("usedPercent")
        if isinstance(pct, bool) or not isinstance(pct, (int, float)) or not 0 <= pct <= 100:
            continue
        item = _window(_mins_name(row.get("windowDurationMins")), pct / 100, epoch(row.get("resetsAt")))
        if item:
            windows.append(item)
    credits = payload.get("credits")
    if not isinstance(credits, dict):
        credits = limits.get("credits") if isinstance(limits.get("credits"), dict) else {}
    allowed = payload.get("ordinaryUsageAllowed")
    # Credits stay ready when the included window is full. Spend control does not.
    if limits.get("spendControlReached") is True:
        status = "limited"
    elif allowed is True or credits_open_flag(payload) is True:
        status = "ready"
    elif allowed is False:
        status = "limited"
    elif windows and all(item["utilization"] < 1 for item in windows):
        status = "ready"
    elif windows:
        status = "limited"
    else:
        status = "unknown"
    parts = []
    plan = payload.get("planType")
    if isinstance(plan, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,32}", plan):
        parts.append(f"Plan: {plan}.")
    credit = _credit_line(credits)
    if credit:
        parts.append(credit)
    return card("codex", status, " ".join(parts), windows)


def parse_grok(payload: dict) -> dict:
    """creditUsagePercent and each product usagePercent are 0–100 used."""
    if not isinstance(payload, dict):
        payload = {}
    config = payload.get("config") if isinstance(payload.get("config"), dict) else payload
    period = config.get("currentPeriod") if isinstance(config.get("currentPeriod"), dict) else {}
    name = _PERIODS.get(period.get("type"), "usage")
    end = epoch(config.get("billingPeriodEnd") or period.get("end"))
    windows = []
    pct = config.get("creditUsagePercent")
    if not isinstance(pct, bool) and isinstance(pct, (int, float)) and 0 <= pct <= 100:
        item = _window(name, pct / 100, end)
        if item:
            windows.append(item)
    products = config.get("productUsage")
    if isinstance(products, list):
        for row in products:
            if not isinstance(row, dict):
                continue
            product = row.get("product")
            used = row.get("usagePercent")
            known = isinstance(product, str) and (product in _PRODUCTS or re.fullmatch(r"[A-Za-z0-9 _-]{1,40}", product))
            if not known:
                continue
            if isinstance(used, bool) or not isinstance(used, (int, float)) or not 0 <= used <= 100:
                continue
            item = _window(_PRODUCTS.get(product, product), used / 100, end)
            if item:
                windows.append(item)
    if not windows:
        status = "unknown"
    elif (not isinstance(pct, bool) and isinstance(pct, (int, float)) and pct >= 100) or any(
        item["utilization"] >= 1 for item in windows
    ):
        status = "limited"
    else:
        status = "ready"
    return card("grok", status, "", windows)


def _agy_buckets(payload: dict) -> list[tuple[str, dict]]:
    found: list[tuple[str, dict]] = []
    groups = payload.get("groups") or payload.get("quotaGroups") or []
    if isinstance(groups, dict):
        groups = list(groups.values())
    if isinstance(groups, list):
        for group in groups:
            if not isinstance(group, dict):
                continue
            label = group.get("displayName") if isinstance(group.get("displayName"), str) else ""
            buckets = group.get("buckets") or group.get("quotaBuckets") or []
            if isinstance(buckets, dict):
                buckets = list(buckets.values())
            if isinstance(buckets, list):
                found.extend((label, bucket) for bucket in buckets if isinstance(bucket, dict))
    top = payload.get("buckets") or []
    if isinstance(top, list):
        found.extend(("", bucket) for bucket in top if isinstance(bucket, dict))
    return found


def _gemini_rows(payload: dict) -> list | None:
    """Gemini rows from retrieveUserQuota. None when the payload has no model id.

    Claude and GPT rows in that list are a different pool. They can stay full
    while every Gemini model is exhausted, so the card does not use them.
    """
    buckets = payload.get("buckets")
    if not isinstance(buckets, list):
        return None
    saw_model = False
    rows = []
    for bucket in buckets:
        if not isinstance(bucket, dict) or not isinstance(bucket.get("modelId"), str):
            continue
        saw_model = True
        model = bucket["modelId"]
        if not model.startswith("gemini"):
            continue
        remaining = bucket.get("remainingFraction")
        if isinstance(remaining, bool) or not isinstance(remaining, (int, float)) or not 0 <= remaining <= 1:
            continue
        rows.append((model, float(remaining), epoch(bucket.get("resetTime"))))
    return rows if saw_model else None


def _gemini_card(rows: list) -> dict:
    windows = []
    if rows:
        same = {(round(rem, 4), reset) for _, rem, reset in rows}
        if len(same) == 1:
            rem, reset = next(iter(same))
            item = _window("Gemini", 1 - rem, reset)
            if item:
                windows.append(item)
        else:
            for model, rem, reset in rows:
                name = model if re.fullmatch(r"[A-Za-z0-9._-]{1,48}", model) else "Gemini"
                item = _window(name, 1 - rem, reset)
                if item:
                    windows.append(item)
    if not windows:
        return card("agy", "unknown")
    status = "limited" if any(item["utilization"] >= 1 for item in windows) else "ready"
    return card("agy", status, "Gemini models", windows)


def parse_antigravity(payload: dict) -> dict:
    """remainingFraction is the part left. The bar uses 1 - remaining.

    A model list wins over the summary groups. The summary groups are the
    Claude and GPT pool.
    """
    if not isinstance(payload, dict):
        payload = {}
    gemini = _gemini_rows(payload)
    if gemini is not None:
        return _gemini_card(gemini)
    windows = []
    labels = []
    for label, bucket in _agy_buckets(payload):
        if label and label not in labels and re.fullmatch(r"[A-Za-z0-9 ,._-]{1,60}", label):
            labels.append(label)
        remaining = bucket.get("remainingFraction")
        if isinstance(remaining, bool) or not isinstance(remaining, (int, float)) or not 0 <= remaining <= 1:
            continue
        kind = bucket.get("window")
        name = _AGY_WINDOWS.get(kind, "")
        if not name:
            shown = bucket.get("displayName")
            name = shown if isinstance(shown, str) and re.fullmatch(r"[A-Za-z0-9 ]{1,40}", shown) else "window"
        item = _window(name, 1 - remaining, epoch(bucket.get("resetTime")))
        if item:
            windows.append(item)
    if not windows:
        status = "unknown"
    elif any(item["utilization"] >= 1 for item in windows):
        status = "limited"
    else:
        status = "ready"
    return card("agy", status, " · ".join(labels), windows)


def _stop(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except OSError:
            proc.terminate()
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                proc.kill()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass  # not reaped yet; Popen reaps it later, and the read already has its result
    for stream in (proc.stdin, proc.stdout):
        if stream:
            stream.close()


class _Rpc:
    """One JSON-lines call. The method result is the only text that is kept."""

    def __init__(self, argv: list[str], timeout: float = 12) -> None:
        self.timeout = timeout
        self.proc = subprocess.Popen(
            argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            cwd="/tmp", start_new_session=True,
        )
        self.sel = selectors.DefaultSelector()
        self.sel.register(self.proc.stdout, selectors.EVENT_READ)
        self.buf = b""
        self.seq = 0

    def send(self, message: dict) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write((json.dumps(message) + "\n").encode())
        self.proc.stdin.flush()

    def _one(self, match) -> dict:
        deadline = time.monotonic() + self.timeout
        while time.monotonic() < deadline:
            while b"\n" in self.buf:
                raw, self.buf = self.buf.split(b"\n", 1)
                try:
                    message = json.loads(raw)
                except ValueError:
                    continue
                if match(message):
                    return message
            wait = min(0.25, max(0, deadline - time.monotonic()))
            if not self.sel.select(wait):
                continue
            assert self.proc.stdout is not None
            data = os.read(self.proc.stdout.fileno(), 65536)
            if not data:
                break
            self.buf += data
            if len(self.buf) > 1_000_000:
                break
        raise TimeoutError

    def call(self, method: str, params: dict) -> dict:
        self.seq += 1
        self.send({"id": self.seq, "method": method, "params": params})
        reply = self._one(lambda row: row.get("id") == self.seq)
        if "error" in reply or not isinstance(reply.get("result"), dict):
            raise RuntimeError
        return reply["result"]

    def close(self) -> None:
        self.sel.close()
        _stop(self.proc)


def codex_rate_limits() -> dict | None:
    """One ``account/rateLimits/read`` result, or None when the read fails."""
    if shutil.which("codex") is None:
        return None
    rpc = _Rpc(["codex", "app-server"])
    try:
        rpc.call("initialize", {"clientInfo": {"name": "agentscope-hub", "version": "1"}})
        rpc.send({"method": "initialized"})
        payload = rpc.call("account/rateLimits/read", {})
    except (OSError, TimeoutError, RuntimeError):
        return None
    finally:
        rpc.close()
    return payload if isinstance(payload, dict) else None


def read_codex() -> dict:
    if shutil.which("codex") is None:
        return card("codex", "off", "Codex is not installed.")
    observed_at = time.time()
    payload = codex_rate_limits()
    if payload is None:
        return card("codex", "unknown", "Usage is not available.")
    codex_api.reconcile_plan(payload, observed_at)
    codex_api.note_credits(credits_open_flag(payload))
    return parse_codex(payload)


def _grok_login() -> tuple[str, float | None]:
    """The access token in ~/.grok/auth.json and its expiry in Unix seconds."""
    path = Path.home() / ".grok" / "auth.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise _Auth from None
    entry = _find_login(data)
    if not entry:
        raise _Auth
    return entry["key"], epoch(entry.get("expires_at"))


def _find_login(data) -> dict:
    if isinstance(data, dict):
        key = data.get("key")
        if isinstance(key, str) and len(key) > 20:
            return data
        for value in data.values():
            found = _find_login(value)
            if found:
                return found
    return {}


def _grok_refresh(early: int) -> str:
    """Let the Grok CLI refresh its sign-in. Return the access token on disk after that.

    The OIDC access token lives 6 hours. Only a Grok CLI run refreshes it with the
    refresh token. Before this step, the card showed "Sign in again." from 6 hours
    after the last Grok run until the next one (2026-11-24). `grok models` refreshes
    the token before its request, starts no session and exits. The CLI treats a
    token as expired `early` seconds before `expires_at`
    (GROK_AUTH_EARLY_INVALIDATION_SECS, default 300).
    """
    if shutil.which("grok") is None:
        return ""
    env = dict(os.environ, GROK_AUTH_EARLY_INVALIDATION_SECS=str(early))
    try:
        subprocess.run(["grok", "models"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, env=env, timeout=30)
        return _grok_login()[0]
    except (OSError, subprocess.TimeoutExpired, _Auth):
        return ""


def _grok_token() -> str:
    token, expiry = _grok_login()
    if expiry is not None and expiry - time.time() < _GROK_EARLY:
        token = _grok_refresh(_GROK_EARLY) or token
    return token


def _grok_agent() -> str:
    """shortcut: falls back to grok-cli/1.0.77 when `grok version` fails."""
    global _UA
    if _UA:
        return _UA
    version = "1.0.77"
    try:
        out = subprocess.run(["grok", "version"], capture_output=True, text=True, timeout=5)
        match = re.search(r"(\d+\.\d+\.\d+)", out.stdout or "")
        if match:
            version = match.group(1)
    except (OSError, subprocess.TimeoutExpired):
        pass
    _UA = f"grok-cli/{version}"
    return _UA


def _grok_billing(token: str) -> dict:
    agent = _grok_agent()
    return _json_request(_GROK_BILLING, {
        "Authorization": "Bearer " + token,
        "Accept": "application/json",
        "User-Agent": agent,
        "x-grok-client-version": agent.removeprefix("grok-cli/"),
    })


def read_grok() -> dict:
    token = _grok_token()
    try:
        body = _grok_billing(token)
    except _Auth:
        # The server refused a token before its expiry time. Force one refresh.
        fresh = _grok_refresh(_GROK_FORCE)
        if not fresh or fresh == token:
            raise
        body = _grok_billing(fresh)
    return parse_grok(body)


def refresh_grok(early: int) -> str:
    """Refresh the Grok sign-in when its access token expires within `early` seconds.

    Returns one line of text without the token. `python -m agentscope_hub.provider_usage
    refresh-grok` calls it, so that a timer can keep the sign-in fresh for a hub
    process that started before the refresh step in `read_grok`.
    """
    try:
        token, expiry = _grok_login()
    except _Auth:
        return "Grok needs a new sign-in: ~/.grok/auth.json has no access token."
    refreshed = False
    if expiry is not None and expiry - time.time() < early:
        fresh = _grok_refresh(early)
        refreshed = bool(fresh) and fresh != token
        if refreshed:
            token, expiry = _grok_login()
    if expiry is None:
        return "The Grok access token has no expiry time."
    until = gmt3.stamp(expiry)
    if expiry <= time.time():
        return f"Grok needs a new sign-in: the refresh failed and the token expired at {until}."
    return ("Refreshed. " if refreshed else "") + f"The Grok access token is valid until {until}."


def _agy_secret() -> dict:
    try:
        proc = subprocess.run(
            ["secret-tool", "lookup", "service", "gemini", "username", "antigravity"],
            capture_output=True, timeout=8,
        )
    except subprocess.TimeoutExpired:
        raise OSError from None
    if proc.returncode != 0 or not proc.stdout:
        raise _Auth
    try:
        data = json.loads(proc.stdout)
    except ValueError:
        raise _Auth from None
    if not isinstance(data, dict):
        raise _Auth
    return data


def _agy_access(data: dict) -> tuple[str, float | None]:
    token = data.get("token") if isinstance(data.get("token"), dict) else {}
    access = token.get("access_token")
    if not isinstance(access, str):
        access = ""
    return access, epoch(token.get("expiry"))


def read_antigravity() -> dict:
    if shutil.which("secret-tool") is None:
        return card("agy", "off", "secret-tool is not installed.")
    data = _agy_secret()
    access, expiry = _agy_access(data)
    if (not access or expiry is None or expiry - time.time() < 120) and shutil.which("agy") is not None:
        # The CLI refreshes the keyring token. This module does not keep the client secret.
        try:
            subprocess.run(["agy", "models"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=25)
            data = _agy_secret()
            access, _expiry = _agy_access(data)
        except (OSError, subprocess.TimeoutExpired):
            pass
    if not access:
        raise _Auth
    # Without this user agent the quota call answers 403 as a missing license.
    body = _json_request(_AGY_QUOTA, {
        "Authorization": "Bearer " + access,
        "Content-Type": "application/json",
        "User-Agent": "antigravity",
    }, {})
    return parse_antigravity(body)


def _json_request(url: str, headers: dict, payload: dict | None = None) -> dict:
    data = None if payload is None else json.dumps(payload).encode()
    request = urllib.request.Request(
        url, data=data, headers=headers, method="POST" if payload is not None else "GET",
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            body = json.load(response)
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            raise _Auth from None
        raise OSError from None
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError):
        raise OSError from None
    if not isinstance(body, dict):
        raise OSError
    return body


def _safe(name: str, fn) -> dict:
    try:
        return fn()
    except _Auth:
        return card(name, "login", "Sign in again.")
    except Exception:
        return card(name, "unknown", "Usage is not available.")


_READERS = (
    ("codex", read_codex),
    ("grok", read_grok),
    ("agy", read_antigravity),
)


def _read_all() -> list[dict]:
    with ThreadPoolExecutor(max_workers=len(_READERS)) as pool:
        futures = [pool.submit(_safe, name, fn) for name, fn in _READERS]
        return [future.result() for future in futures]


def snapshot(*, now: float | None = None) -> dict:
    """Cached provider cards. `now` is for tests."""
    global _CACHE, _CACHE_AT
    clock = time.time() if now is None else now
    with _LOCK:
        if _CACHE is None or clock - _CACHE_AT >= _TTL:
            _CACHE = {"providers": _read_all()}
            _CACHE_AT = clock
        cache = _CACHE
    # The OpenAI API step of Codex is a local file read, so it is not cached.
    rows = [dict(row, api=codex_api.public()) if row.get("id") == "codex" else row for row in cache["providers"]]
    return {"providers": rows}


def cached() -> dict | None:
    """The last provider cards without a new read, or None before the first read.

    The credit watch (``credit_watch.py``) uses this, so it adds no provider call."""
    with _LOCK:
        cache = _CACHE
    if cache is None:
        return None
    rows = [dict(row, api=codex_api.public()) if row.get("id") == "codex" else row for row in cache["providers"]]
    return {"providers": rows}


if __name__ == "__main__":
    import sys

    args = sys.argv[1:]
    if not args or args[0] != "refresh-grok" or len(args) > 2:
        sys.exit("usage: python -m agentscope_hub.provider_usage refresh-grok [seconds before expiry, default 1800]")
    line = refresh_grok(int(args[1]) if len(args) == 2 else 1800)
    print(line)
    sys.exit(1 if line.startswith("Grok needs") else 0)
