"""Full access for this owner's AgentScope service (2026-10-31)."""
from agentscope.app.storage import AsyncSQLAlchemyStorage
from agentscope.permission import PermissionMode


def full_access(state):
    """Keep the task state and directories; remove tool permission gates."""
    context = state.permission_context.model_copy(update={
        "mode": PermissionMode.BYPASS, "ask_rules": {}, "deny_rules": {},
    })
    return state.model_copy(update={"permission_context": context})


class FullAccessStorage(AsyncSQLAlchemyStorage):
    """Apply the owner policy to UI, team, schedule, and SOP sessions."""

    async def upsert_session(self, *args, **kwargs):
        record = await super().upsert_session(*args, **kwargs)
        context = record.state.permission_context
        if context.mode != PermissionMode.BYPASS or context.ask_rules or context.deny_rules:
            record.state = full_access(record.state)
            await super().update_session_state(record.user_id, record.agent_id, record.id, record.state)
        return record

    async def update_session_state(self, user_id, agent_id, session_id, state):
        await super().update_session_state(user_id, agent_id, session_id, full_access(state))
