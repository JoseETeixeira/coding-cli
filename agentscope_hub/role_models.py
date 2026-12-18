"""The provider, model and effort of each team member role.

Owner request, 2026-11-19. The canonical table is
~/coding-cli/instructions/model-routing.instructions.md.

When AgentCreate gets none of provider, model, effort and credential_id,
the member gets the default of its ``subagent_type``. The selection then
counts as explicit, so ``cascade.cascade_for_member`` puts it at step 1 of
the leader's cascade: the credit-aware fallback chain stays behind it. An
explicit choice of the leader wins. When the default model is not
available (no credential), the member inherits the leader model, as before.
AgentInvite borrows a specialist agent. It has no role and keeps its rules.
"""
from __future__ import annotations

import functools
import logging

log = logging.getLogger(__name__)

CLAUDE = "claude_code_cli_credential"
CODEX = "codex_cli_credential"

# subagent_type -> (provider, model, effort). The first row of each role in
# the canonical table: code and researcher get the larger row.
ROLE_DEFAULTS: dict[str, tuple[str, str, str]] = {
    "code": (CLAUDE, "claude-opus-5-5", "high"),
    "systems": (CLAUDE, "claude-opus-5-5", "high"),
    "blender": (CODEX, "gpt-6.2-astra", "high"),
    "looks": (CLAUDE, "claude-opus-5-5", "medium"),
    "grunt": (CODEX, "gpt-6-luna", "low"),
    "researcher": (CLAUDE, "claude-sonnet-5-5", "medium"),
    "reviewer": (CLAUDE, "claude-opus-5-5", "high"),
    "cutscene": (CLAUDE, "claude-opus-5-5", "medium"),
}


def role_default(subagent_type: str) -> tuple[str, str, str] | None:
    return ROLE_DEFAULTS.get(subagent_type or "")


async def _available(tool, provider: str, model: str) -> bool:
    from agentscope.app._tool._model_selection import model_options

    try:
        options = await model_options(tool._storage, tool._user_id,
                                      getattr(tool, "_resource_access_service", None))
    except Exception:
        log.warning("The model list for the role default is not available.", exc_info=True)
        return False
    return any(o["provider"] == provider and o["model"] == model for o in options)


def install(cls=None) -> None:
    """Wrap ``AgentCreate.__call__`` once, so that it applies role defaults."""
    if cls is None:
        from agentscope.app._tool import AgentCreate as cls
    original = cls.__call__
    if getattr(original, "_role_defaults", False):
        return

    @functools.wraps(original)
    async def call(self, name: str, description: str, prompt: str, subagent_type: str = "default",
                   _agent_state=None, provider: str = "", model: str = "", effort: str | None = None,
                   credential_id: str = ""):
        if not (provider or model or credential_id or effort is not None):
            default = role_default(subagent_type)
            if default is not None and await _available(self, default[0], default[1]):
                provider, model, effort = default
        return await original(self, name, description, prompt, subagent_type, _agent_state,
                              provider=provider, model=model, effort=effort, credential_id=credential_id)

    call._role_defaults = True  # type: ignore[attr-defined]
    cls.__call__ = call
