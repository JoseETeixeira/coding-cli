"""Tests for Scripts/check_rule_budget.py."""
from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("check_rule_budget", ROOT / "Scripts" / "check_rule_budget.py")
budget = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(budget)


def _tree(tmp_path: Path, entry: str = "# Entry\n") -> Path:
    (tmp_path / "agents").mkdir()
    (tmp_path / "instructions").mkdir()
    (tmp_path / "skills" / "generic-entry").mkdir(parents=True)
    (tmp_path / "AGENTS.md").write_text("# Rules\n", encoding="utf-8")
    (tmp_path / "agents" / "a.agent.md").write_text("one\ntwo\n", encoding="utf-8")
    (tmp_path / "agents" / "notes.md").write_text("x\n" * 500, encoding="utf-8")
    (tmp_path / "instructions" / "host-entry.md").write_text("x\n", encoding="utf-8")
    (tmp_path / "instructions" / "long.instructions.md").write_text("x\n" * 500, encoding="utf-8")
    (tmp_path / "skills" / "generic-entry" / "SKILL.md").write_text(entry, encoding="utf-8")
    return tmp_path


def test_lists_only_always_loaded_files(tmp_path, capsys):
    root = _tree(tmp_path)
    assert budget.main(["--root", str(root)]) == 0
    out = capsys.readouterr().out
    assert "agents/a.agent.md" in out and "2 lines" in out
    assert "instructions/host-entry.md" in out
    assert "notes.md" not in out and "long.instructions.md" not in out
    assert "PASS: 4 always-loaded files" in out


def test_exits_1_over_the_line_budget(tmp_path, capsys):
    root = _tree(tmp_path)
    (root / "CLAUDE.md").write_text("x\n" * 201, encoding="utf-8")
    assert budget.main(["--root", str(root)]) == 1
    out = capsys.readouterr().out
    assert "CLAUDE.md" in out and "201 lines > 200" in out and "FAIL: 1 of 5" in out


def test_entry_skill_has_a_smaller_byte_budget(tmp_path, capsys):
    root = _tree(tmp_path, entry="x" * (9 * 1024 + 1))
    (root / "AGENTS.md").write_text("y" * (9 * 1024 + 1), encoding="utf-8")
    assert budget.main(["--root", str(root)]) == 1
    rows = {row["path"]: row for row in budget.measure(root)}
    assert rows["skills/generic-entry/SKILL.md"]["problems"] == ["9217 bytes > 9216"]
    assert rows["AGENTS.md"]["problems"] == []


def test_empty_root_fails(tmp_path):
    assert budget.main(["--root", str(tmp_path)]) == 1


def test_this_checkout_is_within_budget():
    rows = budget.measure(ROOT)
    assert any(row["path"] == "skills/generic-entry/SKILL.md" for row in rows)
    assert [row for row in rows if row["problems"]] == []
