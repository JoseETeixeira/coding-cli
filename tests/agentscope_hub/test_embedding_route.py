"""The knowledge index selects local BGE (retired 2026-12-10, archived). The xAI probe stays at 1536 values."""
from __future__ import annotations

import hashlib
import json

from agentscope_hub.embedding_route import (
    DIMENSIONS,
    LOCAL_CACHE,
    LOCAL_DIMENSIONS,
    LOCAL_MODEL,
    LOCAL_SPACE,
    OPENAI_SPACE,
    SPACE_NAME,
    XAI_SPACE,
    content_token,
    interpret,
    prepare_space,
    read_space,
)


def test_the_openai_space_keeps_the_historical_hash() -> None:
    data = b"hello"
    assert content_token(data, OPENAI_SPACE) == hashlib.sha256(data).hexdigest()


def test_the_xai_space_changes_the_hash() -> None:
    data = b"hello"
    assert content_token(data, XAI_SPACE) != content_token(data, OPENAI_SPACE)


def test_the_local_space_changes_the_hash() -> None:
    data = b"hello"
    assert content_token(data, LOCAL_SPACE) != content_token(data, OPENAI_SPACE)


def test_interpret_accepts_only_the_openai_length() -> None:
    assert interpret(200, {"data": [{"embedding": [0.1] * DIMENSIONS}]})[0] is True
    ok, reason = interpret(200, {"data": [{"embedding": [0.1] * 1024}]})
    assert ok is False
    assert reason == "length 1024"
    assert interpret(404, {"error": "missing"})[0] is False


def test_prepare_space_selects_local_and_replaces_an_old_marker(tmp_path) -> None:
    (tmp_path / SPACE_NAME).write_text(json.dumps({"id": XAI_SPACE}) + "\n")
    assert prepare_space(tmp_path, dry_run=False) == LOCAL_SPACE
    saved = json.loads((tmp_path / SPACE_NAME).read_text())
    assert saved == {"id": LOCAL_SPACE, "model": LOCAL_MODEL, "dimensions": LOCAL_DIMENSIONS}
    assert read_space(tmp_path) == LOCAL_SPACE


def test_a_dry_run_does_not_write_the_marker(tmp_path) -> None:
    assert prepare_space(tmp_path, dry_run=True) == LOCAL_SPACE
    assert not (tmp_path / SPACE_NAME).exists()


def test_a_missing_marker_reads_as_local(tmp_path) -> None:
    assert read_space(tmp_path) == LOCAL_SPACE


def test_the_model_cache_is_outside_the_reme_folder() -> None:
    assert ".local/share/agentscope/models" in str(LOCAL_CACHE)
    assert "reme" not in LOCAL_CACHE.parts
