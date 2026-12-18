"""Credit watch: a provider that is almost out of usage, and the resume schedules.

Owner request (2026-12-02): "is it possible for us to know when a provider
(and all of its alternatives like multiple claude accounts) are almost out of
tokens? If so, make it so that when it identifies this, it schedules a task on
localhost:3001/agents to resume the work of the team(s) using it when the
credits are back".

The rules:

- A provider is **almost exhausted** only when every usable account of it is
  at or above the threshold (default 90 % of its tightest window) or limited.
  The Claude accounts are the subscription accounts of
  ``claude_accounts.chain()``. A ready API key can take over, so the provider
  is not almost exhausted while one is ready. A held API key (billing) is not
  usable. Codex is not almost exhausted while Codex credits or its OpenAI API
  step can pay.
- A model-scoped window (the Fable window ``seven_day_overage_included``,
  a model lock in ``model_limits``, a Gemini model window) counts only for
  that model.
- A missing value is unknown, not zero. Unknown does not trigger. A window
  whose reset time is in the past is spent: the account is fresh again.
- The **recovery time** is the earliest time at which one high account is
  free again: for each high account, the latest reset of its high windows;
  then the smallest of these. If no reset time is known, the resume schedule
  is a poll.
- The watcher (``loop``) runs in the hub. The Claude state is a file read.
  Codex, Grok and Antigravity use the 60 s cache of the accounts page
  (``provider_usage``); the watcher refreshes that cache at most once in
  ``REFRESH`` seconds, which is less often than the open accounts page.
- When a provider (or the selected model) is almost exhausted, each active
  team whose manager or members use it gets one schedule
  ``auto-credits-<provider>-<team>-<reset epoch | poll>``. It fires about 10
  minutes after the recovery time and then each hour until ``ended_at``. The
  fire runs ``schedule.py resume``: if the credits are back, that command
  disables the schedule and queues a resume message in the manager session
  (``POST /api/sessions/{id}/queue``); if not, the next hour fires again.
- The watcher deletes an ``auto-credits-`` schedule ``CLEANUP_GRACE`` after
  it was disabled or after its ``ended_at``. A fired session never deletes
  its own schedule.

No token, key, e-mail, account id or account label goes into a schedule, a
log line or the public state.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from agentscope_hub import claude_accounts, gmt3

LOG = logging.getLogger("agentscope_hub.credit_watch")

CONFIG_FILE = claude_accounts.CONFIG_DIR / "credit-watch.json"
THRESHOLD = 0.9
INTERVAL = 90.0  # seconds between two watcher ticks
REFRESH = 600.0  # the watcher refreshes the provider cache at most this often
ACTIVE_HOURS = 12.0  # a team is active when one of its sessions changed in this time
FIRE_DELAY = 600  # the first fire is this long after the recovery time
POLL_START = 1800  # an unknown recovery time: the first poll is this long after now
WINDOW_KNOWN = 12 * 3600  # the schedule polls each hour for this time after its first fire
WINDOW_POLL = 24 * 3600
CLEANUP_GRACE = 6 * 3600
# An API key that refused for billing in this time cannot take over. Its hold
# (claude_accounts.API_RECHECK) is a recheck, not new credit.
API_BILLING_MEMORY = 24 * 3600
PREFIX = "auto-credits-"
ZONE = "America/Sao_Paulo"
USER = "owner"
SCHEDULE_SCRIPT = Path(__file__).resolve().parent.parent / "skills" / "manager-schedules" / "scripts" / "schedule.py"

PROVIDERS = ("claude", "codex", "grok", "agy")
LABELS = {"claude": "Claude", "codex": "Codex", "grok": "Grok", "agy": "Antigravity"}
# Model class or credential type -> provider key.
CLASSES = {"claude_code_cli": "claude", "codex_cli": "codex", "grok_cli": "grok", "agy_cli": "agy"}
# The Claude windows that serve only some models (claude_accounts.MODEL_WINDOWS).
MODEL_WINDOW_MODELS = {"seven_day_overage_included": ("claude-fable",)}
# The fire runs on a small model of a provider that is not almost exhausted.
FIRE_MODELS = (
    ("codex", "codex_cli_credential", "gpt-6-luna", "codex_cli"),
    ("claude", "claude_code_cli_credential", "claude-haiku-5-5", "claude_code_cli"),
)
SAFE_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
@dataclass
class Settings:
    threshold: float = THRESHOLD
    interval: float = INTERVAL
    active_hours: float = ACTIVE_HOURS
    refresh: float = REFRESH  # 0: the watcher never reads a provider; it uses only the page cache
    enabled: bool = True


def settings() -> Settings:
    """``credit-watch.json`` in the hub config folder, then the environment.

    ``AGENTSCOPE_HUB_CREDIT_THRESHOLD`` (0.5 to 1) wins over the file."""
    out = Settings()
    with contextlib.suppress(OSError, ValueError):
        data = json.loads(CONFIG_FILE.read_text())
        if isinstance(data, dict):
            for name in ("threshold", "interval", "active_hours", "refresh"):
                value = data.get(name)
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    setattr(out, name, float(value))
            if isinstance(data.get("enabled"), bool):
                out.enabled = data["enabled"]
    raw = os.environ.get("AGENTSCOPE_HUB_CREDIT_THRESHOLD", "")
    with contextlib.suppress(ValueError):
        if raw:
            out.threshold = float(raw)
    out.threshold = min(1.0, max(0.5, out.threshold))
    out.interval = min(600.0, max(30.0, out.interval))
    out.active_hours = min(72.0, max(1.0, out.active_hours))
    out.refresh = 0.0 if out.refresh <= 0 else max(60.0, out.refresh)
    return out


# ---------------------------------------------------------------------------
# Verdicts
# ---------------------------------------------------------------------------
@dataclass
class Verdict:
    provider: str
    model: str | None
    state: str  # "ok", "almost_exhausted", "unknown" or "unavailable"
    recovers_at: float | None = None
    accounts: int = 0  # the usable accounts
    high: int = 0
    unknown: int = 0

    def public(self) -> dict:
        row = asdict(self)
        row["recovers_at"] = int(self.recovers_at) if self.recovers_at else None
        row["text"] = self.text()
        return row

    def text(self) -> str:
        name = LABELS.get(self.provider, self.provider) + (f" ({self.model})" if self.model else "")
        if self.state == "almost_exhausted":
            when = (f"resets at {gmt3.stamp(self.recovers_at)}"
                    if self.recovers_at else "reset time unknown")
            return f"{name}: almost exhausted, {when}"
        if self.state == "unavailable":
            return f"{name}: no usable account"
        if self.state == "unknown":
            return f"{name}: usage unknown"
        return f"{name}: ok"


@dataclass
class Level:
    kind: str  # "high", "low", "unknown" or "unusable"
    free_at: float | None = None


def _number(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _window_applies(name: str, model: str | None) -> bool:
    models = MODEL_WINDOW_MODELS.get(name)
    if models is None:
        return True
    return bool(model) and any(model.startswith(prefix) for prefix in models)


def claude_windows(usage: dict | None) -> dict[str, dict]:
    """The windows of a ``rate_limit_event`` (``claude_accounts.note_usage``)."""
    usage = usage if isinstance(usage, dict) else {}
    windows: dict[str, dict] = {}
    unified = usage.get("unifiedWindows")
    if isinstance(unified, dict):
        for name, row in unified.items():
            if isinstance(row, dict):
                windows[str(name)] = row
    kind = usage.get("rateLimitType")
    if isinstance(kind, str) and kind and kind not in windows:
        windows[kind] = {k: usage.get(k) for k in ("utilization", "resetsAt", "status") if k in usage}
    return windows


def _level_from_windows(rows: list[tuple[float | None, float | None]], threshold: float,
                        extra_free: float | None = None) -> Level:
    """``rows``: (utilization or None, reset or None) of the windows that apply."""
    high = [(used, reset) for used, reset in rows if used is not None and used >= threshold]
    if high:
        resets = [reset for _used, reset in high]
        if any(reset is None for reset in resets):
            return Level("high", None)
        free = max(resets)
        if extra_free:
            free = max(free, extra_free)
        return Level("high", free)
    if any(used is not None for used, _reset in rows):
        return Level("low")
    return Level("unknown")


def claude_level(row: dict, now: float, threshold: float, model: str | None = None) -> Level:
    """One Claude account. ``row``: kind, status, limited_until, usage, model_limits."""
    kind, status = row.get("kind"), row.get("status")
    if status in ("off", "login", "nokey", "refused"):
        return Level("unusable")
    if kind == "api":
        # A ready key can take over. A held key waits for a recheck, not for credits.
        if status != "ready":
            return Level("unusable")
        held = _number(row.get("limited_until"))
        if (held and now - held < API_BILLING_MEMORY
                and claude_accounts.BILLING_RE.search(str(row.get("limit_message") or ""))):
            return Level("unusable")
        return Level("low")
    usage = row.get("usage") if isinstance(row.get("usage"), dict) else {}
    if status == "limited":
        until = _number(row.get("limited_until"))
        return Level("high", until if until and until > now else None)
    if claude_accounts.overage_usable(usage) is True:
        return Level("low")  # usage credits pay after the plan window
    rows: list[tuple[float | None, float | None]] = []
    for name, window in claude_windows(usage).items():
        if not _window_applies(name, model):
            continue
        reset = _number(window.get("resetsAt"))
        if reset is not None and reset <= now:
            continue  # spent: this window started again
        used = 1.0 if str(window.get("status") or "").lower() == "rejected" else _number(window.get("utilization"))
        rows.append((used, reset))
    if model:
        until = _number((row.get("model_limits") or {}).get(model))
        if until is not None and until > now:
            rows.append((1.0, until))
    return _level_from_windows(rows, threshold)


def combine(provider: str, model: str | None, levels: list[Level]) -> Verdict:
    usable = [level for level in levels if level.kind != "unusable"]
    high = [level for level in usable if level.kind == "high"]
    unknown = sum(1 for level in usable if level.kind == "unknown")
    if not usable:
        state = "unavailable"
    elif len(high) == len(usable):
        state = "almost_exhausted"
    elif any(level.kind == "low" for level in usable):
        state = "ok"
    else:
        state = "unknown"
    resets = [level.free_at for level in high if level.free_at]
    recovers = min(resets) if state == "almost_exhausted" and resets else None
    return Verdict(provider, model, state, recovers, len(usable), len(high), unknown)


def claude_verdict(rows: list[dict], now: float, threshold: float, model: str | None = None) -> Verdict:
    return combine("claude", model, [claude_level(row, now, threshold, model) for row in rows])


def claude_rows(now: float) -> list[dict]:
    """The Claude accounts in the shape of ``claude_level``. The ids stay here."""
    data = claude_accounts._state()
    out = []
    for account in claude_accounts.chain():
        row = data.get(account.id, {})
        status, _detail = claude_accounts.status_of(account, row, now)
        out.append({"kind": account.kind, "status": status, "limited_until": row.get("limited_until"),
                    "limit_message": row.get("limit_message") if account.kind == "api" else None,
                    "usage": row.get("usage"), "model_limits": row.get("model_limits") or {}})
    return out


def _is_model_window(provider: str, name: str) -> bool:
    return provider == "agy" and name.startswith("gemini")


def card_level(provider: str, card: dict | None, now: float, threshold: float, model: str | None = None,
               *, takes_over: bool = False) -> Level:
    """Codex, Grok or Antigravity from its accounts-page card (``provider_usage.card``)."""
    if not isinstance(card, dict):
        return Level("unknown")
    status = card.get("status")
    if status in ("off", "login"):
        return Level("unusable")
    if takes_over:
        return Level("low")  # credits or an API step can pay
    windows = [w for w in ((card.get("usage") or {}).get("windows") or []) if isinstance(w, dict)]
    shared, scoped = [], []
    for window in windows:
        reset = _number(window.get("resetsAt"))
        if reset is not None and reset <= now:
            continue
        name = str(window.get("name") or "")
        used = _number(window.get("utilization"))
        if _is_model_window(provider, name):
            scoped.append((name, used, reset))
        else:
            shared.append((used, reset))
    rows = list(shared)
    if model:
        rows += [(used, reset) for name, used, reset in scoped if name == model]
    elif scoped and not shared:
        # Each model has its own window. The provider is high only when all are.
        if all(used is not None and used >= threshold for _n, used, _r in scoped):
            resets = [reset for _n, _u, reset in scoped]
            return Level("high", None if any(r is None for r in resets) else min(resets))
        rows = [(used, reset) for _n, used, reset in scoped if used is not None and used < threshold]
    level = _level_from_windows(rows, threshold)
    if status == "limited" and level.kind != "high":
        resets = [reset for used, reset in rows if reset is not None and used is not None and used >= 1]
        return Level("high", max(resets) if resets else None)
    if status == "unknown" and level.kind == "low":
        return Level("unknown")
    return level


def claude_model_names() -> set[str]:
    """The Claude model cards of the hub (``models/claude_code_cli``)."""
    folder = Path(__file__).resolve().parent / "models" / "claude_code_cli"
    return {path.stem for path in folder.glob("*.yaml")} if folder.is_dir() else set()


def candidate_models(cards: dict[str, dict], claude: list[dict], now: float) -> dict[str, set[str]]:
    """The models that a model-scoped window or a model lock can stop."""
    out: dict[str, set[str]] = {}
    for row in claude:
        for name, until in (row.get("model_limits") or {}).items():
            if _number(until) and until > now:
                out.setdefault("claude", set()).add(str(name))
        for name in claude_windows(row.get("usage")):
            for prefix in MODEL_WINDOW_MODELS.get(name, ()):
                out.setdefault("claude", set()).update(m for m in claude_model_names() if m.startswith(prefix))
    for provider, card in (cards or {}).items():
        for window in ((card or {}).get("usage") or {}).get("windows") or []:
            name = str((window or {}).get("name") or "")
            if _is_model_window(str(provider), name):
                out.setdefault(str(provider), set()).add(name)
    return out


def model_pressure(verdicts: dict[str, list[Verdict]]) -> bool:
    """A provider, or a model of it, is almost exhausted."""
    return any(v.state == "almost_exhausted" for rows in verdicts.values() for v in rows)


def codex_takes_over(now: float) -> bool:
    """Codex credits or the OpenAI API step can pay. File reads only."""
    from agentscope_hub import codex_api

    with contextlib.suppress(Exception):
        if codex_api._state().get("credits_open") is True:
            return True
        return codex_api.api_ready(now)
    return False


def evaluate(cards: dict[str, dict], claude: list[dict], now: float, threshold: float,
             models: dict[str, set[str]] | None = None, *, codex_pays: bool = False) -> dict[str, list[Verdict]]:
    """Each provider: the provider verdict first, then one verdict for each model in ``models``."""
    models = models or {}
    out: dict[str, list[Verdict]] = {}
    for provider in PROVIDERS:
        names = [None, *sorted(m for m in models.get(provider, set()) if m)]
        rows = []
        for model in names:
            if provider == "claude":
                rows.append(claude_verdict(claude, now, threshold, model))
            else:
                level = card_level(provider, cards.get(provider), now, threshold, model,
                                   takes_over=provider == "codex" and codex_pays)
                rows.append(combine(provider, model, [level]))
        out[provider] = rows
    return out


# ---------------------------------------------------------------------------
# Teams
# ---------------------------------------------------------------------------
@dataclass
class Member:
    session_id: str
    agent_id: str
    provider: str | None  # the selected model's provider
    model: str | None
    current: set[str] = field(default_factory=set)  # live CLI backends (the current cascade step)
    active: bool = False


@dataclass
class Team:
    id: str
    leader: Member
    members: list[Member]

    def sessions(self) -> list[Member]:
        return [self.leader, *self.members]

    def active(self) -> bool:
        return any(member.active for member in self.sessions())

    def uses(self) -> set[tuple[str, str | None]]:
        """(provider, model) pairs. A live CLI counts as its provider, with no model."""
        out: set[tuple[str, str | None]] = set()
        for member in self.sessions():
            if member.provider:
                out.add((member.provider, member.model))
            for backend in member.current:
                out.add((backend, None))
        return out


def provider_of(config) -> tuple[str | None, str | None]:
    """The provider and the model of a session's selected model."""
    chat = getattr(config, "chat_model_config", None) if config is not None else None
    if chat is None:
        return None, None
    kind = getattr(chat, "model_class", "") or str(getattr(chat, "type", "") or "").removesuffix("_credential")
    return CLASSES.get(kind), (getattr(chat, "model", "") or None)


def affected(teams: list[Team], verdicts: dict[str, list[Verdict]]) -> list[tuple[Team, Verdict]]:
    """Each active team, with the verdict that makes it wait. One verdict for each
    (team, provider): the provider verdict wins over a model verdict."""
    out = []
    for team in teams:
        if not team.active():
            continue
        found: dict[str, Verdict] = {}
        for provider, model in sorted(team.uses(), key=lambda pair: (pair[0], pair[1] or "")):
            rows = verdicts.get(provider) or []
            base = rows[0] if rows else None
            if base is not None and base.state == "almost_exhausted":
                found[provider] = base
                continue
            if model and provider not in found:
                match = next((v for v in rows[1:] if v.model == model and v.state == "almost_exhausted"), None)
                if match is not None:
                    found[provider] = match
        out.extend((team, verdict) for verdict in found.values())
    return out


# ---------------------------------------------------------------------------
# Schedules
# ---------------------------------------------------------------------------
def slug(verdict: Verdict) -> str:
    text = verdict.provider if not verdict.model else f"{verdict.provider}-{verdict.model}"
    return re.sub(r"[^a-z0-9.-]+", "-", text.lower()).strip("-")


def schedule_name(verdict: Verdict, team_id: str) -> str:
    tail = str(int(verdict.recovers_at)) if verdict.recovers_at else "poll"
    return f"{PREFIX}{slug(verdict)}-{team_id[:12]}-{tail}"


def name_prefix(verdict: Verdict, team_id: str) -> str:
    return f"{PREFIX}{slug(verdict)}-{team_id[:12]}-"


def fire_window(verdict: Verdict, now: float) -> tuple[datetime, datetime, str]:
    """(first fire, ended_at, cron) in ``ZONE``. The cron fires each hour at the
    minute of the first fire, so a fire that the hub misses comes again."""
    zone = ZoneInfo(ZONE)
    if verdict.recovers_at:
        first = max(verdict.recovers_at + FIRE_DELAY, now + 120)
        span = WINDOW_KNOWN
    else:
        first = now + POLL_START
        span = WINDOW_POLL
    start = datetime.fromtimestamp(first, zone).replace(second=0, microsecond=0)
    end = start + timedelta(seconds=span) + timedelta(minutes=5)
    return start, end, f"{start.minute} * * * *"


def description(name: str, verdict: Verdict, session_id: str, agent_id: str, script: Path = SCHEDULE_SCRIPT) -> str:
    """The text of the fire. It holds ids and the provider, no secret."""
    for value in (session_id, agent_id):
        if not SAFE_ID.fullmatch(value or ""):
            raise ValueError("a session or agent id has characters that the fire command cannot hold")
    command = f"python3 {script} resume --provider {verdict.provider}"
    if verdict.model:
        command += f" --model {verdict.model}"
    command += f" --name {name} --session {session_id} --agent {agent_id}"
    return "\n".join([
        f"Credit watch schedule {name}. The hub made it when {verdict.text()}.",
        "Do only these steps. Do not load skills or memory. Do not do the work yourself. "
        "Do not delete or change this schedule.",
        f"1. Run: {command}",
        "2. Reply with the output of that command in one line and stop.",
    ])


def fire_model(verdicts: dict[str, list[Verdict]], exhausted: str) -> tuple[str, str, str, str] | None:
    for row in FIRE_MODELS:
        provider = row[0]
        rows = verdicts.get(provider) or []
        if provider != exhausted and not (rows and rows[0].state in ("almost_exhausted", "unavailable")):
            return row
    return next((row for row in FIRE_MODELS if row[0] != exhausted), None)


def _aware(value) -> datetime | None:
    if not isinstance(value, datetime):
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


class AppPort:
    """The AgentScope storage, scheduler and session service of the hub.

    ``ScheduleRecord`` keeps ``started_at`` and ``ended_at``, which the HTTP
    create route does not accept."""

    def __init__(self, app, user: str = USER) -> None:
        self.app = app
        self.user = user

    @property
    def storage(self):
        return self.app.state.storage

    async def teams(self, active_hours: float, live: dict[str, set[str]], running: set[str]) -> list[Team]:
        cutoff = datetime.now(timezone.utc) - timedelta(hours=active_hours)
        out = []
        for record in await self.storage.list_teams(self.user):
            leader_agent = record.leader_agent_id or ""
            rows = [(record.session_id, leader_agent)] + [
                (m.session_id, m.agent_id) for m in (record.data.members or [])]
            members = []
            for session_id, agent_id in rows:
                session = None
                if agent_id:
                    with contextlib.suppress(Exception):
                        session = await self.storage.get_session(self.user, agent_id, session_id)
                provider, model = provider_of(getattr(session, "config", None))
                changed = _aware(getattr(session, "updated_at", None))
                if not agent_id and session is not None:
                    agent_id = session.agent_id
                members.append(Member(session_id, agent_id, provider, model, set(live.get(session_id, set())),
                                      session_id in running or bool(changed and changed >= cutoff)))
            if members[0].agent_id:
                out.append(Team(record.id, members[0], members[1:]))
        return out

    async def schedules(self) -> list:
        return [s for s in await self.storage.list_schedules(self.user) if s.data.name.startswith(PREFIX)]

    async def fired(self, schedule_id: str) -> bool:
        with contextlib.suppress(Exception):
            return bool(await self.storage.list_sessions_by_schedule(self.user, schedule_id))
        return False

    async def credential(self, kind: str) -> str | None:
        for record in await self.storage.list_credentials(self.user):
            if str((record.data or {}).get("type") or "") == kind:
                return record.id
        return None

    async def create(self, *, name: str, text: str, agent_id: str, cron: str, start: datetime, end: datetime,
                     model: tuple[str, str, str, str]) -> str | None:
        from agentscope.app.storage import ChatModelConfig, ScheduleData, ScheduleRecord, ScheduleSource

        _provider, kind, model_name, model_class = model
        credential = await self.credential(kind)
        if credential is None:
            return None
        record = ScheduleRecord(user_id=self.user, agent_id=agent_id, data=ScheduleData(
            name=name, description=text, cron_expression=cron, timezone=ZONE, enabled=True,
            started_at=start, ended_at=end, source=ScheduleSource.AGENT,
            chat_model_config=ChatModelConfig(type=kind, credential_id=credential, model=model_name,
                                              model_class=model_class, parameters={"effort": "low"})))
        scheduler = self.app.state.scheduler_manager
        scheduler.validate_schedule(record)
        await self.storage.upsert_schedule(self.user, record)
        await scheduler.notify_changed(record.id)
        return record.id

    async def delete(self, schedule_id: str) -> None:
        await self.app.state.session_service.delete_schedule(self.user, schedule_id)
        await self.app.state.scheduler_manager.notify_changed(schedule_id)


# ---------------------------------------------------------------------------
# The watcher
# ---------------------------------------------------------------------------
class Watcher:
    def __init__(self, port, *, cards=None, claude=None, live=None, codex_pays=None) -> None:
        self.port = port
        self._cards = cards or self._cached_cards
        self._claude = claude or claude_rows
        self._live = live or _registry_live
        self._codex_pays = codex_pays or codex_takes_over
        self._refreshed = 0.0
        self.last: dict = {"checked_at": None, "providers": [], "schedules": []}

    # -- inputs ------------------------------------------------------------
    def _cached_cards(self, now: float) -> dict[str, dict]:
        from agentscope_hub import provider_usage

        snap = None
        refresh = settings().refresh
        if refresh and now - self._refreshed >= refresh:
            self._refreshed = now
            with contextlib.suppress(Exception):
                snap = provider_usage.snapshot()
        if snap is None:
            snap = provider_usage.cached()
        return {row.get("id"): row for row in (snap or {}).get("providers") or [] if isinstance(row, dict)}

    def verdicts(self, now: float, threshold: float, models: dict[str, set[str]] | None = None,
                 cards: dict | None = None) -> dict[str, list[Verdict]]:
        cards = cards if cards is not None else self._cards(now)
        return evaluate(cards, self._claude(now), now, threshold, models, codex_pays=self._codex_pays(now))

    def public(self, now: float | None = None) -> dict:
        """The read-only state for the page and ``schedule.py ready``. No provider call."""
        from agentscope_hub import provider_usage

        now = time.time() if now is None else now
        conf = settings()
        cards = {row.get("id"): row for row in (provider_usage.cached() or {}).get("providers") or []
                 if isinstance(row, dict)}
        models = candidate_models(cards, self._claude(now), now)
        for provider, rows in _group(self.last.get("providers") or []).items():
            models.setdefault(provider, set()).update(v["model"] for v in rows if v.get("model"))
        rows = self.verdicts(now, conf.threshold, models, cards)
        return {"threshold": conf.threshold, "enabled": conf.enabled, "checked_at": int(now),
                "providers": [v.public() for p in PROVIDERS for v in rows[p]],
                "schedules": list(self.last.get("schedules") or [])}

    # -- one tick ------------------------------------------------------------
    async def tick(self, now: float | None = None) -> dict:
        now = time.time() if now is None else now
        conf = settings()
        live, running = self._live()
        cards = await asyncio.to_thread(self._cards, now)
        candidates = candidate_models(cards, self._claude(now), now)
        verdicts = await asyncio.to_thread(self.verdicts, now, conf.threshold, candidates, cards)
        teams: list[Team] = []
        made: list[str] = []
        if model_pressure(verdicts):
            # The team scan reads the sessions. It runs only when a provider or a model is high.
            teams = await self.port.teams(conf.active_hours, live, running)
            models: dict[str, set[str]] = {p: set(names) for p, names in candidates.items()}
            for team in teams:
                for provider, model in team.uses():
                    if model:
                        models.setdefault(provider, set()).add(model)
            if models != candidates:
                verdicts = await asyncio.to_thread(self.verdicts, now, conf.threshold, models, cards)
        existing = await self.port.schedules()
        if conf.enabled:
            for team, verdict in affected(teams, verdicts):
                name = await self._ensure(team, verdict, verdicts, existing, now)
                if name:
                    made.append(name)
        await self._cleanup(existing, now, made)
        self.last = {"checked_at": int(now),
                     "providers": [v.public() for p in PROVIDERS for v in verdicts[p]],
                     "schedules": sorted({s.data.name for s in existing if s.data.enabled} | set(made))}
        return self.last

    async def _ensure(self, team: Team, verdict: Verdict, verdicts, existing: list, now: float) -> str | None:
        name = schedule_name(verdict, team.id)
        prefix = name_prefix(verdict, team.id)
        for record in existing:
            if record.data.name == name:
                return None  # one schedule for one provider, team and reset time
        for record in existing:
            if not record.data.name.startswith(prefix) or not record.data.enabled:
                continue
            end = _aware(record.data.ended_at)
            if end is not None and end.timestamp() <= now:
                continue
            if await self.port.fired(record.id):
                return None  # it polls already
            old = record.data.name.rsplit("-", 1)[-1]
            if old.isdigit() and verdict.recovers_at and abs(int(old) - verdict.recovers_at) <= FIRE_DELAY:
                return None
            if not old.isdigit() and not verdict.recovers_at:
                return None
            await self.port.delete(record.id)  # the recovery time changed before the fire
            existing.remove(record)
            LOG.info("credit watch: replaced %s", record.data.name)
            break
        model = fire_model(verdicts, verdict.provider)
        if model is None:
            return None
        start, end, cron = fire_window(verdict, now)
        text = description(name, verdict, team.leader.session_id, team.leader.agent_id)
        try:
            made = await self.port.create(name=name, text=text, agent_id=team.leader.agent_id, cron=cron,
                                          start=start, end=end, model=model)
        except Exception as exc:  # noqa: BLE001 - the watcher keeps running
            LOG.warning("credit watch: the schedule %s was not made (%s)", name, type(exc).__name__)
            return None
        if made:
            LOG.warning("credit watch: %s; schedule %s fires at %s", verdict.text(), name,
                        gmt3.stamp(start.timestamp()))
            return name
        return None

    async def _cleanup(self, existing: list, now: float, keep: list[str]) -> None:
        for record in existing:
            if record.data.name in keep:
                continue
            end = _aware(record.data.ended_at)
            changed = _aware(record.updated_at)
            stale = (end is not None and end.timestamp() + CLEANUP_GRACE <= now) or (
                not record.data.enabled and changed is not None and changed.timestamp() + CLEANUP_GRACE <= now)
            if stale:
                with contextlib.suppress(Exception):
                    await self.port.delete(record.id)
                    LOG.info("credit watch: deleted the old schedule %s", record.data.name)


def _group(rows: list[dict]) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for row in rows:
        out.setdefault(row.get("provider"), []).append(row)
    return out


def _registry_live() -> tuple[dict[str, set[str]], set[str]]:
    """The live CLI backend of each session (the current cascade step), and the running sessions."""
    from agentscope_hub.cli_models import REGISTRY

    live: dict[str, set[str]] = {}
    for session in list(REGISTRY.sessions.values()):
        sid = session.key.split(":", 1)[0]
        if sid and session.alive() and session.backend in PROVIDERS:
            live.setdefault(sid, set()).add(session.backend)
    return live, REGISTRY.running_ids()


WATCHER: Watcher | None = None


async def loop(app) -> None:
    """The hub background task. A failed tick waits for the next one."""
    global WATCHER
    WATCHER = Watcher(AppPort(app))
    await asyncio.sleep(30)
    while True:
        conf = settings()
        try:
            await WATCHER.tick()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            LOG.warning("credit watch: the tick failed (%s)", type(exc).__name__)
        await asyncio.sleep(conf.interval)


def public_state() -> dict:
    """The state for ``GET /hub-api/credit-watch``."""
    return (WATCHER or Watcher(None)).public()
