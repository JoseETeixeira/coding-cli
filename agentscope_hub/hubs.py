"""Hubs that show coding-cli in the AgentScope web UI.

- ``CodingCliSkillHub`` (``coding-cli``): the generic-entry skill.
  The workflow renderer reads other skill bodies from the checkout on demand.
- ``LocalMCPHub`` (``local``): the MCP servers that the CLI workers already
  have (event log, gpt-image-2, REA, agents), from the hub connector broker
  (``connector_broker.catalog``, ``hub=True``). The CLIs load them natively,
  so do not add them to a workspace of a CLI agent: the bridge would show
  the CLI each tool twice.
"""
from __future__ import annotations

import asyncio
import io
import re
import tarfile
from pathlib import Path
from typing import AsyncIterator

from agentscope.app.hub import MCPHubBase, SkillHubBase
from agentscope.app.hub._mcp._card import MCPCard, MCPHubPage
from agentscope.app.hub._skill._base import SkillArchive
from agentscope.app.hub._skill._card import SkillCard, SkillHubPage
from agentscope.mcp import HttpMCPConfig, StdioMCPConfig

from agentscope_hub import connector_broker, connectors
from agentscope_hub.workflow_skills import ENTRYPOINT

CODING_CLI = Path(__file__).resolve().parent.parent
HOME = Path.home()


def _front_matter(text: str) -> dict:
    match = re.match(r"^---\n(.*?)\n---", text, re.S)
    meta = {}
    for line in (match.group(1).splitlines() if match else []):
        if ":" in line and not line.startswith((" ", "\t", "-")):
            key, value = line.split(":", 1)
            meta[key.strip()] = value.strip().strip("'\"")
    return meta


def _page(cards: list, q: str | None, cursor: str | None, limit: int) -> tuple[list, str | None]:
    if q:
        words = q.lower().split()
        cards = [c for c in cards if all(w in f"{c.name} {c.description}".lower() for w in words)]
    start = int(cursor or 0)
    end = start + max(1, limit)
    return cards[start:end], (str(end) if end < len(cards) else None)


class CodingCliSkillHub(SkillHubBase):
    def __init__(self, root: Path = CODING_CLI / "skills") -> None:
        super().__init__("coding-cli", "coding-cli skills",
                         "Start with generic-entry. Use WorkflowSkills for the current workflow.")
        self.root = root

    def _cards(self, with_markdown: bool = False) -> list[SkillCard]:
        cards = []
        for skill in (self.root / ENTRYPOINT / "SKILL.md",):
            if not skill.is_file():
                continue
            text = skill.read_text(encoding="utf-8", errors="replace")
            meta = _front_matter(text)
            cards.append(SkillCard(
                hub_id=self.hub_id, id=skill.parent.name, name=meta.get("name") or skill.parent.name,
                description=meta.get("description") or "", tags=["coding-cli"], author="coding-cli",
                updated_at=skill.stat().st_mtime, url=str(skill.parent),
                markdown=text if with_markdown else None))
        return cards

    async def list_skills(self, user_id: str, q: str | None = None, cursor: str | None = None,
                          limit: int = 20) -> SkillHubPage:
        cards, next_cursor = _page(self._cards(), q, cursor, limit)
        return SkillHubPage(cards=cards, next_cursor=next_cursor)

    async def get_skill(self, user_id: str, card_id: str) -> SkillCard:
        for card in self._cards(with_markdown=True):
            if card.id == card_id:
                return card
        raise KeyError(card_id)

    async def download(self, user_id: str, card_id: str, version: str | None = None) -> SkillArchive:
        if card_id != ENTRYPOINT:
            raise KeyError(card_id)
        folder = self.root / card_id
        if not (folder / "SKILL.md").is_file() or folder.resolve().parent != self.root.resolve():
            raise KeyError(card_id)

        def pack() -> bytes:
            buffer = io.BytesIO()
            with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
                tar.add(folder, arcname=card_id,
                        filter=lambda info: None if "__pycache__" in info.name else info)
            return buffer.getvalue()

        data = await asyncio.to_thread(pack)

        async def stream() -> AsyncIterator[bytes]:
            for start in range(0, len(data), 1 << 20):
                yield data[start:start + (1 << 20)]

        return SkillArchive(format="tar.gz", stream=stream())


def _hub_config(c: connectors.Connector) -> HttpMCPConfig | StdioMCPConfig:
    if c.hub_url or c.url:
        return HttpMCPConfig(url=c.hub_url or c.url)
    env = c.env_for("agentscope")
    return StdioMCPConfig(command=c.command, args=list(c.args), **({"env": env} if env else {}))


LOCAL_MCPS = [(c.name, c.title, c.description, _hub_config(c), not (c.hub_url or c.url))
              for c in connector_broker.catalog(CODING_CLI, HOME) if c.hub]
# AgentScope requires is_stateful=True for every stdio server.
NATIVE_MCP_NAMES = {name for name, *_ in LOCAL_MCPS}


class LocalMCPHub(MCPHubBase):
    def __init__(self) -> None:
        super().__init__("local", "Local MCP servers",
                         "The MCP servers that the Claude Code and Codex workers already load.")

    def _cards(self) -> list[MCPCard]:
        return [MCPCard(hub_id=self.hub_id, id=name, name=name, display_name=title, description=text,
                        tags=["local", "coding-cli"], author="coding-cli", is_stateful=stateful,
                        auth="none", inputs_schema={"type": "object", "properties": {}},
                        config_template=config, readme=text)
                for name, title, text, config, stateful in LOCAL_MCPS]

    async def list_mcps(self, user_id: str, q: str | None = None, cursor: str | None = None,
                        limit: int = 20) -> MCPHubPage:
        cards, next_cursor = _page(self._cards(), q, cursor, limit)
        return MCPHubPage(cards=cards, next_cursor=next_cursor)

    async def get_mcp(self, user_id: str, card_id: str) -> MCPCard:
        for card in self._cards():
            if card.id == card_id:
                return card
        raise KeyError(card_id)
