"""The hub connector broker (owner request, 2026-12-10; ADR 0025).

The hub owns one catalog of connectors (MCP servers) for all accounts and
providers, and serves it to each CLI:

- Claude Code and Codex hub workers get the catalog at each launch:
  ``--mcp-config`` JSON (``claude_args``) and ``-c`` flags (``codex_args``),
  next to the unchanged ``agentscope`` bridge entry.
- Grok and Antigravity have no launch flag for MCP servers. ``sync`` writes
  the catalog into their user configs (``python -m agentscope_hub.sync`` does
  this). For terminal use, ``sync`` also writes the Claude Code and Codex
  user configs when the owner asks for it.
- The secrets that connectors need (for example ``POLYFORK_KEY``) are in
  0600 files below ``STORE/secrets``. ``launch_env`` puts them into the
  environment of each CLI process, never into argv or a config file.
- A connector with an interactive OAuth sign-in (``login``) cannot get a
  token from the broker. Each CLI keeps its own OAuth token, and all
  accounts of that CLI share it (``~/.claude`` and ``~/.codex`` are shared).
  ``describe`` shows the sign-in state and the command for each provider.

One change reaches every account and provider: ``put`` and ``remove`` edit
``STORE/catalog.json`` (owner changes over the built-in list in
``connectors.builtin``). The hub reads the files at each launch, so a change
needs no restart. The routes below ``/hub-api/connectors`` and the command
``python3 agentscope_hub/connectors.py`` are the two ways to make a change.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Iterable, Mapping

from agentscope_hub import connectors
from agentscope_hub.connectors import Connector

try:  # the routes need FastAPI; the command line does not
    from fastapi import Request
except ImportError:  # pragma: no cover
    Request = None  # type: ignore[assignment,misc]

STORE = Path(os.environ.get("AGENTSCOPE_CONNECTORS", "~/.config/agentscope-hub/connectors")).expanduser()
# The broker never sets these: they choose the login of a CLI or the hub session.
PROTECTED = re.compile(r"^(CLAUDE_CODE_OAUTH_TOKEN|ANTHROPIC_API_KEY|ANTHROPIC_AUTH_TOKEN|CODEX_API_KEY|"
                       r"CODEX_HOME|GROK_HOME|AGY_CONFIG_DIR|HOME|PATH|PYTHONPATH|AGENTSCOPE_.*|LD_.*)$")
LOGIN_COMMAND = {"claude": "claude mcp login {name}", "codex": "codex mcp login {name}",
                 "grok": "grok mcp login {name}"}


def _read(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _write(path: Path, data: Any) -> None:
    STORE.mkdir(parents=True, exist_ok=True, mode=0o700)
    temp = path.with_name(path.name + ".next")
    with open(temp, "w", encoding="utf-8", opener=lambda p, flags: os.open(p, flags, 0o600)) as file:
        json.dump(data, file, indent=1, sort_keys=True)
        file.write("\n")
    temp.replace(path)


# ------------------------------------------------------------------- catalog

def changes() -> dict:
    data = _read(STORE / "catalog.json", {})
    return {"set": dict(data.get("set") or {}), "removed": list(data.get("removed") or [])}


def catalog(root: Path = connectors.CODING_CLI, home: Path | None = None) -> list[Connector]:
    """The built-in list with the owner changes. A bad entry in the store is
    left out, so one mistake cannot stop every CLI launch."""
    items = {c.name: c for c in connectors.builtin(root, home)}
    data = changes()
    for name in data["removed"]:
        items.pop(name, None)
    for name, fields in data["set"].items():
        base = items[name].to_dict() if name in items else {}
        try:
            items[name] = connectors.from_dict({**base, **fields, "name": name})
        except (TypeError, ValueError):
            continue
    return list(items.values())


def put(name: str, fields: Mapping[str, Any]) -> Connector:
    """Add or change a connector for all accounts and providers. ``fields``
    are Connector fields; for a built-in connector they change only those fields."""
    if not isinstance(fields, Mapping):
        raise ValueError("fields must be an object")
    data = changes()
    base = {c.name: c for c in connectors.builtin()}.get(name)
    merged = {**data["set"].get(name, {}), **fields}
    result = connectors.from_dict({**(base.to_dict() if base else {}), **merged, "name": name})
    data["set"][name] = {k: v for k, v in merged.items() if k != "name"}
    data["removed"] = [n for n in data["removed"] if n != name]
    _write(STORE / "catalog.json", data)
    return result


def remove(name: str) -> None:
    data = changes()
    if name not in data["set"] and name not in {c.name for c in connectors.builtin()}:
        raise KeyError(name)
    data["set"].pop(name, None)
    if name in {c.name for c in connectors.builtin()} and name not in data["removed"]:
        data["removed"].append(name)
    _write(STORE / "catalog.json", data)


# ------------------------------------------------------------------- secrets

def set_secret(variable: str, value: str) -> None:
    """Store a variable that connectors need. An empty value deletes it."""
    if not re.fullmatch(r"[A-Z_][A-Z0-9_]*", variable) or PROTECTED.match(variable):
        raise ValueError(f"{variable!r} is not a connector secret name")
    folder = STORE / "secrets"
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(folder, 0o700)
    path = folder / variable
    if not value:
        path.unlink(missing_ok=True)
        return
    temp = path.with_name(variable + ".next")
    with open(temp, "w", encoding="utf-8", opener=lambda p, flags: os.open(p, flags, 0o600)) as file:
        file.write(value)
    temp.replace(path)


def secret_names() -> list[str]:
    folder = STORE / "secrets"
    if not folder.is_dir():
        return []
    return sorted(p.name for p in folder.iterdir()
                  if p.is_file() and re.fullmatch(r"[A-Z_][A-Z0-9_]*", p.name) and not PROTECTED.match(p.name))


def launch_env(env: Mapping[str, str]) -> dict[str, str]:
    """``env`` with the stored secrets. A stored secret wins over the hub environment."""
    out = dict(env)
    for name in secret_names():
        try:
            value = (STORE / "secrets" / name).read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if value:
            out[name] = value
    return out


# -------------------------------------------------------------------- launch

def _available(c: Connector) -> bool:
    return not c.command or not os.path.isabs(c.command) or os.path.exists(c.command)


def launch(provider: str, env: Mapping[str, str] | None = None) -> list[Connector]:
    """The catalog connectors that one launch of ``provider`` gets: the
    command exists and each secret has a value. A connector that is left out
    keeps the entry of the user config, if it has one."""
    env = launch_env(os.environ if env is None else env)
    return [c for c in catalog() if provider in c.providers and _available(c)
            and all(env.get(v) for v in c.secrets)]


def claude_args(socket: str | Path, env: Mapping[str, str] | None = None) -> list[str]:
    """``--mcp-config`` for a Claude Code worker: first the bridge (the same
    document as before the broker), then the catalog."""
    args = ["--mcp-config", json.dumps(connectors.mcp_config([connectors.bridge(socket)]))]
    items = launch("claude", env)
    if items:
        args.append(json.dumps(connectors.mcp_config(items)))
    return args


def codex_args(socket: str | Path, env: Mapping[str, str] | None = None) -> list[str]:
    """``-c`` flags for a Codex worker: first the bridge, then the catalog."""
    flags = connectors.codex_flags(connectors.bridge(socket))
    for c in launch("codex", env):
        flags += connectors.codex_flags(c)
    return flags


# ---------------------------------------------------------------------- sync

def sync(provider: str, path: Path | None = None, *, write: bool = False, replace: Iterable[str] = (),
         available_only: bool = True) -> dict[str, list[str]]:
    """Write the catalog into the user config of ``provider``.

    The broker records each entry that it writes (``STORE/synced.json``). On
    the next sync it updates or removes such an entry when the catalog
    changed and the file still holds what the broker wrote. An entry that
    someone else wrote or changed is kept and reported as ``differs``, except
    the names in ``replace``. Grok and Antigravity also get the bridge.
    """
    path = path or connectors.config_path(provider)
    items = [c for c in catalog() if provider in c.providers]
    if provider in ("grok", "agy"):
        items.append(connectors.bridge())
    skipped = [c.name for c in items if available_only and not _available(c)]
    wanted = connectors.servers(provider, [c for c in items if c.name not in skipped])
    state = _read(STORE / "synced.json", {})
    record = dict(state.get(str(path)) or {})
    current = _current(path)
    owned = {n for n, e in record.items() if n in current and connectors.same(current[n], e)}
    gone = sorted(n for n in owned if n not in {c.name for c in items})
    report = connectors.merge(provider, wanted, path, write=write, replace=set(replace) | owned)
    if gone:
        report["removed"] = gone
        if write:
            _remove(path, gone)
    report["skipped"] = skipped
    if write:
        for name in report["added"] + report["updated"] + report["same"]:
            record[name] = wanted[name]
        for name in gone:
            record.pop(name, None)
        state[str(path)] = record
        _write(STORE / "synced.json", state)
    return report


def _current(path: Path) -> dict:
    if not path.exists():
        return {}
    text = path.read_text(encoding="utf-8")
    if path.suffix == ".json":
        return (json.loads(text) if text.strip() else {}).get("mcpServers") or {}
    import tomllib
    return tomllib.loads(text).get("mcp_servers") or {}


def _remove(path: Path, names: list[str]) -> None:
    text = path.read_text(encoding="utf-8")
    if path.suffix == ".json":
        data = json.loads(text)
        for name in names:
            data.get("mcpServers", {}).pop(name, None)
        updated = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    else:
        updated = connectors._drop_toml_tables(text, names)
    connectors._write_text(path, updated)


# ------------------------------------------------------------------ describe

def sign_in_state(home: Path | None = None) -> dict[str, dict[str, str]]:
    """The OAuth state of each ``login`` connector. Only the Claude Code store
    is readable (names only); the other CLIs keep tokens in their own stores."""
    home = Path.home() if home is None else Path(home)
    claude = _read(home / ".claude/.credentials.json", {}).get("mcpOAuth") or {}
    signed = {str(key).split("|", 1)[0] for key in claude}
    out: dict[str, dict[str, str]] = {}
    for c in catalog():
        if not c.login:
            continue
        row = {}
        for provider in c.providers:
            if provider == "claude":
                row[provider] = "signed in" if c.name in signed else "sign-in needed"
            else:
                row[provider] = "unknown (the CLI keeps the token)"
        out[c.name] = row
    return out


def describe() -> dict:
    """The catalog for the web UI and the command line. It holds no secret value."""
    env = launch_env(os.environ)
    signs = sign_in_state()
    rows = []
    for c in catalog():
        row = c.to_dict()
        row["secrets_set"] = {v: bool(env.get(v)) for v in c.secrets}
        row["available"] = _available(c)
        if c.login:
            row["sign_in"] = {p: {"state": s, "command": LOGIN_COMMAND.get(p, "/mcp in the CLI").format(name=c.name)}
                              for p, s in signs.get(c.name, {}).items()}
        rows.append(row)
    return {"store": str(STORE), "connectors": rows, "secrets": secret_names(),
            "changed": sorted(changes()["set"]), "removed": changes()["removed"]}


def add_routes(root) -> None:
    """``/hub-api/connectors``: read the catalog, render it, change it.
    Secrets have no route: the owner stores them with ``connectors.py secret``."""
    from fastapi import HTTPException

    base = "/hub-api/connectors"

    @root.get(base)
    async def connectors_list() -> dict:
        return describe()

    @root.get(base + "/render/{provider}")
    async def connectors_render(provider: str) -> dict:
        if provider not in (*connectors.PROVIDERS, "vscode"):
            raise HTTPException(404, f"no provider {provider!r}")
        return connectors.servers(provider, catalog())

    @root.put(base + "/{name}")
    async def connectors_put(name: str, request: Request) -> dict:
        try:
            return put(name, await request.json()).to_dict()
        except (TypeError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from None

    @root.delete(base + "/{name}")
    async def connectors_delete(name: str) -> dict:
        try:
            remove(name)
        except KeyError:
            raise HTTPException(404, f"no connector {name!r}") from None
        return describe()
