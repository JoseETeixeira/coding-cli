"""One provider cascade for every new session.

A step is a provider, a model, an effort, and a credential id. The record
holds no provider secret. The service keeps one default in
``provider-cascade.json``. A session stores its own copy.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path

from agentscope.app.storage import ChatModelConfig, SessionConfig

from agentscope_hub.cli_models import (
    AgyChatModel,
    ClaudeCodeChatModel,
    CodexChatModel,
    GrokChatModel,
    STATE_DIR,
)
from agentscope_hub.muse_glimmer import MuseGlimmerChatModel

log = logging.getLogger(__name__)

FILE = STATE_DIR / "provider-cascade.json"

# Credential type, model class, model name. Empty effort means the CLI default.
INITIAL = (
    ("claude_code_cli_credential", "claude_code_cli", "claude-opus-5-5"),
    ("codex_cli_credential", "codex_cli", "gpt-6.2-astra"),
    ("grok_cli_credential", "grok_cli", "grok-4.7"),
    ("agy_cli_credential", "agy_cli", "gemini-4-argon-high"),
)
_MODELS = {
    "claude_code_cli": ClaudeCodeChatModel,
    "codex_cli": CodexChatModel,
    "grok_cli": GrokChatModel,
    "agy_cli": AgyChatModel,
    "muse_glimmer": MuseGlimmerChatModel,
}
_CARDS = Path(__file__).resolve().parent / "models"


class CascadeError(ValueError):
    """The cascade is not valid. The previous list stays in place."""


def provider_key(type_name: str) -> str:
    """One chat CLI, whether the name is a credential type or a model class."""
    name = type_name or ""
    if name.endswith("_credential"):
        name = name[: -len("_credential")]
    return name


def initial_steps() -> list[ChatModelConfig]:
    """The list used before the owner saves one. Each effort is empty."""
    return [
        ChatModelConfig(
            type=cred_type,
            credential_id="",
            model=model,
            model_class=model_class,
            parameters={"effort": ""},
        )
        for cred_type, model_class, model in INITIAL
    ]


def _efforts(model_class: str) -> set[str]:
    cls = _MODELS.get(model_class)
    if cls is None:
        return set()
    annotation = cls.Parameters.model_fields["effort"].annotation
    return set(getattr(annotation, "__args__", ()) or ())


def _known_models(model_class: str) -> set[str]:
    folder = _CARDS / model_class
    if not folder.is_dir():
        return set()
    return {path.stem for path in folder.glob("*.yaml")}


def _as_step(raw: ChatModelConfig | dict) -> ChatModelConfig:
    if isinstance(raw, ChatModelConfig):
        return raw.model_copy(deep=True)
    if isinstance(raw, dict):
        return ChatModelConfig.model_validate(raw)
    raise CascadeError("A cascade step is not a model configuration.")


def validate_steps(raw: list | None) -> list[ChatModelConfig]:
    """Reject an empty list, a repeated provider, a foreign model, or a bad effort."""
    if not raw:
        raise CascadeError("The cascade is empty.")
    steps: list[ChatModelConfig] = []
    seen: set[str] = set()
    for item in raw:
        step = _as_step(item)
        key = provider_key(step.type)
        model_class = step.model_class or key
        if provider_key(model_class) != key:
            raise CascadeError("The model class does not match the provider.")
        if key in seen:
            raise CascadeError(f"Provider {key} appears twice.")
        if key not in _MODELS:
            raise CascadeError(f"{key} is not a chat CLI.")
        if step.model not in _known_models(model_class):
            raise CascadeError(f"{step.model} is not a model of {key}.")
        effort = ""
        if isinstance(step.parameters, dict):
            effort = step.parameters.get("effort") or ""
        if not isinstance(effort, str) or effort not in _efforts(model_class):
            raise CascadeError(f"{step.model} does not accept effort {effort!r}.")
        seen.add(key)
        steps.append(step)
    return steps


def load_default() -> list[ChatModelConfig]:
    """The saved list, or the initial list when the file is missing or unusable."""
    if not FILE.is_file():
        return initial_steps()
    try:
        data = json.loads(FILE.read_text(encoding="utf-8"))
        raw = data.get("steps") if isinstance(data, dict) else None
        return validate_steps(raw)
    except Exception as exc:
        log.warning(
            "The provider cascade file cannot be used (%s). The service uses the initial list.",
            type(exc).__name__,
        )
        return initial_steps()


def save_default(steps: list[ChatModelConfig]) -> None:
    """Write the default. The caller has already validated the steps."""
    FILE.parent.mkdir(parents=True, exist_ok=True)
    payload = {"steps": [step.model_dump() for step in steps]}
    temporary = FILE.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    temporary.replace(FILE)


def _credential_index(records) -> tuple[dict[str, str], set[str]]:
    by_type: dict[str, str] = {}
    known: set[str] = set()
    for record in records:
        kind = str((getattr(record, "data", None) or {}).get("type") or "")
        known.add(record.id)
        if kind and kind not in by_type:
            by_type[kind] = record.id
    return by_type, known


async def _with_credentials(storage, user_id: str, steps: list[ChatModelConfig], *, skip_missing: bool):
    by_type, known = _credential_index(await storage.list_credentials(user_id))
    out: list[ChatModelConfig] = []
    for step in steps:
        step = step.model_copy(deep=True)
        if step.credential_id and step.credential_id not in known:
            if skip_missing:
                continue
        elif not step.credential_id:
            found = by_type.get(step.type, "")
            if not found:
                if skip_missing:
                    continue
            else:
                step.credential_id = found
        out.append(step)
    return out


async def display_default(storage, user_id: str) -> list[ChatModelConfig]:
    """The default for the page. A missing credential id stays empty."""
    return await _with_credentials(storage, user_id, load_default(), skip_missing=False)


async def resolved_default(storage, user_id: str) -> list[ChatModelConfig]:
    """The default for a new session. A step with no credential is left out."""
    return await _with_credentials(storage, user_id, load_default(), skip_missing=True)


async def assert_credentials(storage, user_id: str, steps: list[ChatModelConfig]) -> None:
    """Reject a step whose credential is missing or belongs to another provider."""
    by_id = {record.id: record for record in await storage.list_credentials(user_id)}
    for step in steps:
        record = by_id.get(step.credential_id)
        if record is None:
            raise CascadeError("A step names a credential that is not available.")
        kind = str((record.data or {}).get("type") or "")
        if kind != step.type:
            raise CascadeError("A step credential does not match its provider.")


def promote(explicit: ChatModelConfig, steps: list[ChatModelConfig]) -> list[ChatModelConfig]:
    """Put one model first. The rest follow, with each provider once."""
    first = explicit.model_copy(deep=True)
    out = [first]
    seen = {provider_key(first.type)}
    for step in steps:
        key = provider_key(step.type)
        if key in seen:
            continue
        out.append(step.model_copy(deep=True))
        seen.add(key)
    return out


def legacy_steps(
    primary: ChatModelConfig | None,
    fallback: ChatModelConfig | None,
    default: list[ChatModelConfig],
) -> list[ChatModelConfig]:
    """Primary, a different-provider fallback, then the remaining default steps."""
    out: list[ChatModelConfig] = []
    seen: set[str] = set()
    for step in (primary, fallback):
        if step is None:
            continue
        key = provider_key(step.type)
        if key in seen:
            continue
        out.append(step.model_copy(deep=True))
        seen.add(key)
    for step in default:
        key = provider_key(step.type)
        if key in seen:
            continue
        out.append(step.model_copy(deep=True))
        seen.add(key)
    return out


def _pair(steps: list[ChatModelConfig]) -> tuple[ChatModelConfig | None, ChatModelConfig | None]:
    if not steps:
        return None, None
    return steps[0], steps[1] if len(steps) > 1 else None


def _dump_aligned(updates: dict, steps: list[ChatModelConfig]) -> None:
    updates["provider_cascade"] = [step.model_dump() for step in steps]
    updates["chat_model_config"] = steps[0].model_dump()
    updates["fallback_chat_model_config"] = steps[1].model_dump() if len(steps) > 1 else None


async def apply_create(storage, user_id: str, chat: ChatModelConfig | None, supplied: list | None):
    """The cascade for a new session.

    A supplied list is kept after validation. An explicit model becomes
    step 1 and the default follows. An omitted model copies the default.
    """
    if supplied:
        steps = validate_steps(supplied)
    else:
        default = await resolved_default(storage, user_id)
        if chat is None:
            steps = default
        else:
            steps = promote(chat, default) if default else [chat.model_copy(deep=True)]
    primary, fallback = _pair(steps)
    return primary, fallback, steps or None


def apply_patch(config: SessionConfig, updates: dict) -> dict:
    """Keep step 1 equal to the chat model, and step 2 equal to the fallback."""
    if "provider_cascade" in updates:
        _dump_aligned(updates, validate_steps(updates.get("provider_cascade")))
        return updates
    raw = updates.get("chat_model_config")
    if not raw:
        return updates
    explicit = raw if isinstance(raw, ChatModelConfig) else ChatModelConfig.model_validate(raw)
    base = list(config.provider_cascade or [])
    steps = promote(explicit, base) if base else [explicit.model_copy(deep=True)]
    _dump_aligned(updates, steps)
    return updates


async def materialize_session(storage, user_id: str, session, *, store: bool = True):
    """Give a session one cascade when it does not have one yet.

    ``state`` stays unset so the stored conversation is not replaced.
    ``store=False`` only fills the returned record. A list during a turn
    uses that, so the write does not race the turn's state save.
    """
    if session.config.provider_cascade:
        return session
    steps = legacy_steps(
        session.config.chat_model_config,
        session.config.fallback_chat_model_config,
        await resolved_default(storage, user_id),
    )
    if not steps:
        return session
    primary, fallback = _pair(steps)
    config = session.config.model_copy(update={
        "provider_cascade": steps,
        "chat_model_config": primary,
        "fallback_chat_model_config": fallback,
    })
    updated = session.model_copy(update={"config": config})
    if not store:
        return updated
    try:
        return await storage.upsert_session(
            user_id=session.user_id or user_id,
            agent_id=session.agent_id,
            config=config,
            session_id=session.id,
        )
    except Exception:
        log.warning("The provider cascade was not stored for session %s.", session.id)
        return updated


async def cascade_for_member(storage, user_id: str, session, selected: ChatModelConfig | None, explicit: bool):
    """Copy a session cascade, or put an explicit model at step 1 of it."""
    session = await materialize_session(storage, user_id, session)
    base = list(session.config.provider_cascade or [])
    if explicit and selected is not None:
        steps = promote(selected, base)
    else:
        steps = [step.model_copy(deep=True) for step in base]
    if not steps and selected is not None:
        steps = [selected.model_copy(deep=True)]
    primary, fallback = _pair(steps)
    return primary or selected, fallback, steps or None
