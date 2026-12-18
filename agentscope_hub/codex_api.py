"""The OpenAI API step of Codex (owner request, 2026-11-19).

Order of a Codex turn: the ChatGPT plan in ``~/.codex``, then Codex credits on
that same login when ``account/rateLimits/read`` says they can pay, then the
OpenAI API credits, then the next step of the provider cascade.

- When the plan refuses a turn at its usage limit, the plan is held until the
  reset time of the message. Codex credits, when they are available, keep the
  turn on the ChatGPT login. The API step runs only when those credits are
  not available (``cli_models.CodexSession``).
- The API step runs Codex with ``CODEX_HOME`` = ``HOME``. Each entry of
  ``~/.codex`` is a link there (config, AGENTS.md, skills, hooks, rules,
  plugins, memories, sessions and the thread databases), so ``exec resume``
  finds the same thread. ``NOT_SHARED`` stays out: the ChatGPT login, its
  lock, the model cache and the app-server sockets. ``~/.codex/auth.json``
  does not change.
- The key is ``OPENAI_API_KEY`` of the hub environment
  (``~/.config/environment.d/10-openai.conf``). Codex gets it as
  ``CODEX_API_KEY`` in its environment, never in argv or a file.
- A quota or billing refusal of the API (``insufficient_quota``, "Quota
  exceeded") holds the step for ``claude_accounts.API_RECHECK``. Then the
  cascade goes to the next provider.
- The API names of the Codex models are the same as the plan names. On
  2026-11-19 ``/v1/models`` listed all nine model cards of ``models/codex_cli``.
"""
from __future__ import annotations

import contextlib
import logging
import os
import re
import threading
import time
from pathlib import Path

from agentscope_hub import claude_accounts, gmt3

LOG = logging.getLogger("agentscope_hub.codex_api")

STATE_DIR = Path(os.environ.get("AGENTSCOPE_HUB_STATE", "~/.local/share/agentscope")).expanduser()
HOME = STATE_DIR / "codex-api-home"
STATE_FILE = STATE_DIR / "codex-api-state.json"
SOURCE = Path("~/.codex").expanduser()
KEY_ENV = "OPENAI_API_KEY"
CREDIT_TTL = 60.0  # same period as the accounts-page usage cache
_STATE_LOCK = threading.RLock()
NOT_SHARED = {"auth.json", "auth.lock", "models_cache.json", "app-server-control", "app-server-daemon", "ipc"}
# The plan refusal ("You've hit your usage limit", usage_limit_reached).
PLAN_RE = re.compile(r"usage[_ ]limit", re.I)
# The API refusals that hold the API step: no credits, or a refused key.
API_RE = re.compile(r"quota|billing|credit balance|insufficient|\b401\b|unauthorized|incorrect api key|"
                    r"invalid api key", re.I)


def key() -> str:
    return os.environ.get(KEY_ENV, "").strip()


def redact(text: str) -> str:
    text = claude_accounts.redact(text)
    secret = key()
    return text.replace(secret, "sk-…") if secret else text


def _state() -> dict:
    return claude_accounts._read(STATE_FILE)


def _update(**values) -> None:
    with _STATE_LOCK:
        data = _state()
        data.update(values)
        data["updated"] = time.time()
        claude_accounts._write(STATE_FILE, data)


def prepare() -> Path:
    """Make the API ``CODEX_HOME``: one link for each shared entry."""
    HOME.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(HOME, 0o700)
    with contextlib.suppress(OSError):
        for entry in SOURCE.iterdir():
            if entry.name in NOT_SHARED:
                continue
            link = HOME / entry.name
            if link.is_symlink() or link.exists():
                continue
            with contextlib.suppress(FileExistsError):
                link.symlink_to(entry)
    return HOME


def environment(base: dict, api: bool) -> dict:
    """The Codex environment of one run. Only an API run gets the key."""
    env = {k: v for k, v in base.items() if k != "CODEX_API_KEY"}
    if api:
        env["CODEX_HOME"] = str(prepare())
        env["CODEX_API_KEY"] = key()
    return env


def plan_until(now: float | None = None) -> float:
    now = time.time() if now is None else now
    until = float(_state().get("plan_limited_until") or 0)
    return until if until > now else 0.0


def api_until(now: float | None = None) -> float:
    now = time.time() if now is None else now
    until = float(_state().get("api_exhausted_until") or 0)
    return until if until > now else 0.0


def api_ready(now: float | None = None) -> bool:
    return bool(key()) and not api_until(now)


def note_credits(open_: bool | None, now: float | None = None) -> None:
    """Record whether Codex credits can pay. The balance stays out of this file."""
    if type(open_) is not bool:
        return
    now = time.time() if now is None else now
    _update(credits_open=open_, credits_checked=now)


def reconcile_plan(payload: dict, observed_at: float) -> None:
    """Clear an old plan hold when the live account confirms included usage."""
    limits = payload.get("rateLimits")
    if (payload.get("ordinaryUsageAllowed") is not True or not isinstance(limits, dict)
            or limits.get("spendControlReached") is True):
        return
    with _STATE_LOCK:
        state = _state()
        limited_at = float(state.get("plan_limited_at") or 0)
        # A recent CLI refusal wins while the account view catches up.
        if float(state.get("plan_limited_until") or 0) > observed_at and observed_at - limited_at >= CREDIT_TTL:
            _update(plan_limited_until=0, plan_limited_at=0, plan_message="")


def _credits_probe(now: float | None = None) -> bool | None:
    """The live credit flag. Tests replace this. None means the read failed."""
    from agentscope_hub import provider_usage

    observed_at = time.time() if now is None else now
    try:
        payload = provider_usage.codex_rate_limits()
    except Exception:  # noqa: BLE001 - 2026-11-26: a stuck probe stop raised TimeoutExpired into the turn
        LOG.warning("The Codex credits read failed.", exc_info=True)
        return None
    if not isinstance(payload, dict):
        return None
    reconcile_plan(payload, observed_at)
    return provider_usage.credits_open_flag(payload)


def credits_open(now: float | None = None, *, fresh: bool = False) -> bool:
    """True when purchased Codex credits can pay for a ChatGPT-login turn."""
    now = time.time() if now is None else now
    data = _state()
    checked = float(data.get("credits_checked") or 0)
    cached = data.get("credits_open")
    if not fresh and type(cached) is bool and now - checked < CREDIT_TTL:
        return cached
    found = _credits_probe(now)
    if type(found) is not bool:
        return cached if type(cached) is bool else False
    note_credits(found, now)
    return found


def route(now: float | None = None) -> str | None:
    """``plan``, ``api``, or None when Codex cannot take the turn.

    The plan step is the ChatGPT login. It spends included usage first and
    Codex credits after that. The API step runs only when the plan window is
    held and Codex credits cannot pay.
    """
    if not plan_until(now):
        return "plan"
    # A live credit read can also confirm that the included plan reopened.
    if credits_open(now) or not plan_until(now):
        return "plan"
    return "api" if api_ready(now) else None


def mark_plan_limited(message: str) -> float:
    now = time.time()
    until = claude_accounts.reset_time(message or "", now)
    if not until or until <= now:
        until = now + claude_accounts.UNKNOWN_RESET
    _update(plan_limited_until=until, plan_limited_at=now, plan_message=claude_accounts._clip(redact(message)))
    return until


def mark_exhausted(message: str) -> float:
    until = time.time() + claude_accounts.API_RECHECK
    _update(api_exhausted_until=until, api_message=claude_accounts._clip(redact(message)))
    LOG.warning("The OpenAI API step of Codex is held until %s.", gmt3.stamp(until, "%H:%M"))
    return until


def note_turn(api: bool) -> None:
    if api:
        data = _state()
        _update(api_turns=int(data.get("api_turns") or 0) + 1, api_last_used=time.time())


def unavailable_message(now: float | None = None) -> str:
    plan = plan_until(now)
    text = "the ChatGPT plan is at its usage limit"
    if plan:
        text += f" until {gmt3.stamp(plan, '%Y-%m-%d %H:%M')}"
    if not key():
        return text + f", and {KEY_ENV} is not set"
    until = api_until(now)
    return text + (f", and the OpenAI API credits are held until "
                   f"{gmt3.stamp(until, '%Y-%m-%d %H:%M')}" if until else "")


def public(now: float | None = None) -> dict:
    """The API step for the accounts page. It never holds the key."""
    now = time.time() if now is None else now
    data = _state()
    until = api_until(now)
    if not key():
        state = "no key"
    elif until:
        state = "exhausted"
    elif route(now) == "api":
        state = "in use"
    else:
        state = "available"
    return {"state": state, "until": until or None, "plan_limited_until": plan_until(now) or None,
            "message": data.get("api_message") if until else None,
            "turns": int(data.get("api_turns") or 0), "last_used": data.get("api_last_used")}
