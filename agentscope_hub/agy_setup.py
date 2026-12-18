"""Install the session-aware Antigravity MCP bridge without changing native policy."""
from __future__ import annotations

import os
from pathlib import Path

from agentscope_hub import connectors


def install(config_dir: Path | None = None) -> bool:
    """Add the agentscope bridge from the connector core to ``mcp_config.json``."""
    config_dir = config_dir or Path(os.environ.get("AGY_CONFIG_DIR", "~/.gemini/config")).expanduser()
    return connectors.install_bridge("agy", config_dir / "mcp_config.json")


if __name__ == "__main__":
    print("Antigravity bridge installed." if install() else "Antigravity bridge already installed.")
