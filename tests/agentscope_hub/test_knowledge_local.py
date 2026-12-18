"""Existing knowledge bases move to local BGE. A different vector size drops the collection."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

from agentscope_hub.embedding_route import LOCAL_DIMENSIONS, LOCAL_MODEL
from agentscope_hub.knowledge import LOCAL_TYPE, _delete_document, _upload_document, adopt_local


class _Store:
    def __init__(self) -> None:
        self.dropped: list[str] = []
        self.present = True

    async def has_collection(self, name: str) -> bool:
        return self.present and name not in self.dropped

    async def delete_collection(self, name: str) -> None:
        self.dropped.append(name)


class _Storage:
    def __init__(self, bases: list, credentials: list | None = None) -> None:
        self.bases = bases
        self.credentials = credentials or []
        self.saved: list = []

    async def list_credentials(self, _user: str):
        return self.credentials

    async def upsert_credential(self, _user: str, _credential) -> str:
        return "local-cred"

    async def list_knowledge_bases(self, _user: str):
        return self.bases

    async def upsert_knowledge_base(self, _user: str, record):
        self.saved.append(record)
        return record


def _base(name: str, *, model: str, dimensions: int, credential_id: str, collection: str):
    cfg = SimpleNamespace(type="openai_key_file_credential", model=model, dimensions=dimensions,
                          credential_id=credential_id)
    if model == LOCAL_MODEL:
        cfg.type = LOCAL_TYPE
    return SimpleNamespace(data=SimpleNamespace(
        name=name, collection_name=collection, embedding_model_config=cfg,
    ))


def test_adopt_drops_a_collection_of_another_size() -> None:
    store = _Store()
    record = _base("Hollow Covenant", model="text-embedding-3-small", dimensions=1536,
                   credential_id="old", collection="kb_game")
    storage = _Storage([record])

    adopted = asyncio.run(adopt_local(SimpleNamespace(_storage=storage, _vector_store=store)))

    assert adopted == ["Hollow Covenant"]
    assert store.dropped == ["kb_game"]
    assert storage.saved[0].data.embedding_model_config.model == LOCAL_MODEL
    assert storage.saved[0].data.embedding_model_config.dimensions == LOCAL_DIMENSIONS
    assert storage.saved[0].data.embedding_model_config.credential_id == "local-cred"


def test_a_locked_delete_is_retried() -> None:
    calls = {"n": 0}

    class Api:
        def __call__(self, method, path):
            calls["n"] += 1
            if calls["n"] < 3:
                raise RuntimeError("DELETE http://x: HTTP 500: database is locked")
            assert method == "DELETE"
            return {}

    _delete_document(Api(), "kb", "doc", sleep=lambda _delay: None)
    assert calls["n"] == 3


def test_a_locked_upload_is_retried() -> None:
    calls = {"n": 0}

    class Api:
        def upload(self, kb_id, doc):
            calls["n"] += 1
            if calls["n"] < 2:
                raise RuntimeError("POST http://x: HTTP 500: database is locked")
            return "doc-1"

    assert _upload_document(Api(), "kb", object(), sleep=lambda _delay: None) == "doc-1"
    assert calls["n"] == 2


def test_a_missing_document_counts_as_deleted() -> None:
    class Api:
        def __call__(self, method, path):
            raise RuntimeError("DELETE http://x: HTTP 404: missing")

    _delete_document(Api(), "kb", "doc", sleep=lambda _delay: None)


def test_adopt_keeps_a_local_collection() -> None:
    store = _Store()
    record = _base("HCdot", model=LOCAL_MODEL, dimensions=LOCAL_DIMENSIONS,
                   credential_id="local-cred", collection="kb_engine")
    storage = _Storage([record], credentials=[SimpleNamespace(id="local-cred", data={"type": LOCAL_TYPE})])

    adopted = asyncio.run(adopt_local(SimpleNamespace(_storage=storage, _vector_store=store)))

    assert adopted == []
    assert store.dropped == []
    assert storage.saved == []
