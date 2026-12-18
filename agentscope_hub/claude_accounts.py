"""The Claude Code accounts of the hub.

Owner request (2026-10-27): several Claude subscriptions, each the fallback of
the account before it. Only when every account is at its limit does the
session fallback model (another provider, for example Codex) take the turn.

- The accounts are an ordered list. Each turn of a Claude Code worker uses
  the first account in the list that is turned on and ready.
- ``default`` is the login in ``~/.claude`` (``claude auth login``). It cannot
  be removed, but it can be turned off or moved.
- A token account holds a one-year token from ``claude setup-token``. The
  token is in a 0600 file in ``~/.config/agentscope-hub/claude-accounts/``. It
  is not in ``agentscope.db``, in the state file or in a reply of the API. The
  CLI gets it as ``CLAUDE_CODE_OAUTH_TOKEN``, which wins over the stored
  login. So every account shares ``~/.claude`` (settings, hooks, skills, MCP
  servers and transcripts), and ``--resume`` continues a conversation on
  another account.
- When Claude Code refuses a turn at a usage limit, the account is limited
  until its reset time, and the worker continues the same turn on the next
  ready account (``cli_models.ClaudeSession``). A refused login marks the
  account until it signs in again.
- A limit of one model (the Fable limit: "Switch to another model") does not
  limit the account. That model is locked on the account until its reset,
  and the same turn continues on ``MODEL_FALLBACK`` on the same account.
- A full plan window is not a limit while credits or usage credits can pay
  for the next request (Claude extra usage, ``overageStatus`` ``allowed``).
  The same turn is sent again on that account. A second refusal waits five
  minutes, not until the plan reset.
- Owner request (2026-11-19): after the subscription accounts, the turn
  continues on the Anthropic API keys, in the order that the owner sets. Each
  key is an account of kind ``api``. The keys are in
  ``~/.config/agentscope-hub/anthropic-api-keys/`` (folder 0700, one 0600
  ``<id>.key`` file for each key; ``keys.json`` holds the labels, the order
  and the on/off flags). The CLI gets a key as ``ANTHROPIC_API_KEY`` in its
  environment, never in argv. A billing refusal ("Credit balance is too
  low") holds only that key for ``API_RECHECK``, and the same turn continues
  on the next key. A refused key (``authentication_error``) has the state
  ``refused`` until a test passes or the owner replaces the key. Only after
  the last key does the cascade go to the next provider. The earlier single
  key file (``anthropic-api-key``) moves into the store as the first key at
  the hub start (``migrate_legacy_key``). The owner adds keys on the page or
  with ``python -m agentscope_hub.add_api_key``; no agent sees a key.

The page ``/claude-accounts`` (``accounts.html``) edits the list and runs the
sign-in (``LoginFlow``). Its routes are in ``service.py``.
"""
from __future__ import annotations

import asyncio
import contextlib
import datetime
import fcntl
import json
import os
import re
import shutil
import signal
import struct
import tempfile
import termios
import time
import uuid
import zoneinfo
from dataclasses import asdict, dataclass
from pathlib import Path

from agentscope_hub import gmt3

CONFIG_DIR = Path(os.environ.get("AGENTSCOPE_HUB_CONFIG", "~/.config/agentscope-hub")).expanduser()
STATE_DIR = Path(os.environ.get("AGENTSCOPE_HUB_STATE", "~/.local/share/agentscope")).expanduser()
ACCOUNTS_FILE = CONFIG_DIR / "claude-accounts.json"
TOKENS_DIR = CONFIG_DIR / "claude-accounts"
STATE_FILE = STATE_DIR / "claude-accounts-state.json"
DEFAULT_ID = "default"
EXECUTABLE = os.environ.get("AGENTSCOPE_HUB_CLAUDE", "claude")
# A plan limit whose message gives no reset time is tried again after this;
# a plain rate limit (429, overloaded) after the shorter pause.
UNKNOWN_RESET = 30 * 60
RATE_LIMIT_PAUSE = 5 * 60
TEST_MODEL = "claude-haiku-5-5"
TOKEN_RE = re.compile(r"sk-ant-oat\d{2}-[A-Za-z0-9_\-]{20,}")
# Claude Code's refusals: the synthetic assistant message carries an ``error``.
LIMIT_ERRORS = {"rate_limit", "billing_error"}
AUTH_ERRORS = {"authentication_failed"}
LIMIT_RE = re.compile(
    r"usage limit|session limit|weekly limit|rate[ _-]?limit|hit your .{0,40}limit|"
    r"quota|out of credits|credit balance|insufficient credits|limit reached|too many requests|\b429\b",
    re.I,
)
# A plan's included usage ran out (the earlier board's parse.PLAN_LIMIT).
PLAN_RE = re.compile(
    r"(?:hit|reached) (?:your|the) (?:[\w-]+ ){0,4}(?:limit|cap)\b|usage limit|limit reached|"
    r"rate limit for your plan|out of (?:extra )?usage|out of (?:usage )?credits|credits? balance is too low|"
    r"spending limit|insufficient[_ ]credits?|billing_error",
    re.I,
)
AUTH_RE = re.compile(
    r"invalid api key|please run /login|not logged in|oauth token (?:has )?(?:expired|been revoked)|"
    r"authentication[_ ](?:error|failed)|invalid bearer token|failed to authenticate",
    re.I,
)
# A limit of one model, not of the account (owner request, 2026-11-17): the
# Fable window (``seven_day_overage_included``) is full while the 5-hour and
# 7-day windows still serve other models. Claude Code then says "You've hit
# your Fable limit ... Switch to another model". The turn stays on the account
# and continues on MODEL_FALLBACK.
MODEL_FALLBACK = "claude-opus-5-5"
MODEL_WINDOWS = {"seven_day_overage_included"}
MODEL_RE = re.compile(r"switch to another model|/model to switch models|switch models|requires usage credits", re.I)
# The API keys after the subscription accounts (owner request, 2026-11-19).
# API_ID is the id of the key that came from the earlier single key file.
API_ID = "api"
API_LABEL = "Anthropic API credits"
API_ID_RE = re.compile(r"api(?:-[a-z0-9]{6,32})?")
API_KEY_RE = re.compile(r"sk-ant-[A-Za-z0-9_\-]{20,300}")
API_RECHECK = 60 * 60
BILLING_RE = re.compile(r"credit balance|billing|insufficient[_ ]credits?|out of credits|quota", re.I)
# Any Anthropic or OpenAI key, for the text that the hub shows or logs.
SECRET_RE = re.compile(r"sk-ant-[A-Za-z0-9]+-[A-Za-z0-9_\-]{8,}|sk-(?:proj-|svcacct-)?[A-Za-z0-9_\-]{20,}")


# ---------------------------------------------------------------------------
# Reset times (from the earlier board, tools/agent_orchestrator/parse.py)
# ---------------------------------------------------------------------------
MONTHS = {name: number for number, name in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), start=1)}
EPOCH = re.compile(r"\|(?P<t>\d{10})\b|resets?_?at\W+(?P<u>\d{10})\b", re.I)
ISO = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?")
# "Resets in 1m30s", "try again in 2h 13m", "retry after 90s".
AFTER = re.compile(
    r"(?:try again|retry|resets?|available again) (?:in|after) "
    r"(?=\d)(?:(?P<d>\d+)\s*d(?:ays?)?[ ,]*)?(?:(?P<h>\d+)\s*h(?:ours?|rs?)?[ ,]*)?"
    r"(?:(?P<m>\d+)\s*m(?:in(?:ute)?s?)?(?!s)[ ,]*)?(?:(?P<s>\d+)(?:\.\d+)?\s*s(?:ec(?:ond)?s?)?)?",
    re.I)
# "resets Oct 3, 9pm (America/Sao_Paulo)", "try again at Sep 26th, 2026 8:09 AM", "resets 6pm".
AT = re.compile(
    r"(?:resets?|try again)(?: at| on)?\s+"
    r"(?:(?P<mon>jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.? (?P<day>\d{1,2})(?:st|nd|rd|th)?,?\s*"
    r"(?:(?P<year>\d{4}),?\s*)?(?:at\s+)?)?"
    r"(?P<h>\d{1,2})(?::(?P<min>\d{2}))?\s*(?P<ampm>am|pm)\b",
    re.I)
ZONE = re.compile(r"\((?P<tz>[A-Za-z]+/[A-Za-z_]+(?:/[A-Za-z_]+)?)\)")


def _zone(text: str):
    match = ZONE.search(text)
    if match:
        with contextlib.suppress(zoneinfo.ZoneInfoNotFoundError, ValueError):
            return zoneinfo.ZoneInfo(match.group("tz"))
    return datetime.datetime.now().astimezone().tzinfo


def reset_time(text: str, now: float) -> float | None:
    """When the limit in ``text`` lifts, as epoch seconds, if the text says."""
    match = EPOCH.search(text)
    if match:
        return float(match.group("t") or match.group("u"))
    match = ISO.search(text)
    if match:
        with contextlib.suppress(ValueError):
            stamp = datetime.datetime.fromisoformat(match.group(0).replace("Z", "+00:00"))
            if stamp.tzinfo is None:
                stamp = stamp.astimezone()
            return stamp.timestamp()
    match = AFTER.search(text)
    if match and any(match.group(k) for k in "dhms"):
        return now + sum(int(match.group(k) or 0) * scale
                         for k, scale in (("d", 86400), ("h", 3600), ("m", 60), ("s", 1)))
    match = AT.search(text)
    if match:
        hour, minute = int(match.group("h")), int(match.group("min") or 0)
        hour = hour % 12 + (12 if match.group("ampm").lower() == "pm" else 0)
        if hour > 23 or minute > 59:
            return None
        zone = _zone(text)
        today = datetime.datetime.fromtimestamp(now, zone)
        if match.group("mon"):
            year = int(match.group("year") or today.year)
            try:
                stamp = datetime.datetime(year, MONTHS[match.group("mon").lower()[:3]], int(match.group("day")),
                                          hour, minute, tzinfo=zone)
            except ValueError:
                return None
            if not match.group("year") and stamp.timestamp() < now - 86400:
                stamp = stamp.replace(year=year + 1)
            return stamp.timestamp()
        stamp = today.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if stamp.timestamp() <= now:
            stamp += datetime.timedelta(days=1)
        return stamp.timestamp()
    return None


# ---------------------------------------------------------------------------
# Refusals
# ---------------------------------------------------------------------------
def refusal(text: str, error: str | None = None) -> str | None:
    """``"limit"``, ``"auth"`` or None for a CLI error text (or the ``error``
    of a synthetic assistant message)."""
    if error in AUTH_ERRORS:
        return "auth"
    if error in LIMIT_ERRORS:
        return "limit"
    text = (text or "")[:4000]
    if AUTH_RE.search(text):
        return "auth"
    if LIMIT_RE.search(text) or MODEL_RE.search(text):
        return "limit"
    return None


def model_scoped(message: str, info: dict | None) -> bool:
    """The limit refusal is for the model of the turn (Fable), not for the
    account: the account still serves other models."""
    info = info or {}
    windows = info.get("unifiedWindows") or {}
    if any((windows.get(name) or {}).get("status") == "rejected" for name in ("five_hour", "seven_day")):
        return False
    return info.get("rateLimitType") in MODEL_WINDOWS or bool(MODEL_RE.search(message or ""))


def overage_usable(info: dict) -> bool | None:
    """True when credits or usage credits pay for the turn (the earlier
    board's credits.from_usage). An authoritative refusal beats a stale flag."""
    if info.get("overageStatus") == "rejected" or info.get("overageDisabledReason") in {
        "out_of_credits", "org_level_disabled", "org_level_disabled_until", "member_level_disabled",
        "seat_tier_level_disabled", "seat_tier_zero_credit_limit", "group_zero_credit_limit",
        "member_zero_credit_limit", "org_service_level_disabled", "overage_not_provisioned",
    }:
        return False
    if info.get("overageStatus") in ("allowed", "allowed_warning"):
        return True
    return None


def credits_can_take_over(info: dict | None) -> bool:
    """The plan window refused this request, and credits or usage credits
    can pay for the next one. A request that already uses overage is a real
    refusal."""
    if not info or info.get("isUsingOverage") is True:
        return False
    return overage_usable(info) is True


def limit_from_usage(info: dict) -> float | None:
    """The reset time when a ``rate_limit_event`` refuses the account."""
    if str(info.get("status") or "").lower() != "rejected" or overage_usable(info) is True:
        return None
    resets = info.get("resetsAt")
    return float(resets) if isinstance(resets, (int, float)) else None


def redact(text: str) -> str:
    return SECRET_RE.sub("sk-…", str(text or ""))


def _clip(text: str, limit: int = 300) -> str:
    text = redact(" ".join(str(text or "").split()))
    return text if len(text) <= limit else text[: limit - 1] + "…"


# ---------------------------------------------------------------------------
# The account list and its state
# ---------------------------------------------------------------------------
@dataclass
class Account:
    id: str
    label: str
    kind: str = "token"  # "login": the login in ~/.claude; "token": a setup-token file; "api": the API key
    enabled: bool = True
    created: float = 0.0


def _read(path: Path) -> dict:
    with contextlib.suppress(OSError, ValueError):
        data = json.loads(path.read_text())
        if isinstance(data, dict):
            return data
    return {}


def _write(path: Path, data: dict | str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(data if isinstance(data, str) else json.dumps(data, indent=1))
    tmp.replace(path)


def accounts() -> list[Account]:
    """The accounts in their order. ``default`` is always in the list."""
    out: list[Account] = []
    for row in _read(ACCOUNTS_FILE).get("accounts") or []:
        if not isinstance(row, dict) or not row.get("id") or any(a.id == row["id"] for a in out):
            continue
        ident = str(row["id"])
        if ident != DEFAULT_ID and not re.fullmatch(r"[a-z0-9]{6,32}", ident):
            continue
        out.append(Account(id=ident, label=str(row.get("label") or ident),
                           kind="login" if ident == DEFAULT_ID else "token",
                           enabled=bool(row.get("enabled", True)), created=float(row.get("created") or 0)))
    if not any(a.id == DEFAULT_ID for a in out):
        out.insert(0, Account(DEFAULT_ID, "Login in ~/.claude", "login"))
    return out


def _save(rows: list[Account]) -> None:
    _write(ACCOUNTS_FILE, {"accounts": [asdict(a) for a in rows]})


def api_key_file() -> Path:
    """The earlier single key file. ``migrate_legacy_key`` moves it into the store."""
    return CONFIG_DIR / "anthropic-api-key"


def api_keys_dir() -> Path:
    return CONFIG_DIR / "anthropic-api-keys"


def is_api(account_id: str | None) -> bool:
    return bool(API_ID_RE.fullmatch(account_id or ""))


def api_key_path(account_id: str) -> Path:
    if not is_api(account_id):
        raise ValueError(f"not an API key id: {account_id!r}")
    return api_keys_dir() / f"{account_id}.key"


def _private(path: Path) -> bool:
    info = path.stat()
    return not info.st_mode & 0o077 and info.st_uid == os.getuid()


def _api_key(account_id: str) -> str:
    """The key of ``account_id``, from a file and a folder that only the
    owner can read; else an empty string."""
    with contextlib.suppress(OSError, ValueError):
        path = api_key_path(account_id)
        if _private(path.parent) and _private(path):
            return path.read_text().strip()
    return ""


@contextlib.contextmanager
def _keys_lock():
    """One writer of the key store at a time (the hub and the terminal command)."""
    folder = api_keys_dir()
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(folder, 0o700)
    fd = os.open(folder / ".lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _api_rows() -> list[dict]:
    rows: list[dict] = []
    for row in _read(api_keys_dir() / "keys.json").get("keys") or []:
        if isinstance(row, dict) and is_api(str(row.get("id") or "")) and not any(
                r["id"] == row["id"] for r in rows):
            rows.append(row)
    return rows


def _save_api_rows(rows: list[dict]) -> None:
    _write(api_keys_dir() / "keys.json", {"keys": rows})


def api_accounts() -> list[Account]:
    """The API keys in their order."""
    return [Account(str(r["id"]), str(r.get("label") or r["id"]), "api", bool(r.get("enabled", True)),
                    float(r.get("created") or 0)) for r in _api_rows()]


def _check_key(key: str) -> str:
    key = (key or "").strip()
    if key.startswith("sk-ant-oat"):
        raise ValueError("this is a Claude Code token (sk-ant-oat…), not an API key; add it as an account")
    if not API_KEY_RE.fullmatch(key):
        raise ValueError("this is not an Anthropic API key; the key must start with sk-ant-")
    return key


def add_api_key(label_text: str, key: str, account_id: str | None = None) -> Account:
    """Store a new API key, or the new key of ``account_id``. The key goes
    to a 0600 file only; no reply and no log holds it."""
    key = _check_key(key)
    with _keys_lock():
        rows = _api_rows()
        row = next((r for r in rows if r["id"] == account_id), None) if account_id else None
        if account_id and row is None:
            raise KeyError(account_id)
        same = next((r for r in rows if r is not row and _api_key(r["id"]) == key), None)
        if same is not None:
            raise ValueError(f"this key is already in the list as '{same.get('label') or same['id']}'")
        if row is None:
            row = {"id": f"api-{uuid.uuid4().hex[:10]}", "label": label_text.strip()[:80] or f"API key {len(rows) + 1}",
                   "enabled": True, "created": time.time()}
            rows.append(row)
        elif label_text.strip():
            row["label"] = label_text.strip()[:80]
        row["last4"] = key[-4:]
        _write(api_key_path(row["id"]), key + "\n")
        _save_api_rows(rows)
    _update(row["id"], limited_until=0, limit_message="", auth_error="", tested=None)
    return next(a for a in api_accounts() if a.id == row["id"])


def migrate_legacy_key() -> str | None:
    """Move the earlier key file (``api_key_file``) into the store as the
    first key, with the id ``API_ID``. The hub calls this at its start. The
    old file is removed only after the copy reads back the same. A file that
    other users can read stays where it is and is not used. Returns the id."""
    old = api_key_file()
    if not old.exists():
        return None
    with _keys_lock():
        try:
            if not _private(old):
                return None
            key = old.read_text().strip()
        except OSError:
            return None
        if not key:
            return None
        rows = _api_rows()
        row = next((r for r in rows if _api_key(r["id"]) == key), None)
        if row is None:
            ident = API_ID if not any(r["id"] == API_ID for r in rows) else f"api-{uuid.uuid4().hex[:10]}"
            _write(api_key_path(ident), key + "\n")
            if _api_key(ident) != key:
                return None
            row = {"id": ident, "label": API_LABEL, "created": time.time(), "last4": key[-4:],
                   "enabled": bool(_state().get(API_ID, {}).get("enabled", True)) if ident == API_ID else True}
            _save_api_rows([row, *rows])
        old.unlink()
        return str(row["id"])


def chain() -> list[Account]:
    """The subscription accounts in their order, then the API keys in theirs."""
    return [*accounts(), *api_accounts()]


def get(account_id: str) -> Account | None:
    return next((a for a in chain() if a.id == account_id), None)


def token_path(account_id: str) -> Path:
    if not re.fullmatch(r"[a-z0-9]{6,32}", account_id):
        raise ValueError(f"not a token account id: {account_id!r}")
    return TOKENS_DIR / f"{account_id}.token"


def _token(account: Account) -> str:
    if account.kind != "token":
        return ""
    with contextlib.suppress(OSError):
        return token_path(account.id).read_text().strip()
    return ""


def _state() -> dict:
    return _read(STATE_FILE)


def _update(account_id: str, **values) -> None:
    data = _state()
    row = data.setdefault(account_id, {})
    row.update(values)
    row["updated"] = time.time()
    _write(STATE_FILE, data)


def status_of(account: Account, row: dict, now: float) -> tuple[str, str]:
    """``(status, detail)``. Status: ``off``, ``login`` (sign in again),
    ``nokey`` and ``refused`` (API keys only), ``limited`` or ``ready``."""
    if not account.enabled:
        return "off", "Turned off."
    if account.kind == "token" and not _token(account):
        return "login", "The token file is missing. Sign in again."
    if account.kind == "api" and not _api_key(account.id):
        return "nokey", (f"The key file {api_key_path(account.id)} is missing, or other users can read it. "
                         "Replace the key.")
    if account.kind == "api" and row.get("auth_error"):
        return "refused", f"The API refused this key: {row['auth_error']} Test it again or replace it."
    if row.get("auth_error"):
        return "login", row["auth_error"]
    if (row.get("limited_until") or 0) > now:
        return "limited", row.get("limit_message") or "At its usage limit."
    models = [f"{name} is at its limit until {gmt3.stamp(until, '%Y-%m-%d %H:%M')}; "
              f"turns use {MODEL_FALLBACK}." for name, until in _model_limits(row, now).items()]
    return "ready", " ".join(models)


def _model_limits(row: dict, now: float) -> dict[str, float]:
    """The models of this account that are at their limit, with the end."""
    return {name: float(until) for name, until in (row.get("model_limits") or {}).items()
            if isinstance(until, (int, float)) and until > now}


def pick(skip: set[str] | frozenset[str] = frozenset(), now: float | None = None) -> Account | None:
    """The first ready account that is not in ``skip``."""
    now = time.time() if now is None else now
    data = _state()
    for account in chain():
        if account.id not in skip and status_of(account, data.get(account.id, {}), now)[0] == "ready":
            return account
    return None


def env_for(account: Account, env: dict) -> dict:
    """The CLI environment for ``account``. The account alone decides the
    login, so an API key in the service environment does not take over."""
    env = {k: v for k, v in env.items()
           if k not in ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")}
    if account.kind == "token":
        env["CLAUDE_CODE_OAUTH_TOKEN"] = _token(account)
    elif account.kind == "api":
        env["ANTHROPIC_API_KEY"] = _api_key(account.id)
    return env


def label(account_id: str | None) -> str:
    account = get(account_id or "")
    return account.label if account else str(account_id)


def note_usage(account_id: str, info: dict) -> None:
    keep = ("status", "resetsAt", "rateLimitType", "utilization", "overageStatus", "isUsingOverage",
            "unifiedWindows")
    _update(account_id, usage={k: info.get(k) for k in keep if k in info}, usage_at=time.time())


def note_turn(account_id: str) -> None:
    row = _state().get(account_id, {})
    _update(account_id, turns=int(row.get("turns") or 0) + 1, last_used=time.time())


def mark_limited(account_id: str, message: str, resets: float | None = None, *,
                 credits_pay: bool = False) -> float:
    """Lock the account until ``resets``. When credits or usage credits can
    still pay, the date in the plan-limit message is not the lock: the next
    try is after the short rate-limit pause."""
    until = _limit_end(message, resets, credits_pay)
    if is_api(account_id) and BILLING_RE.search(message or ""):
        # The credits of this key are spent. Try it again after API_RECHECK.
        until = max(until, time.time() + API_RECHECK)
    _update(account_id, limited_until=until, limit_message=_clip(message) or "At its usage limit.")
    return until


def _limit_end(message: str, resets: float | None, credits_pay: bool) -> float:
    now = time.time()
    until = resets if resets and resets > now else None
    if until is None and not credits_pay:
        until = reset_time(message or "", now)
    if not until or until <= now:
        pause = RATE_LIMIT_PAUSE if credits_pay or not PLAN_RE.search(message or "") else UNKNOWN_RESET
        until = now + pause
    return until


def mark_model_limited(account_id: str, model: str, message: str, resets: float | None = None, *,
                       credits_pay: bool = False) -> float:
    """Lock one model on the account until ``resets``. The account stays
    ready, and its turns use MODEL_FALLBACK until then."""
    until = _limit_end(message, resets, credits_pay)
    row = _state().get(account_id, {})
    limits = _model_limits(row, time.time())
    limits[model] = until
    _update(account_id, model_limits=limits)
    return until


def model_for(account_id: str, model: str, now: float | None = None) -> str:
    """The model that a turn of ``model`` uses on this account."""
    now = time.time() if now is None else now
    if model in _model_limits(_state().get(account_id, {}), now):
        return MODEL_FALLBACK
    return model


def mark_auth(account_id: str, message: str) -> None:
    _update(account_id, auth_error=_clip(message) or "The login was refused.")


def clear(account_id: str) -> None:
    _update(account_id, limited_until=0, limit_message="", auth_error="", model_limits={})


def unavailable_message(now: float | None = None) -> str:
    now = time.time() if now is None else now
    data = _state()
    limited = [data.get(a.id, {}).get("limited_until") or 0 for a in chain()
               if status_of(a, data.get(a.id, {}), now)[0] == "limited"]
    if limited:
        free = gmt3.stamp(min(limited), "%Y-%m-%d %H:%M")
        return f"every Claude account is at its usage limit; the first one is free again at {free}"
    return "no Claude account is ready (each one is turned off, must sign in again or has a refused API key)"


def listing() -> dict:
    """The accounts for the page. It never holds a token or a key; an API
    key row shows only the last 4 characters (``last4``)."""
    now = time.time()
    data = _state()
    nxt = pick(now=now)
    tails = {str(r["id"]): str(r.get("last4") or "")[-4:] for r in _api_rows()}
    rows = []
    for account in chain():
        row = data.get(account.id, {})
        status, detail = status_of(account, row, now)
        rows.append({**asdict(account), "status": status, "detail": detail,
                     "limited_until": row.get("limited_until") if status == "limited" else None,
                     "usage": row.get("usage"), "usage_at": row.get("usage_at"),
                     "last_used": row.get("last_used"), "turns": int(row.get("turns") or 0),
                     "identity": row.get("identity"), "tested": row.get("tested"),
                     "last4": tails.get(account.id) if account.kind == "api" else None,
                     "has_token": bool(_token(account)) if account.kind == "token"
                     else bool(_api_key(account.id)) if account.kind == "api" else None})
    # ``api_keys``: this hub has the key store, so the page shows the add form.
    return {"accounts": rows, "next": nxt.id if nxt else None, "now": now, "api_keys": True,
            "logins": [flow.public() for flow in FLOWS.values()]}


def add_token(label_text: str, token: str, account_id: str | None = None) -> Account:
    """Store a token as a new account, or as the new token of ``account_id``."""
    token = (token or "").strip()
    if not TOKEN_RE.fullmatch(token):
        raise ValueError("this is not a Claude Code token (sk-ant-oat…); make one with `claude setup-token`")
    rows = accounts()
    account = next((a for a in rows if a.id == account_id and a.kind == "token"), None) if account_id else None
    if account_id and account is None:
        raise ValueError(f"no token account {account_id!r}")
    if account is None:
        number = sum(1 for a in rows if a.kind == "token") + 1
        account = Account(id=uuid.uuid4().hex[:10], label=label_text.strip()[:80] or f"Account {number}",
                          kind="token", created=time.time())
        rows.append(account)
    elif label_text.strip():
        account.label = label_text.strip()[:80]
    TOKENS_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(TOKENS_DIR, 0o700)
    _write(token_path(account.id), token + "\n")
    _save(rows)
    _update(account.id, limited_until=0, limit_message="", auth_error="", tested=None)
    return account


def update(account_id: str, label_text: str | None = None, enabled: bool | None = None) -> Account:
    if is_api(account_id):
        with _keys_lock():
            keys = _api_rows()
            row = next((r for r in keys if r["id"] == account_id), None)
            if row is None:
                raise KeyError(account_id)
            if label_text is not None and label_text.strip():
                row["label"] = label_text.strip()[:80]
            if enabled is not None:
                row["enabled"] = bool(enabled)
            _save_api_rows(keys)
        return next(a for a in api_accounts() if a.id == account_id)
    rows = accounts()
    account = next((a for a in rows if a.id == account_id), None)
    if account is None:
        raise KeyError(account_id)
    if label_text is not None and label_text.strip():
        account.label = label_text.strip()[:80]
    if enabled is not None:
        account.enabled = bool(enabled)
    _save(rows)
    return account


def reorder(ids: list[str]) -> None:
    """Sort the subscription accounts, and the API keys after them, by
    ``ids``. A key never moves before a subscription account."""
    rows = accounts()
    rank = {ident: index for index, ident in enumerate(ids)}
    rows.sort(key=lambda a: rank.get(a.id, len(rank)))
    _save(rows)
    if any(is_api(ident) for ident in ids):
        with _keys_lock():
            keys = _api_rows()
            keys.sort(key=lambda r: rank.get(r["id"], len(rank)))
            _save_api_rows(keys)


def remove(account_id: str) -> None:
    if account_id == DEFAULT_ID:
        raise ValueError("the login in ~/.claude cannot be removed; turn it off instead")
    if is_api(account_id):
        with _keys_lock():
            keys = _api_rows()
            if not any(r["id"] == account_id for r in keys):
                raise KeyError(account_id)
            _save_api_rows([r for r in keys if r["id"] != account_id])
            with contextlib.suppress(FileNotFoundError):
                api_key_path(account_id).unlink()
        data = _state()
        data.pop(account_id, None)
        _write(STATE_FILE, data)
        return
    rows = accounts()
    if not any(a.id == account_id for a in rows):
        raise KeyError(account_id)
    with contextlib.suppress(FileNotFoundError):
        token_path(account_id).unlink()
    _save([a for a in rows if a.id != account_id])
    data = _state()
    data.pop(account_id, None)
    _write(STATE_FILE, data)


# ---------------------------------------------------------------------------
# Test turn and identity
# ---------------------------------------------------------------------------
async def _run(cmd: list[str], env: dict, cwd: str, timeout: float) -> tuple[int | None, str, str]:
    proc = await asyncio.create_subprocess_exec(
        *cmd, cwd=cwd, env=env, start_new_session=True, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        await proc.wait()
        return None, "", ""
    return proc.returncode, out.decode(errors="replace"), err.decode(errors="replace")


async def test(account_id: str) -> dict:
    """One small Haiku turn on the account, in safe mode (no hooks, MCP
    servers or skills). It records the usage windows and clears or marks the
    account."""
    account = get(account_id)
    if account is None:
        raise KeyError(account_id)
    if account.kind == "token" and not _token(account):
        return {"ok": False, "message": "The token file is missing. Sign in again."}
    if account.kind == "api" and not _api_key(account.id):
        return {"ok": False, "message": status_of(account, {}, time.time())[1]}
    env = env_for(account, {k: v for k, v in os.environ.items() if k != "CLAUDECODE"})
    work = tempfile.mkdtemp(prefix="claude-account-test-")
    try:
        code, out, err = await _run(
            [EXECUTABLE, "-p", "--safe-mode", "--no-session-persistence", "--max-turns", "1",
             "--output-format", "stream-json", "--verbose", "--model", TEST_MODEL,
             "Reply with the single word OK."], env, work, 120)
        if account.kind == "login":
            _code, status, _err = await _run([EXECUTABLE, "auth", "status", "--json"], env, work, 30)
            with contextlib.suppress(ValueError):
                info = json.loads(status)
                _update(account_id, identity={k: info.get(k) for k in ("email", "subscriptionType", "orgName")})
    finally:
        shutil.rmtree(work, ignore_errors=True)
    if code is None:
        return {"ok": False, "message": "Claude Code gave no answer in 120 s."}
    usage, refused, result = None, None, None
    for line in out.splitlines():
        with contextlib.suppress(ValueError):
            event = json.loads(line)
            if event.get("type") == "rate_limit_event":
                usage = event.get("rate_limit_info") or {}
                note_usage(account_id, usage)
            elif event.get("type") == "assistant" and event.get("error"):
                text = " ".join(str(b.get("text") or "") for b in (event.get("message") or {}).get("content") or []
                                if isinstance(b, dict))
                kind = refusal(text, event.get("error"))
                if kind:
                    refused = (kind, text or str(event["error"]))
            elif event.get("type") == "result":
                result = event
    failed = result is None or result.get("is_error") or result.get("subtype") not in (None, "success")
    message = str((result or {}).get("result") or err.strip() or f"exit {code}")
    if refused is None and failed:
        kind = refusal(message + "\n" + err)
        refused = (kind, message) if kind else None
    now = time.time()
    if refused and refused[0] == "auth":
        mark_auth(account_id, refused[1])
    elif refused:
        mark_limited(account_id, refused[1], limit_from_usage(usage or {}))
    elif not failed:
        clear(account_id)
    ok = not failed and refused is None
    _update(account_id, tested={"at": now, "ok": ok, "message": _clip(message if not ok else "Claude answered.")})
    return {"ok": ok, "message": _clip(refused[1] if refused else message if failed else "Claude answered."),
            "usage": usage}


# ---------------------------------------------------------------------------
# Sign-in
# ---------------------------------------------------------------------------
OSC_URL = re.compile(r"\x1b\]8;[^;]*;(https://[^\x07\x1b]*/oauth/authorize\?[^\x07\x1b]*)")
PLAIN_URL = re.compile(r"(https://\S+/oauth/authorize\?\S+)")
ESCAPE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[[0-9;?<>=]*[ -/]*[@-~]|\x1b[@-_]")


def _plain(text: str) -> str:
    """Terminal output as text: cursor-forward moves become spaces."""
    text = re.sub(r"\x1b\[(\d*)C", lambda m: " " * min(int(m.group(1) or 1), 200), text)
    return ESCAPE.sub("", text).replace("\r", "\n")


class LoginFlow:
    """One ``claude setup-token`` sign-in in a pseudo terminal.

    The page shows the sign-in URL. The person opens it in a browser that is
    signed in to the account to add, approves, and pastes the code that the
    Claude page shows. The CLI then prints the token, and the flow stores it.
    The CLI runs with an empty ``CLAUDE_CONFIG_DIR``, so the login in
    ``~/.claude`` does not change, and with no display, so no browser opens on
    this machine."""

    TIMEOUT = 15 * 60
    CHECK_TIMEOUT = 90
    FINAL = ("done", "failed", "cancelled")

    def __init__(self, label_text: str, account_id: str | None = None) -> None:
        self.id = uuid.uuid4().hex[:12]
        self.label = (label_text or "").strip()[:80]
        self.account_id = account_id
        self.state = "starting"  # starting, waiting (for the code), checking, done, failed, cancelled
        self.url = ""
        self.error = ""
        self.result: str | None = None
        self.started = time.time()
        self.ended: float | None = None
        self._buf = b""
        self._fd: int | None = None
        self._proc: asyncio.subprocess.Process | None = None
        self._config: str | None = None
        self._timers: list[asyncio.TimerHandle] = []

    @property
    def final(self) -> bool:
        return self.state in self.FINAL

    def public(self) -> dict:
        return {"id": self.id, "label": self.label, "account_id": self.account_id, "state": self.state,
                "url": self.url, "error": self.error, "result": self.result, "started": self.started}

    async def start(self) -> None:
        self._config = tempfile.mkdtemp(prefix="claude-login-")
        master, slave = os.openpty()
        # A wide terminal keeps the URL and the token on one line each.
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 60, 2000, 0, 0))
        env = {k: v for k, v in os.environ.items() if k not in (
            "DISPLAY", "WAYLAND_DISPLAY", "CLAUDECODE", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY")}
        env.update(CLAUDE_CONFIG_DIR=self._config, BROWSER="true", TERM="xterm-256color")
        try:
            self._proc = await asyncio.create_subprocess_exec(
                EXECUTABLE, "setup-token", stdin=slave, stdout=slave, stderr=slave,
                cwd=self._config, env=env, start_new_session=True)
        except OSError as exc:
            os.close(master)
            self._fail(f"cannot start {EXECUTABLE}: {exc}")
            self._cleanup()
            return
        finally:
            os.close(slave)
        self._fd = master
        os.set_blocking(master, False)
        loop = asyncio.get_running_loop()
        loop.add_reader(master, self._readable)
        self._timers.append(loop.call_later(self.TIMEOUT, self._fail, "The sign-in took more than 15 minutes."))
        asyncio.create_task(self._watch())

    async def submit(self, code: str) -> None:
        code = (code or "").strip()
        if self.state != "waiting":
            raise ValueError(f"the sign-in is {self.state}, not waiting for a code")
        if not code or len(code) > 4000 or re.search(r"[\x00-\x1f\x7f]", code):
            raise ValueError("this is not a sign-in code")
        self.state = "checking"
        os.write(self._fd, code.encode())
        await asyncio.sleep(0.3)
        if self._fd is not None:
            os.write(self._fd, b"\r")
        self._timers.append(asyncio.get_running_loop().call_later(
            self.CHECK_TIMEOUT, lambda: self._fail(self._tail() or "Claude Code did not accept the code.")))

    def cancel(self) -> None:
        if not self.final:
            self.state = "cancelled"
            self._finish()

    # -- terminal ------------------------------------------------------------
    def _readable(self) -> None:
        while self._fd is not None:
            try:
                chunk = os.read(self._fd, 65536)
            except BlockingIOError:
                return
            except OSError:
                chunk = b""
            if not chunk:
                self._close_fd()
                return
            self._buf = (self._buf + chunk)[-262144:]
            self._scan()

    def _scan(self) -> None:
        if self.final:
            return
        raw = self._buf.decode(errors="replace")
        text = _plain(raw)
        token = TOKEN_RE.search(text)
        if token:
            self._buf = b""
            try:
                account = add_token(self.label, token.group(0), self.account_id)
            except (OSError, ValueError) as exc:
                self._fail(f"the token could not be stored: {exc}")
                return
            self.result = account.id
            self.state = "done"
            self._finish()
            return
        if not self.url:
            match = OSC_URL.search(raw) or PLAIN_URL.search(text)
            if match:
                self.url = match.group(1).strip()
                if self.state == "starting":
                    self.state = "waiting"

    def _tail(self) -> str:
        lines = [line.strip() for line in _plain(self._buf.decode(errors="replace")).splitlines()]
        lines = [line for line in lines if line and "oauth/authorize" not in line and len(line) > 3]
        return _clip(" · ".join(lines[-3:]), 400)

    async def _watch(self) -> None:
        code = await self._proc.wait()
        await asyncio.sleep(0.2)
        self._readable()
        if not self.final:
            self._fail(self._tail() or f"claude setup-token stopped (exit {code}) before it printed a token.")
        self._cleanup()

    def _fail(self, message: str) -> None:
        if not self.final:
            self.state = "failed"
            self.error = _clip(message, 400)
            self._finish()

    def _finish(self) -> None:
        self.ended = time.time()
        for timer in self._timers:
            timer.cancel()
        self._timers = []
        proc = self._proc
        if proc is not None and proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGTERM)

            def kill() -> None:
                if proc.returncode is None:
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(proc.pid, signal.SIGKILL)
            asyncio.get_running_loop().call_later(3, kill)

    def _close_fd(self) -> None:
        if self._fd is not None:
            with contextlib.suppress(Exception):
                asyncio.get_running_loop().remove_reader(self._fd)
            with contextlib.suppress(OSError):
                os.close(self._fd)
            self._fd = None

    def _cleanup(self) -> None:
        self._close_fd()
        self._buf = b""
        if self._config:
            shutil.rmtree(self._config, ignore_errors=True)


FLOWS: dict[str, LoginFlow] = {}
MAX_OPEN_LOGINS = 3


def _prune() -> None:
    now = time.time()
    for ident in [i for i, f in FLOWS.items() if f.final and now - (f.ended or now) > 600]:
        FLOWS.pop(ident, None)


async def start_login(label_text: str, account_id: str | None = None) -> LoginFlow:
    """Start a sign-in for a new account, or a new token for ``account_id``."""
    _prune()
    if account_id:
        account = get(account_id)
        if account is None or account.kind != "token":
            raise ValueError("only a token account can sign in again here; for ~/.claude run `claude auth login`")
    if sum(1 for f in FLOWS.values() if not f.final) >= MAX_OPEN_LOGINS:
        raise ValueError(f"{MAX_OPEN_LOGINS} sign-ins are open; finish or cancel one first")
    flow = LoginFlow(label_text, account_id)
    FLOWS[flow.id] = flow
    await flow.start()
    return flow


async def close_logins() -> None:
    for flow in FLOWS.values():
        flow.cancel()
        flow._cleanup()
