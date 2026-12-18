"""The knowledge index uses the local BGE model.

The model is ``BAAI/bge-small-en-v1.5`` and a vector has 384 values. That
space is not the OpenAI space and it is not the xAI space. ``prepare_space``
selects the local space and does not call a remote API.

Owner decision Q2 (2026-12-10): the Qdrant knowledge index and BGE are
retired; the event log keeps the knowledge sources as ``kb_doc`` events. The
index data stays archived, and ``AGENTSCOPE_HUB_KNOWLEDGE_QDRANT=1`` turns it
on again. The model cache moved out of the ReMe folder to
``~/.local/share/agentscope/models``.

``probe_live`` is the earlier xAI probe at 1536 values. Only tests use it.
"""
from __future__ import annotations

import hashlib
import json
import urllib.error
import urllib.request
from pathlib import Path

XAI_MODEL = "v1"
XAI_URL = "https://api.x.ai/v1/embeddings"
DIMENSIONS = 1536
OPENAI_MODEL = "text-embedding-3-small"
OPENAI_SPACE = "openai-text-embedding-3-small-1536"
XAI_SPACE = "xai-v1-1536"
LOCAL_MODEL = "BAAI/bge-small-en-v1.5"
LOCAL_DIMENSIONS = 384
LOCAL_SPACE = "local-bge-small-en-v1.5-384"
LOCAL_CACHE = Path.home() / ".local/share/agentscope/models"
SPACE_NAME = "embedding-space.json"
_KNOWN_SPACES = (LOCAL_SPACE, OPENAI_SPACE, XAI_SPACE)


def content_token(data: bytes, space: str) -> str:
    """Hash uploaded bytes. The OpenAI space keeps the historical hash."""
    if space == OPENAI_SPACE:
        return hashlib.sha256(data).hexdigest()
    return hashlib.sha256(space.encode() + b"\0" + data).hexdigest()


def read_space(directory: Path) -> str:
    try:
        data = json.loads((directory / SPACE_NAME).read_text())
    except (OSError, ValueError):
        return LOCAL_SPACE
    space = data.get("id")
    return space if space in _KNOWN_SPACES else LOCAL_SPACE


def write_space(directory: Path) -> None:
    path = directory / SPACE_NAME
    path.write_text(json.dumps({
        "id": LOCAL_SPACE, "model": LOCAL_MODEL, "dimensions": LOCAL_DIMENSIONS,
    }) + "\n")


def interpret(status: int, body: object, dimensions: int = DIMENSIONS) -> tuple[bool, str]:
    if status != 200 or not isinstance(body, dict):
        return False, f"HTTP {status}"
    try:
        vector = body["data"][0]["embedding"]
    except (KeyError, IndexError, TypeError):
        return False, "no vector"
    if not isinstance(vector, list) or len(vector) != dimensions:
        length = len(vector) if isinstance(vector, list) else 0
        return False, f"length {length}"
    return True, "ok"


def probe_live(token: str | None, post=None) -> tuple[bool, str]:
    if not token:
        return False, "no xAI credential"
    payload = {"model": XAI_MODEL, "input": ["size probe"], "dimensions": DIMENSIONS, "encoding_format": "float"}
    sender = post or _post
    try:
        status, body = sender(XAI_URL, payload, token)
    except OSError as exc:
        return False, exc.__class__.__name__
    return interpret(status, body)


def prepare_space(directory: Path, *, dry_run: bool) -> str:
    """Select the local space. A dry run does not write the marker."""
    marker = directory / SPACE_NAME
    if marker.is_file() and read_space(directory) == LOCAL_SPACE:
        return LOCAL_SPACE
    if not dry_run:
        write_space(directory)
        print("knowledge embeddings use local BGE at 384 dimensions", flush=True)
    return LOCAL_SPACE


def _post(url: str, payload: dict, token: str) -> tuple[int, object]:
    request = urllib.request.Request(
        url, data=json.dumps(payload).encode(), method="POST",
        headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, json.loads(response.read().decode())
    except urllib.error.HTTPError as exc:
        try:
            body = json.loads(exc.read().decode())
        except (OSError, ValueError):
            body = {}
        return exc.code, body
