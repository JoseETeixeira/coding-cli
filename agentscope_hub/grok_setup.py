"""Install the session-aware Grok MCP bridge without changing native policy."""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
import tomllib

from agentscope_hub import connectors
from agentscope_hub.workflow_skills import ENTRYPOINT, read_manifest


def install(home: Path | None = None) -> bool:
    """Add the agentscope bridge from the connector core to ``config.toml``."""
    home = home or Path(os.environ.get("GROK_HOME", "~/.grok")).expanduser()
    return connectors.install_bridge("grok", home / "config.toml")


def install_workflow_policy(home: Path | None = None) -> bool:
    """Use the renderer for coding-cli skills in native Grok sessions."""
    home = home or Path(os.environ.get("GROK_HOME", "~/.grok")).expanduser()
    path = home / "config.toml"
    text = path.read_text() if path.exists() else ""
    config = tomllib.loads(text)
    names = {name for row in read_manifest().values() for name in row["skills"]}
    disabled = set(config.get("skills", {}).get("disabled", []))
    if names <= disabled and ENTRYPOINT not in disabled:
        return False
    assignment = "disabled = " + json.dumps(sorted((disabled | names) - {ENTRYPOINT}))
    section = re.search(r"^\[skills\][ \t]*(?:#.*)?$", text, re.M)
    if section is None:
        updated = text.rstrip() + "\n\n[skills]\n" + assignment + "\n"
    else:
        # Keep user paths, ignores and other settings in this section.
        rest = text[section.end():]
        next_section = re.search(r"^\[", rest, re.M)
        end = next_section.start() if next_section else len(rest)
        body = rest[:end]
        previous = re.search(r"^([ \t]*disabled[ \t]*=[ \t]*\[[^\]]*\])", body, re.M)
        if previous:
            body = body[:previous.start()] + assignment + body[previous.end():]
        else:
            body = "\n" + assignment + body
        updated = text[:section.end()] + body + rest[end:]
    changed = tomllib.loads(updated)
    expected = {**config, "skills": {**config.get("skills", {}), "disabled": sorted((disabled | names) - {ENTRYPOINT})}}
    if changed != expected:
        raise ValueError("The Grok workflow update would change another setting.")
    home.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name("config.toml.workflow-next")
    with open(temporary, "w", opener=lambda p, flags: os.open(p, flags, 0o600)) as file:
        file.write(updated)
    temporary.replace(path)
    return True


if __name__ == "__main__":
    print("Grok bridge installed." if install() else "Grok bridge already installed.")
