"""Muse Glimmer sends reasoning strength to the local server."""
from __future__ import annotations

import unittest

from agentscope.message import Msg, TextBlock

from agentscope_hub.muse_glimmer import MuseGlimmerChatModel, MuseGlimmerCredential


class MuseRequestTest(unittest.IsolatedAsyncioTestCase):
    async def test_effort_sets_reasoning_strength(self):
        credential = MuseGlimmerCredential()
        model = MuseGlimmerChatModel(
            credential=credential,
            model="muse-glimmer",
            parameters=MuseGlimmerChatModel.Parameters(effort="high"),
        )
        seen: dict = {}

        async def create(**kwargs):
            seen.update(kwargs)
            raise RuntimeError("stop")

        model.client.chat.completions.create = create
        message = Msg(name="user", role="user", content=[TextBlock(text="hi")])
        with self.assertRaisesRegex(RuntimeError, "stop"):
            await model._call_api("muse-glimmer", [message])
        self.assertEqual(seen["extra_body"]["chat_template_kwargs"]["reasoning_strength"], "high")
        self.assertNotIn("temperature", seen)
        self.assertNotIn("reasoning_effort", seen)
        names = [card.name for card in MuseGlimmerChatModel.list_models()]
        self.assertEqual(names, ["muse-glimmer"])

    async def test_empty_effort_uses_low_and_max_uses_xhigh(self):
        credential = MuseGlimmerCredential()

        async def call(effort: str) -> str:
            model = MuseGlimmerChatModel(
                credential=credential,
                model="muse-glimmer",
                parameters=MuseGlimmerChatModel.Parameters(effort=effort),
            )
            seen: dict = {}

            async def create(**kwargs):
                seen.update(kwargs)
                raise RuntimeError("stop")

            model.client.chat.completions.create = create
            message = Msg(name="user", role="user", content=[TextBlock(text="hi")])
            with self.assertRaisesRegex(RuntimeError, "stop"):
                await model._call_api("muse-glimmer", [message])
            return seen["extra_body"]["chat_template_kwargs"]["reasoning_strength"]

        self.assertEqual(await call(""), "low")
        self.assertEqual(await call("max"), "xhigh")
