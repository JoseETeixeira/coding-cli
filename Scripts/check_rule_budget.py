"""List the always-loaded rule files with lines and bytes. Exit 1 over budget.

The budget comes from instructions/rule-authoring.instructions.md (owner
request, 2026-12-03): an always-loaded file has 200 lines or fewer and
16 KB or fewer. skills/generic-entry/SKILL.md has 9 KB or fewer, because
every task loads it.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MAX_LINES = 200
MAX_BYTES = 16 * 1024
BYTE_LIMITS = {"skills/generic-entry/SKILL.md": 9 * 1024}
PATTERNS = ("AGENTS.md", "CLAUDE.md", "agents/*.agent.md",
            "skills/generic-entry/SKILL.md", "instructions/*-entry.md")


def always_loaded(root: Path) -> list[Path]:
    """The always-loaded files under ``root`` that exist, in a stable order."""
    found: dict[Path, None] = {}
    for pattern in PATTERNS:
        for path in sorted(root.glob(pattern)):
            if path.is_file():
                found[path] = None
    return list(found)


def measure(root: Path) -> list[dict]:
    """One row per file: path, lines, bytes, limits and a list of problems."""
    rows = []
    for path in always_loaded(root):
        data = path.read_bytes()
        name = path.relative_to(root).as_posix()
        lines = len(data.splitlines())
        max_bytes = BYTE_LIMITS.get(name, MAX_BYTES)
        problems = []
        if lines > MAX_LINES:
            problems.append(f"{lines} lines > {MAX_LINES}")
        if len(data) > max_bytes:
            problems.append(f"{len(data)} bytes > {max_bytes}")
        rows.append({"path": name, "lines": lines, "bytes": len(data),
                     "max_lines": MAX_LINES, "max_bytes": max_bytes, "problems": problems})
    return rows


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=ROOT, help="coding-cli checkout to examine")
    args = parser.parse_args(argv)
    rows = measure(args.root.resolve())
    if not rows:
        print(f"FAIL: no always-loaded files under {args.root}")
        return 1
    width = max(len(row["path"]) for row in rows)
    for row in rows:
        state = "OVER " + "; ".join(row["problems"]) if row["problems"] else "ok"
        print(f"{row['path']:<{width}}  {row['lines']:>4} lines  {row['bytes']:>6} bytes  {state}")
    over = [row for row in rows if row["problems"]]
    if over:
        print(f"FAIL: {len(over)} of {len(rows)} files over budget. "
              "Move procedure text into a reference file (instructions/rule-authoring.instructions.md).")
        return 1
    print(f"PASS: {len(rows)} always-loaded files within budget.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
