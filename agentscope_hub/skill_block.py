"""Replace the SDK's workspace skill list with one entrypoint pointer."""
import re

from agentscope_hub.workflow_skills import ENTRY_PATH

BLOCK = re.compile(r"<agent-skills>.*?</agent-skills>\n?", re.S)


TIME_NOTE = ("<owner-time-zone>The owner reads times in GMT-3 (America/Sao_Paulo, fixed offset -03:00). "
             "Write each time that you show to the owner in GMT-3 and name the zone, for example "
             "\"14:30 GMT-3\". Stored times, logs and machine-read JSON stay UTC or ISO.</owner-time-zone>\n")


def compact(system: str) -> str:
    """Keep the entrypoint path in CLI prompts, including resumed workspaces."""
    entry = f"<agent-skills>\nEntry skill: {ENTRY_PATH / 'SKILL.md'}\n</agent-skills>\n"
    system = BLOCK.sub(lambda _: entry, system)
    if "<owner-time-zone>" not in system:
        system = system.rstrip("\n") + "\n\n" + TIME_NOTE
    return system
