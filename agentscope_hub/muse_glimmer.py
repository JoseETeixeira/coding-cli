"""Local Muse Glimmer provider for the agents page.

The weights run on this machine through llama.cpp. The chat API is the
OpenAI-compatible server at ``http://127.0.0.1:8080/v1``. Empty effort
uses reasoning strength ``low``.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

from pydantic import ConfigDict, Field, SecretStr

from agentscope.credential import CredentialBase, CredentialFactory
from agentscope.model import OpenAIChatModel

CARDS = Path(__file__).resolve().parent / "models" / "muse_glimmer"
DEFAULT_URL = "http://127.0.0.1:8080/v1"


class MuseGlimmerCredential(CredentialBase):
    """The local Muse Glimmer server. The key is a local placeholder."""

    model_config = ConfigDict(title="Muse Glimmer")
    type: Literal["muse_glimmer_credential"] = "muse_glimmer_credential"
    base_url: str = Field(default=DEFAULT_URL, description="The local OpenAI-compatible server.")
    api_key: SecretStr = Field(default=SecretStr("local"), description="Sent as a bearer token. The local server does not check it.")
    organization: str | None = None

    @classmethod
    def get_chat_model_class(cls):
        return MuseGlimmerChatModel


class MuseGlimmerChatModel(OpenAIChatModel):
    """Muse Glimmer through the OpenAI chat API."""

    type: Literal["muse_glimmer"] = "muse_glimmer"

    class Parameters(OpenAIChatModel.Parameters):
        effort: Literal["", "low", "medium", "high", "xhigh", "max"] = Field(
            default="",
            title="Effort",
            description="Reasoning strength. Empty uses low.",
        )

    def __init__(self, *args, **kwargs) -> None:
        kwargs.setdefault("context_size", 32768)
        kwargs.setdefault("max_retries", 1)
        client_kwargs = dict(kwargs.get("client_kwargs") or {})
        client_kwargs.setdefault("timeout", 600)
        kwargs["client_kwargs"] = client_kwargs
        super().__init__(*args, **kwargs)

    @classmethod
    def list_models(cls, custom_yaml_dir: str | None = None) -> list:
        return super().list_models(custom_yaml_dir or str(CARDS))

    async def _call_api(self, model_name: str, messages, tools=None, tool_choice=None, **generate_kwargs: Any):
        strength = self.parameters.effort or "low"
        if strength == "max":
            strength = "xhigh"
        body = dict(self.extra_body or {})
        body["chat_template_kwargs"] = {"reasoning_strength": strength}
        self.extra_body = body
        return await super()._call_api(model_name, messages, tools, tool_choice, **generate_kwargs)


CREDENTIALS: list[type[CredentialBase]] = [MuseGlimmerCredential]
for _cls in CREDENTIALS:
    CredentialFactory.register_credential(_cls)
