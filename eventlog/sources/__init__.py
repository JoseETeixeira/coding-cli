"""Capture sources of the event log (lane L2, design items d, f and i).

``sources(writer)`` returns the source objects that ``eventlog.service`` polls and ``eventlog.backfill`` runs.
Each has ``name``, ``interval`` (seconds), ``poll() -> dict`` (one pass from its watermark) and
``backfill(progress=None) -> dict``. Contract: the ``eventlog.service`` docstring.

=============  =========================================================  ==========================================
name           reads                                                      module
=============  =========================================================  ==========================================
claude         ``~/.claude/projects/**/*.jsonl`` (also ``subagents/``)    ``claude``
codex          ``~/.codex/sessions/**/rollout-*.jsonl``, archived         ``codex``
grok           ``~/.grok/sessions/*/*/chat_history.jsonl``                ``grok``
agy            ``~/.gemini/antigravity-cli/conversations/*.db``           ``agy``
hub            hub DB ``messages`` and ``sessions`` (tasks)               ``hub``
kb             hub knowledge sources (``game``, ``engine``)               ``kb``
=============  =========================================================  ==========================================

``questions_spool`` is not a polled source: lane L3 registers ``questions_spool.listener`` on the hub
``QuestionBook``, and it posts ``question``/``answer`` events (spool on failure).

Environment: ``EVENTLOG_SOURCES`` = a comma list of the names to load (default: all);
``EVENTLOG_SOURCES_DISABLE`` = a comma list of names to leave out.
"""
from __future__ import annotations

import os

from eventlog.sources._common import HubMap

ALL = ("claude", "codex", "grok", "agy", "hub", "kb")


def _names(value: str | None) -> list[str]:
    return [n.strip() for n in (value or "").split(",") if n.strip()]


def selected(names: list[str] | None = None) -> list[str]:
    wanted = names or _names(os.environ.get("EVENTLOG_SOURCES")) or list(ALL)
    unknown = sorted(set(wanted) - set(ALL))
    if unknown:
        raise ValueError(f"unknown source(s): {', '.join(unknown)}; known: {', '.join(ALL)}")
    off = set(_names(os.environ.get("EVENTLOG_SOURCES_DISABLE")))
    return [n for n in ALL if n in wanted and n not in off]


def build(name: str, writer, hub_map: HubMap | None = None):
    if name == "claude":
        from eventlog.sources.claude import ClaudeSource
        return ClaudeSource(writer, hub_map)
    if name == "codex":
        from eventlog.sources.codex import CodexSource
        return CodexSource(writer, hub_map)
    if name == "grok":
        from eventlog.sources.grok import GrokSource
        return GrokSource(writer, hub_map)
    if name == "agy":
        from eventlog.sources.agy import AgySource
        return AgySource(writer, hub_map)
    if name == "hub":
        from eventlog.sources.hub import HubSource
        return HubSource(writer)
    if name == "kb":
        from eventlog.sources.kb import KbSource
        return KbSource(writer)
    raise ValueError(f"unknown source {name!r}")


def sources(writer, names: list[str] | None = None) -> list:
    """The capture sources for ``writer`` (an in-process ``eventlog.writer.Writer``)."""
    hub_map = HubMap()
    return [build(name, writer, hub_map) for name in selected(names)]
