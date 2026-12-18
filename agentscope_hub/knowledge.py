"""The knowledge bases of the coding-cli agents: one for the game, one for the engine.

    python -m agentscope_hub.knowledge sync [game] [engine] [--wait] [--retry-errors] [--dry-run]
    python -m agentscope_hub.knowledge status

``game``    Hollow Covenant (OpenMU-Godot): the owner rules, design documents,
            PRDs, ADRs, art, audio and performance notes, lore and quest text,
            and the Hollow Covenant references of the coding-cli skills.
``engine``  HCdot, the custom Godot 4.7.2 build: its notes, one document per
            HC-Patch feature (commits and diff), the class reference, the pins
            of the game and the engine notes of the game repository.

The service keeps the vectors in an on-disk Qdrant folder (``knowledge/``).
Embeddings use the local model ``BAAI/bge-small-en-v1.5`` at 384 dimensions.
The sync does not call OpenAI or xAI. A knowledge base that still has another
vector size is pointed at the local model when the hub starts, and its old
collection is dropped. The next sync builds the index again. The local
credential has no key and no chat model.

``sync`` uploads new and changed sources and deletes the documents whose source
is gone. The service runs it at start and then every
``AGENTSCOPE_HUB_KNOWLEDGE_REFRESH`` seconds (default 1800; 0 turns it off).
"""
from __future__ import annotations

import argparse
import asyncio
import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import textwrap
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator, Literal, Type

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from pydantic import ConfigDict, Field, SecretStr  # noqa: E402

from agentscope.credential import CredentialBase, CredentialFactory  # noqa: E402
from agentscope.embedding import EmbeddingModelBase  # noqa: E402
from agentscope.embedding._embedding_response import EmbeddingResponse  # noqa: E402
from agentscope.embedding._embedding_usage import EmbeddingUsage  # noqa: E402

from agentscope_hub import embedding_route  # noqa: E402
from agentscope_hub.cli_models import STATE_DIR  # noqa: E402

CODING_CLI = HERE.parent
OPENMU = Path(os.environ.get("OPENMU_GODOT", "~/Desktop/OpenMU-Godot")).expanduser()
HCDOT = Path(os.environ.get("HCDOT_REPO", "~/Projects/HCdot")).expanduser()
# Every HC commit sits on this tag (AGENTS.md, "Engine changes are commits in HCdot").
HCDOT_BASE = os.environ.get("HCDOT_BASE", "godot-4.7.2-stable")
DIR = STATE_DIR / "knowledge"
API = os.environ.get("AGENTSCOPE_HUB_API", "http://127.0.0.1:8765/api")
USER = os.environ.get("AGENTSCOPE_HUB_USER", "owner")
KEY_FILES = ("~/.config/secrets/openai.env", "~/.config/environment.d/10-openai.conf")
LOCAL_TYPE = "local_bge_credential"
EMBEDDING = {
    "model": embedding_route.LOCAL_MODEL,
    "dimensions": embedding_route.LOCAL_DIMENSIONS,
    "parameters": {},
}
CHUNKER = {"type": "approx_token", "parameters": {"chunk_size": 512, "overlap": 64}}
MAX_BYTES = 4 << 20
MAX_PART = 256 << 10
MAX_DIFF = 200 << 10
# A refresh retries failed documents only when there are few; more is a setup fault.
RETRY_LIMIT = 50
BUSY = ("pending", "parsing", "chunking", "indexing")
TYPES = {".md": "text/markdown", ".txt": "text/plain", ".json": "application/json", ".xml": "application/xml"}
SKIP = re.compile(r"(^|/)\.batman/|^client/godot/addons/|(^|/)_scratch")


# ---------------------------------------------------------------------------
# Credential
# ---------------------------------------------------------------------------
def read_key(path: str) -> str:
    for name in (path, *KEY_FILES):
        try:
            text = Path(name).expanduser().read_text()
        except OSError:
            continue
        match = re.search(r"^\s*(?:export\s+)?OPENAI_API_KEY\s*=\s*['\"]?([^'\"\s]+)", text, re.M)
        if match:
            return match.group(1)
    if os.environ.get("OPENAI_API_KEY"):
        return os.environ["OPENAI_API_KEY"]
    raise RuntimeError(f"OPENAI_API_KEY is not in the environment or in {', '.join((path, *KEY_FILES))}")


class OpenAIKeyFileCredential(CredentialBase):
    """OpenAI embeddings for the knowledge bases. The key stays in its file."""

    model_config = ConfigDict(title="OpenAI embeddings (key file)")
    type: Literal["openai_key_file_credential"] = "openai_key_file_credential"
    key_file: str = Field(default=KEY_FILES[0], description="A file with the line OPENAI_API_KEY=..., read at each use.")
    base_url: str | None = Field(default=None, description="An OpenAI-compatible endpoint.")

    @property
    def api_key(self) -> SecretStr:
        return SecretStr(read_key(self.key_file))

    @classmethod
    def get_chat_model_classes(cls) -> list:
        # Embeddings only: no agent turn may run on a per-token chat API.
        return []

    @classmethod
    def get_embedding_model_class(cls) -> Type:
        from agentscope.embedding import OpenAIEmbeddingModel
        return OpenAIEmbeddingModel


class LocalBgeEmbedding(EmbeddingModelBase):
    """Cached ONNX embeddings. CPU work stays off the service event loop."""

    def __init__(self, credential, model, dimensions, parameters=None, context_size=512, **_kwargs):
        super().__init__(
            credential=credential, model=model, dimensions=dimensions, parameters=parameters,
            context_size=context_size, batch_size=16, max_retries=0, retry_delay=0.0,
        )
        self._encoder = None
        self._lock = threading.Lock()

    async def _call_api(self, inputs, **kwargs):
        started = time.monotonic()
        vectors = await asyncio.to_thread(self._embed, list(inputs))
        if len(vectors) != len(inputs) or any(len(item) != self.dimensions for item in vectors):
            raise RuntimeError(f"local embedding length is not {self.dimensions}")
        return EmbeddingResponse(embeddings=vectors, usage=EmbeddingUsage(time=time.monotonic() - started))

    def _embed(self, texts: list[str]) -> list[list[float]]:
        # Same window mean as the ReMe local embedder. BGE stops at 512 tokens.
        import numpy as np
        from fastembed import TextEmbedding

        with self._lock:
            if self._encoder is None:
                self._encoder = TextEmbedding(
                    model_name=self.model, cache_dir=str(embedding_route.LOCAL_CACHE),
                    threads=4, providers=["CPUExecutionProvider"], local_files_only=True,
                )
            tokenizer = self._encoder.model.tokenizer
            tokenizer.no_truncation()
            windows, counts = [], []
            for text in texts:
                ids = tokenizer.encode(text, add_special_tokens=False).ids
                pieces = [tokenizer.decode(ids[i:i + 480]) for i in range(0, len(ids), 480)] or [""]
                windows.extend(pieces)
                counts.append(len(pieces))
            tokenizer.enable_truncation(max_length=512)
            vectors = list(self._encoder.embed(windows, batch_size=16))
            result, offset = [], 0
            for count in counts:
                vector = np.mean(vectors[offset:offset + count], axis=0)
                vector /= max(float(np.linalg.norm(vector)), 1e-12)
                result.append(vector.tolist())
                offset += count
            return result


class LocalBgeCredential(CredentialBase):
    """Local embeddings for the knowledge bases. No key and no chat model."""

    model_config = ConfigDict(title="Local BGE embeddings")
    type: Literal["local_bge_credential"] = LOCAL_TYPE

    @classmethod
    def get_chat_model_classes(cls) -> list:
        return []

    @classmethod
    def get_embedding_model_class(cls) -> Type:
        return LocalBgeEmbedding


CREDENTIALS: list[Type[CredentialBase]] = [OpenAIKeyFileCredential, LocalBgeCredential]
for _credential_cls in CREDENTIALS:
    CredentialFactory.register_credential(_credential_cls)


def _config_is_local(cfg: dict, credential_id: str) -> bool:
    return (
        cfg.get("type") == LOCAL_TYPE
        and cfg.get("model") == EMBEDDING["model"]
        and cfg.get("dimensions") == EMBEDDING["dimensions"]
        and cfg.get("credential_id") == credential_id
    )


async def _local_credential_id(storage) -> str:
    for record in await storage.list_credentials(USER):
        data = record.data if isinstance(record.data, dict) else {}
        if data.get("type") == LOCAL_TYPE:
            return record.id
    return await storage.upsert_credential(USER, LocalBgeCredential(name="Local BGE embeddings"))


async def adopt_local(manager) -> list[str]:
    """Point each knowledge base at local BGE. Drop a collection of another size.

    The public update API can change only the name and the description.
    The collection size is fixed at creation.
    """
    from agentscope.app.storage import EmbeddingModelConfig

    storage, vector_store = manager._storage, manager._vector_store
    credential_id = await _local_credential_id(storage)
    adopted: list[str] = []
    for record in await storage.list_knowledge_bases(USER):
        cfg = record.data.embedding_model_config
        if _config_is_local({
            "type": cfg.type, "model": cfg.model, "dimensions": cfg.dimensions,
            "credential_id": cfg.credential_id,
        }, credential_id):
            continue
        if cfg.dimensions != EMBEDDING["dimensions"] or cfg.model != EMBEDDING["model"]:
            name = record.data.collection_name
            if name and await vector_store.has_collection(name):
                await vector_store.delete_collection(name)
        record.data.embedding_model_config = EmbeddingModelConfig(
            type=LOCAL_TYPE, credential_id=credential_id, **EMBEDDING,
        )
        await storage.upsert_knowledge_base(USER, record)
        adopted.append(record.data.name)
        print(f"knowledge base {record.data.name} now uses local BGE at 384 dimensions", flush=True)
    return adopted


def app_kwargs(storage) -> dict:
    """The ``create_app`` arguments that turn the knowledge bases on."""
    from agentscope.app.rag.blob_store import LocalBlobStore
    from agentscope.app.rag.knowledge_base_manager import CollectionPerKbManager
    from agentscope.rag import ApproxTokenChunker, QdrantStore

    DIR.mkdir(parents=True, exist_ok=True)

    class _LocalKnowledgeManager(CollectionPerKbManager):
        # AsyncExitStack reads __aenter__ on the class, not on the instance.
        # The index worker starts after this enter. Adopt first, so it never
        # writes a 384-value vector into a 1536-value collection.
        async def __aenter__(self):
            entered = await super().__aenter__()
            await adopt_local(self)
            return entered

    return {
        "knowledge_base_manager": _LocalKnowledgeManager(
            storage=storage, vector_store=QdrantStore(path=str(DIR / "qdrant")),
        ),
        "knowledge_chunkers": [ApproxTokenChunker],
        "blob_store": LocalBlobStore(root_dir=str(DIR / "blobs")),
    }


# ---------------------------------------------------------------------------
# Sources
# ---------------------------------------------------------------------------
@dataclass
class Doc:
    name: str  # the document filename: <repository>/<path>
    data: bytes
    content_type: str


def parts(docs: Iterator[Doc]) -> Iterator[Doc]:
    """A large source goes in parts, cut at line ends. One part stays within 256 KB."""
    for doc in docs:
        if len(doc.data) <= MAX_PART:
            yield doc
            continue
        pieces, start = [], 0
        while start < len(doc.data):
            end = start + MAX_PART
            if end < len(doc.data):
                cut = doc.data.rfind(b"\n", start, end)
                end = cut + 1 if cut > start else end
            pieces.append(doc.data[start:end])
            start = end
        for i, piece in enumerate(pieces, 1):
            head = f"Part {i} of {len(pieces)} of {doc.name}\n\n".encode()
            yield Doc(f"{doc.name} [part {i} of {len(pieces)}]", head + piece, doc.content_type)


def git(repo: Path, *args: str, data: bytes | None = None) -> bytes:
    return subprocess.run(["git", "-C", str(repo), *args], input=data, capture_output=True, check=True).stdout


def tracked(repo: Path, *patterns: str) -> list[str]:
    return [p for p in git(repo, "ls-files", "-z", "--", *patterns).decode().split("\0") if p and not SKIP.search(p)]


def files(repo: Path, label: str, paths: list[str]) -> Iterator[Doc]:
    """The working-tree copies: what the agents read on disk."""
    for path in paths:
        try:
            data = (repo / path).read_bytes()
        except OSError:
            continue
        if data.strip() and len(data) <= MAX_BYTES:
            yield Doc(f"{label}/{path}", data, TYPES.get(Path(path).suffix.lower(), "text/plain"))


def blobs(repo: Path, ref: str, paths: list[str]) -> dict[str, bytes]:
    out = git(repo, "cat-file", "--batch", data="".join(f"{ref}:{p}\n" for p in paths).encode())
    found, pos = {}, 0
    for path in paths:
        end = out.index(b"\n", pos)
        header = out[pos:end].split()
        pos = end + 1
        if header[-1] == b"missing":
            continue
        size = int(header[2])
        found[path] = out[pos:pos + size]
        pos += size + 1
    return found


def skill_files(*names: str) -> list[str]:
    paths = [p for name in names for p in (CODING_CLI / "skills" / name).rglob("*.md")]
    paths += (CODING_CLI / "skills").glob("*/references/hcdot.md")
    return sorted({str(p.relative_to(CODING_CLI)) for p in paths})


LORE = ["content/config/authored-quests.json", "content/config/bestiary-lore.json", "content/config/npc-dialogues.json",
        "content/config/npc-speech.json", "content/config/changelog.json"]


def game_sources() -> Iterator[Doc]:
    yield from files(OPENMU, "OpenMU-Godot", tracked(OPENMU, "*.md", ":(glob)docs/*.txt") + LORE)
    yield from files(CODING_CLI, "coding-cli", skill_files("openmu-godot-development", "hcdot-fight-scenes"))


def engine_ref() -> str:
    # Other clones push too: follow GitHub, the only source of a shipped engine.
    subprocess.run(["git", "-C", str(HCDOT), "fetch", "--quiet", "origin", "master"], capture_output=True, timeout=120)
    for ref in ("origin/master", "master"):
        if subprocess.run(["git", "-C", str(HCDOT), "rev-parse", "--verify", "-q", ref], capture_output=True).returncode == 0:
            return ref
    raise RuntimeError(f"{HCDOT} has no master branch")


def engine_sources() -> Iterator[Doc]:
    pins = json.loads((OPENMU / "client/godot/tools/hcdot.json").read_text())
    base, ref = HCDOT_BASE, engine_ref()
    head = git(HCDOT, "rev-parse", "--short=10", ref).decode().strip()
    try:
        pinned: set[str] | None = set(git(HCDOT, "rev-list", f"{base}..{pins['master']}").decode().split())
    except subprocess.CalledProcessError:  # the pin is not in this clone
        pinned = None

    # The notes of the build: the root documents and every document the HC commits added or changed.
    notes = {p for p in git(HCDOT, "ls-tree", "-z", "--name-only", ref).decode().split("\0") if p.endswith(".md")}
    notes -= {"AUTHORS.md", "CHANGELOG.md", "CONTRIBUTING.md", "DONORS.md", "README.md"}
    notes |= {p for p in git(HCDOT, "diff", "-z", "--name-only", "--diff-filter=AM", base, ref, "--", "*.md")
              .decode().split("\0") if p}
    for path, data in sorted(blobs(HCDOT, ref, sorted(notes)).items()):
        yield Doc(f"HCdot/{path}", data, "text/markdown")

    yield from patch_docs(base, ref, head, pinned)
    yield from class_reference(ref, head)
    yield from files(OPENMU, "OpenMU-Godot", ["client/godot/tools/hcdot.json"])
    notes = git(OPENMU, "grep", "-l", "-z", "-E", "HCdot|HC-Patch", "--", "*.md").decode().split("\0")
    yield from files(OPENMU, "OpenMU-Godot", [p for p in notes if p and not SKIP.search(p)])
    yield from files(CODING_CLI, "coding-cli", ["skills/openmu-godot-development/references/engine-and-godot.md"])


def patch_docs(base: str, ref: str, head: str, pinned: set[str] | None) -> Iterator[Doc]:
    """One document per HC-Patch feature: each commit message and its diff."""
    log = git(HCDOT, "log", "--reverse", "--format=%H%x1f%(trailers:key=HC-Patch,valueonly,separator=%x2C)%x1e",
              f"{base}..{ref}").decode()
    features: dict[str, list[str]] = {}
    for record in log.split("\x1e"):
        sha, _, names = record.strip().partition("\x1f")
        if sha:
            for name in [n.strip() for n in names.split(",") if n.strip()] or [f"untagged-{sha[:10]}"]:
                features.setdefault(name, []).append(sha)
    for name, shas in features.items():
        parts = [f"# HC-Patch: {name}\n",
                 f"HCdot engine feature. Commits on {ref} ({head}), oldest first. "
                 "\"In the pinned build\" means the game's pinned editor and templates have the commit.\n"]
        for sha in shas:
            parts.append(git(HCDOT, "show", "-s", "--date=short", "--format=## %h %s%n%nDate: %ad%n%n%b", sha)
                         .decode("utf-8", "replace").rstrip())
            parts.append(f"In the pinned build: {'unknown' if pinned is None else 'yes' if sha in pinned else 'no'}\n")
            diff = git(HCDOT, "show", "--format=", "--stat", "--patch", "--no-color", sha)
            if len(diff) > MAX_DIFF:
                diff = git(HCDOT, "show", "--format=", "--stat", sha) + (
                    f"\n(The patch has {len(diff)} bytes and is left out: git -C ~/Projects/HCdot show {sha[:10]})\n"
                ).encode()
            parts.append("```diff\n" + diff.decode("utf-8", "replace").rstrip() + "\n```\n")
        slug = re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-")
        yield Doc(f"HCdot/patches/{slug}.md", "\n".join(parts).encode(), "text/markdown")


BB_TAGS = {"[codeblock]": "\n```\n", "[/codeblock]": "\n```\n", "[gdscript]": "\n```gdscript\n", "[/gdscript]": "\n```\n",
           "[csharp]": "\n```csharp\n", "[/csharp]": "\n```\n", "[codeblocks]": "", "[/codeblocks]": "",
           "[code]": "`", "[/code]": "`", "[kbd]": "`", "[/kbd]": "`", "[b]": "**", "[/b]": "**", "[i]": "*",
           "[/i]": "*", "[u]": "", "[/u]": "", "[br]": "\n"}
BB_REF = re.compile(r"\[(?:member|method|constant|signal|enum|param|annotation|constructor|operator|theme_item) ([^\]]+)\]")


def bbcode(text: str | None) -> str:
    text = "\n".join(line.strip("\t") for line in (text or "").strip().splitlines())
    for tag, value in BB_TAGS.items():
        text = text.replace(tag, value)
    text = re.sub(r"\[url=([^\]]+)\](.*?)\[/url\]", r"\2 (\1)", text)
    text = BB_REF.sub(r"`\1`", text)
    return re.sub(r"\[([A-Z@][A-Za-z0-9_@.]*)\]", r"`\1`", text).strip()


def signature(el: ET.Element) -> str:
    params = ", ".join(f"{p.get('type')} {p.get('name')}" + (f" = {p.get('default')}" if p.get("default") else "")
                       for p in el.findall("param"))
    if el.tag == "signal":
        return f"signal {el.get('name')}({params})"
    ret = el.find("return")
    quals = f" {el.get('qualifiers')}" if el.get("qualifiers") else ""
    return f"{ret.get('type') if ret is not None else 'void'} {el.get('name')}({params}){quals}"


SECTIONS = [("Properties", "members/member"), ("Methods", "methods/method"), ("Signals", "signals/signal"),
            ("Constants and enums", "constants/constant"), ("Constructors", "constructors/constructor"),
            ("Operators", "operators/operator"), ("Annotations", "annotations/annotation"),
            ("Theme items", "theme_items/theme_item")]


def class_markdown(xml: bytes, head: str) -> tuple[str, str]:
    root = ET.fromstring(xml)
    name = root.get("name")
    inherits = f" (inherits {root.get('inherits')})" if root.get("inherits") else ""
    lines = [f"# {name}{inherits}", "", f"Godot class reference of the HCdot engine ({head}).", "",
             bbcode(root.findtext("brief_description")), "", bbcode(root.findtext("description"))]
    for title, path in SECTIONS:
        items = root.findall(path)
        if items:
            lines += ["", f"## {name}: {title}", ""]
        for el in items:
            if el.tag in ("member", "theme_item"):
                default = f" = {el.get('default')}" if el.get("default") is not None else ""
                head_line, desc = f"{el.get('type')} {el.get('name')}{default}", el.text
            elif el.tag == "constant":
                enum = f" (enum {el.get('enum')})" if el.get("enum") else ""
                head_line, desc = f"{el.get('name')} = {el.get('value')}{enum}", el.text
            else:
                head_line, desc = signature(el), el.findtext("description")
            body = bbcode(desc)
            lines.append(f"- `{head_line}`" + ("\n" + textwrap.indent(body, "  ") if body else ""))
    return name, "\n".join(lines).strip() + "\n"


def class_reference(ref: str, head: str) -> Iterator[Doc]:
    paths = [p for p in git(HCDOT, "ls-tree", "-r", "-z", "--name-only", ref, "--", "doc/classes", "modules")
             .decode().split("\0") if p.endswith(".xml") and (p.startswith("doc/classes/") or "/doc_classes/" in p)]
    for path, data in sorted(blobs(HCDOT, ref, paths).items()):
        try:
            name, text = class_markdown(data, head)
        except ET.ParseError as exc:
            print(f"class reference: {path} is skipped: {exc}", flush=True)
            continue
        yield Doc(f"HCdot/class-reference/{name}.md", text.encode(), "text/markdown")


@dataclass
class Base:
    key: str
    name: str
    description: str
    sources: Callable[[], Iterator[Doc]]


BASES = [
    Base("game", "Hollow Covenant (game)",
         "OpenMU-Godot, the Hollow Covenant MMORPG: the owner rules (AGENTS.md), design documents, PRDs, ADRs, art, "
         "audio, netcode and performance notes, verification reports, lore, quests and NPC dialogue, and the "
         "Hollow Covenant references of the coding-cli skills.",
         game_sources),
    Base("engine", "HCdot (engine)",
         "HCdot, the custom Godot 4.7.2 build of Hollow Covenant: its feature notes, every HC-Patch feature with its "
         "commits and diff (and whether the pinned build has it), the Godot class reference of the build, the "
         "engine pins of the game, and the engine notes of the game repository.",
         engine_sources),
]


# ---------------------------------------------------------------------------
# Sync
# ---------------------------------------------------------------------------
class Service:
    def __init__(self, base: str = API, user: str = USER) -> None:
        self.base, self.user = base.rstrip("/"), user

    def __call__(self, method: str, path: str, body: dict | None = None) -> dict:
        req = urllib.request.Request(self.base + path, method=method,
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers={"X-User-ID": self.user, "Content-Type": "application/json"})
        return self._send(req)

    def _send(self, req: urllib.request.Request) -> dict:
        try:
            with urllib.request.urlopen(req, timeout=120) as resp:
                return json.loads(resp.read() or b"{}")
        except urllib.error.HTTPError as exc:
            raise RuntimeError(f"{req.method} {req.full_url}: HTTP {exc.code}: {exc.read().decode()[:600]}") from exc

    def upload(self, kb_id: str, doc: Doc) -> str:
        mark = uuid.uuid4().hex
        name = doc.name.replace('"', "%22")
        body = b"".join([
            f'--{mark}\r\nContent-Disposition: form-data; name="file"; filename="{name}"\r\n'
            f"Content-Type: {doc.content_type}\r\n\r\n".encode(), doc.data,
            f'\r\n--{mark}\r\nContent-Disposition: form-data; name="content_type"\r\n\r\n'
            f"{doc.content_type}\r\n--{mark}--\r\n".encode()])
        req = urllib.request.Request(f"{self.base}/knowledge_bases/{kb_id}/documents", data=body, method="POST",
                                     headers={"X-User-ID": self.user,
                                              "Content-Type": f"multipart/form-data; boundary={mark}"})
        return self._send(req)["document_id"]

    def pages(self, path: str, key: str) -> list[dict]:
        found, page = [], 1
        while True:
            sep = "&" if "?" in path else "?"
            res = self("GET", f"{path}{sep}page={page}&page_size=128")
            found += res[key]
            if not res[key] or len(found) >= res["total"]:
                return found
            page += 1


def ensure(api: Service) -> dict[str, str]:
    """The local embedding credential and the two knowledge bases. Returns key -> id."""
    creds = [c for c in api("GET", "/credential/").get("credentials", [])
             if c["data"].get("type") == LOCAL_TYPE]
    if creds:
        cred = creds[0]["id"]
    else:
        cred = api("POST", "/credential/", {"data": {"type": LOCAL_TYPE, "name": "Local BGE embeddings"}})["credential_id"]
        print("credential created: Local BGE embeddings", flush=True)
    have = {kb["name"]: kb for kb in api.pages("/knowledge_bases/", "knowledge_bases")}
    ids = {}
    for base in BASES:
        current = have.get(base.name)
        if current is None:
            current = {"id": api("POST", "/knowledge_bases/", {
                "name": base.name, "description": base.description, "chunker_config": CHUNKER,
                "embedding_model_config": {"type": LOCAL_TYPE, "credential_id": cred, **EMBEDDING},
            })["knowledge_base_id"], "embedding_model_config": {"type": LOCAL_TYPE, "credential_id": cred, **EMBEDDING}}
            print(f"knowledge base created: {base.name}", flush=True)
            have[base.name] = current
        cfg = current.get("embedding_model_config") or {}
        if not _config_is_local(cfg, cred):
            raise RuntimeError(
                f"{base.name} still uses {cfg.get('type')} at {cfg.get('dimensions')} dimensions. "
                "Restart the hub so the knowledge base uses the local embedding model."
            )
        ids[base.key] = current["id"]
    return ids


def load_state() -> dict:
    try:
        return json.loads((DIR / "sync-state.json").read_text())
    except (OSError, ValueError):
        return {}


def save_state(state: dict) -> None:
    tmp = DIR / "sync-state.json.tmp"
    tmp.write_text(json.dumps(state, indent=0, sort_keys=True))
    tmp.replace(DIR / "sync-state.json")


def _retry_call(action, label: str, sleep=time.sleep):
    """Retry a hub call when SQLite is locked. A missing delete is already done."""
    delay = 1.0
    last: Exception | None = None
    for _attempt in range(8):
        try:
            return action()
        except (RuntimeError, urllib.error.URLError, TimeoutError) as exc:
            text = str(exc)
            if label == "delete" and "HTTP 404" in text:
                return None
            if isinstance(exc, RuntimeError) and "HTTP 5" not in text and "HTTP 429" not in text:
                raise
            last = exc
            sleep(delay)
            delay = min(delay * 2, 8.0)
    raise RuntimeError(f"{label} failed after retries: {last}")


def _delete_document(api: Service, kb_id: str, doc_id: str, sleep=time.sleep) -> None:
    _retry_call(lambda: api("DELETE", f"/knowledge_bases/{kb_id}/documents/{doc_id}"), "delete", sleep)


def _upload_document(api: Service, kb_id: str, doc: Doc, sleep=time.sleep) -> str:
    return _retry_call(lambda: api.upload(kb_id, doc), "upload", sleep)


def sync_base(api: Service, kb_id: str, base: Base, state: dict, retry_errors: bool, dry_run: bool,
              space: str = embedding_route.LOCAL_SPACE) -> dict:
    hashes = state.setdefault(kb_id, {})  # document id -> sha256 of the uploaded source
    docs = {d.name: d for d in parts(base.sources())}
    by_name: dict[str, list[dict]] = {}
    for record in api.pages(f"/knowledge_bases/{kb_id}/documents", "documents"):
        by_name.setdefault(record["filename"], []).append(record)
    failed = sum(1 for records in by_name.values() for r in records if r["status"] == "error")
    retry = retry_errors or failed <= RETRY_LIMIT
    plan_upload, plan_delete = [], []
    for name, doc in docs.items():
        sha = embedding_route.content_token(doc.data, space)
        records = by_name.get(name, [])
        keep = next((r for r in records if hashes.get(r["id"]) == sha and not (retry and r["status"] == "error")), None)
        if keep is None:
            plan_upload.append((doc, sha))
        plan_delete += [r for r in records if r is not keep]
    plan_delete += [r for name, records in by_name.items() if name not in docs for r in records]
    report = {"sources": len(docs), "upload": len(plan_upload), "delete": len(plan_delete), "failed": failed,
              "bytes": sum(len(d.data) for d, _ in plan_upload)}
    if dry_run:
        return report
    upload_errors = 0
    for i, (doc, sha) in enumerate(plan_upload, 1):
        try:
            doc_id = _upload_document(api, kb_id, doc)
        except (RuntimeError, urllib.error.URLError, TimeoutError) as exc:
            upload_errors += 1
            print(f"{base.key}: upload failed {doc.name}: {exc}", flush=True)
            continue
        hashes[doc_id] = sha
        if i % 100 == 0:
            save_state(state)
            print(f"{base.key}: uploaded {i}/{len(plan_upload)}", flush=True)
    if upload_errors:
        report["upload_errors"] = upload_errors
    # The old copy goes after its new copy is in, so a search never loses a document.
    # One locked delete must not abandon the rest of the base.
    delete_errors = 0
    for record in plan_delete:
        try:
            _delete_document(api, kb_id, record["id"])
        except (RuntimeError, urllib.error.URLError, TimeoutError) as exc:
            delete_errors += 1
            print(f"{base.key}: delete failed {record['id']}: {exc}", flush=True)
            continue
        hashes.pop(record["id"], None)
    save_state(state)
    if delete_errors:
        report["delete_errors"] = delete_errors
    if failed > RETRY_LIMIT and not retry_errors:
        report["note"] = f"{failed} documents failed; examine one, then run sync --retry-errors"
    return report


def sync(keys: list[str] | None = None, *, api: Service | None = None, retry_errors: bool = False,
         dry_run: bool = False, blocking: bool = True) -> dict:
    api = api or Service()
    DIR.mkdir(parents=True, exist_ok=True)
    with open(DIR / "sync.lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except BlockingIOError:
            return {"skipped": "another sync runs"}
        ids, state = ensure(api), load_state()
        space = embedding_route.prepare_space(DIR, dry_run=dry_run)
        return {base.key: sync_base(api, ids[base.key], base, state, retry_errors, dry_run, space)
                for base in BASES if not keys or base.key in keys}


def status(api: Service | None = None) -> dict:
    api = api or Service()
    out = {}
    for kb in api.pages("/knowledge_bases/", "knowledge_bases"):
        records = api.pages(f"/knowledge_bases/{kb['id']}/documents", "documents")
        out[kb["name"]] = {"id": kb["id"], "documents": len(records),
                           "chunks": sum(r.get("chunk_count", 0) for r in records),
                           "status": dict(Counter(r["status"] for r in records)),
                           "errors": sorted({r["error"] for r in records if r.get("error")})[:5]}
    return out


async def refresh_loop(api_base: str) -> None:
    """The service keeps the knowledge bases current."""
    interval = float(os.environ.get("AGENTSCOPE_HUB_KNOWLEDGE_REFRESH", "1800"))
    if interval <= 0:
        return
    await asyncio.sleep(15)
    while True:
        try:
            report = await asyncio.to_thread(sync, api=Service(api_base), blocking=False)
            print(f"knowledge refresh: {json.dumps(report)}", flush=True)
        except Exception as exc:  # noqa: BLE001 - the next refresh tries again
            print(f"knowledge refresh failed: {type(exc).__name__}: {exc}", flush=True)
        await asyncio.sleep(interval)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    one = sub.add_parser("sync", help="upload new and changed sources, delete gone ones")
    one.add_argument("bases", nargs="*", metavar="game|engine")
    one.add_argument("--wait", action="store_true", help="wait until every document is indexed")
    one.add_argument("--retry-errors", action="store_true", help="upload failed documents again")
    one.add_argument("--dry-run", action="store_true", help="count the changes, change nothing")
    sub.add_parser("status", help="documents and chunks of each knowledge base")
    args = parser.parse_args()
    unknown = set(getattr(args, "bases", [])) - {b.key for b in BASES}
    if unknown:
        parser.error(f"unknown knowledge base: {', '.join(sorted(unknown))}")
    if args.command == "status":
        print(json.dumps(status(), indent=1))
        return 0
    print(json.dumps(sync(args.bases, retry_errors=args.retry_errors, dry_run=args.dry_run), indent=1), flush=True)
    while args.wait and not args.dry_run:
        busy = {name: sum(v for k, v in kb["status"].items() if k in BUSY) for name, kb in status().items()}
        print(time.strftime("%H:%M:%S"), "indexing:", busy, flush=True)
        if not any(busy.values()):
            break
        time.sleep(15)
    if args.wait:
        print(json.dumps(status(), indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
