"""List workflow choices or render one Markdown document from selected skills."""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENTRYPOINT = "generic-entry"
ENTRY_PATH = ROOT / "skills" / ENTRYPOINT
MANIFEST = ROOT / "skills" / "workflows.json"
FRONT_MATTER = re.compile(r"\A---\n(.*?)\n---(?:\n|\Z)", re.S)

GUIDANCE = f"""Start with `{ENTRY_PATH / "SKILL.md"}`. Call `WorkflowSkills` with the
workflow IDs for the task or current phase. The native `agents.workflow_skills`
MCP tool has the same inputs. Pass `catalog=true` to see which
skills belong to those workflows. Pass `skills` to render only the applicable
members. The tool returns a single Markdown document. Read linked references
only when needed. On a CLI with no WorkflowSkills tool, run
`python3 ~/coding-cli/agentscope_hub/workflow_skills.py` with the same
workflow IDs. Run it with no arguments to see the workflow choices."""


def _read_skill(name: str) -> tuple[Path, str, str]:
    path = ROOT / "skills" / name / "SKILL.md"
    source = path.read_text(encoding="utf-8")
    header = FRONT_MATTER.match(source)
    if header is None:
        raise ValueError(f"Missing front matter in {path}")
    description = re.search(r"^description:\s*(.+)$", header[1], re.M)
    return path, description[1].strip("'\"") if description else "", source[header.end():].strip()


def read_manifest() -> dict:
    """Read the catalog without reading any skill body."""
    return json.loads(MANIFEST.read_text(encoding="utf-8"))


def workflow_skills(
    workflows: list[str] | None = None,
    skills: list[str] | None = None,
    catalog: bool = False,
) -> str:
    """List workflow IDs, list selected workflow skills, or render selected skills as one Markdown document.

    Args:
        workflows: Workflow IDs to use for this phase. Omit to list the workflow IDs.
        skills: Optional skill names from the selected workflows. Omit to render all their skills.
        catalog: List skill names and descriptions within the selected workflows.
    """
    manifest = read_manifest()
    if not workflows:
        if skills:
            raise ValueError("Select one or more workflows before passing skill names.")
        return "\n".join(["# Workflow choices", "", *(
            f"- `{name}` — {row['description']}" for name, row in manifest.items()
        )])

    workflows = list(dict.fromkeys(workflows))
    unknown = sorted(set(workflows) - manifest.keys())
    if unknown:
        raise ValueError(f"Unknown workflow: {', '.join(unknown)}. Call the tool without arguments for choices.")
    allowed = list(dict.fromkeys(name for workflow in workflows for name in manifest[workflow]["skills"]))
    if skills:
        outside = sorted(set(skills) - set(allowed))
        if outside:
            raise ValueError(f"Skills outside the selected workflows: {', '.join(outside)}")
        allowed = [name for name in allowed if name in skills]

    sections = [f"# {'Skill catalog' if catalog else 'Workflow skills'}", "",
                f"Workflows: {', '.join(workflows)}."]
    for name in allowed:
        path, description, body = _read_skill(name)
        if catalog:
            sections.append(f"- `{name}` — {description}")
        else:
            sections += ["", f"## {name}", "", f"Source: [{path.name}]({path.as_uri()})",
                         "Resolve relative paths from the source file.", "", body]
    return "\n".join(sections)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workflows", nargs="*", metavar="WORKFLOW")
    parser.add_argument("--skill", action="append", dest="skills", metavar="SKILL")
    parser.add_argument("--catalog", action="store_true", help="Show descriptions instead of skill bodies")
    args = parser.parse_args()
    try:
        print(workflow_skills(args.workflows, args.skills, args.catalog))
    except ValueError as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
