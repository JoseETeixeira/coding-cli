"""Fixtures of the capture-source tests: a private copy of the fixture files and small DB helpers."""
from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest

FIXTURES = Path(__file__).resolve().parent / "fixtures"


@pytest.fixture
def fx(tmp_path) -> Path:
    """A copy of ``fixtures/`` in ``tmp_path``; ``FIXTURE_ROOT`` in the files becomes the copy path."""
    root = tmp_path / "fx"
    shutil.copytree(FIXTURES, root)
    # copytree keeps the old mtime of the checkout; a fixture older than STALE_SECONDS reads as a complete file.
    for path in root.rglob("*"):
        if path.is_file():
            os.utime(path, None)
    for path in root.rglob("*.jsonl"):
        text = path.read_text(encoding="utf-8")
        if "FIXTURE_ROOT" in text:
            path.write_text(text.replace("FIXTURE_ROOT", str(root)), encoding="utf-8")
    return root


@pytest.fixture
def no_map():
    from eventlog.sources._common import NoHubMap
    return NoHubMap()
