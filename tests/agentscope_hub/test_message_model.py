"""The reply footer records the model and the reasoning effort."""
from __future__ import annotations

import unittest

from agentscope.event import ModelCallEndEvent
from agentscope.message import AssistantMsg
from agentscope_hub import cli_models as cm


class _Parameters:
    def __init__(self, effort: str) -> None:
        self.effort = effort


class _Model:
    def __init__(self, model: str, effort: str, type_: str) -> None:
        self.model = model
        self.parameters = _Parameters(effort)
        self.type = type_


def _end(reply_id: str, model: str, effort: str) -> ModelCallEndEvent:
    return ModelCallEndEvent(
        reply_id=reply_id,
        input_tokens=3,
        output_tokens=5,
        metadata={"model": model, "effort": effort},
    )


class MessageModelTest(unittest.TestCase):
    def test_served_mark_keeps_the_effort(self) -> None:
        name, effort = cm.served_mark(_Model("claude-opus-5-5", "max", "claude_code_cli"))
        self.assertEqual((name, effort), ("claude-opus-5-5", "max"))

    def test_served_mark_folds_an_antigravity_tier(self) -> None:
        folded = cm.served_mark(_Model("gemini-4-argon-medium", "high", "agy_cli"))
        self.assertEqual(folded, ("gemini-4-argon-high", ""))
        kept = cm.served_mark(_Model("gpt-oss-120b-medium", "high", "agy_cli"))
        self.assertEqual(kept, ("gpt-oss-120b-medium", ""))
        separate = cm.served_mark(_Model("gemini-4-argon", "high", "agy_cli"))
        self.assertEqual(separate, ("gemini-4-argon", "high"))

    def test_the_reply_keeps_each_pair_once(self) -> None:
        message = AssistantMsg(name="agent", content="ok", id="reply-1")
        message.append_event(_end("reply-1", "grok-4.7", "high"))
        message.append_event(_end("reply-1", "grok-4.7", "high"))
        message.append_event(_end("reply-1", "claude-opus-5-5", "max"))
        message.append_event(_end("reply-1", "", ""))
        self.assertEqual(
            message.metadata["used"],
            [
                {"model": "grok-4.7", "effort": "high"},
                {"model": "claude-opus-5-5", "effort": "max"},
            ],
        )


if __name__ == "__main__":
    unittest.main()
