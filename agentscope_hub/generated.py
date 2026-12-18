"""Find the media files that a CLI worker makes, for the chat to show.

A CLI runs its own tools, so AgentScope sees only the CLI's event stream.
Each session gives the input and the output of each finished tool call to
``FileWatch``:

1. ``FileWatch`` finds the file paths in that text. It also lists the
   directories that the text names (one level, not recursive).
2. It keeps the image, video and 3D model files that are not older than
   the start of the call.
3. It copies each file into ``STATE_DIR/generated/<hash>/``. A glTF or OBJ
   model takes its relative buffers, materials and textures with it. The
   copy keeps the chat history true when the agent writes the same path
   again.
4. The chat gets a ``DataBlock``: the ``file://`` URL of the copy, and the
   original path as its name.

The web UI loads a copy from ``/hub-api/files/<path>`` (``service.py``).
That route serves only the files in ``GENERATED``.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import time
import uuid
from pathlib import Path
from typing import Any

from agentscope.message import DataBlock, URLSource

STATE_DIR = Path(os.environ.get("AGENTSCOPE_HUB_STATE", "~/.local/share/agentscope")).expanduser()
GENERATED = STATE_DIR / "generated"

MEDIA_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".avif": "image/avif",
    ".bmp": "image/bmp",
    ".svg": "image/svg+xml",
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
    ".glb": "model/gltf-binary",
    ".gltf": "model/gltf+json",
    ".fbx": "model/x-fbx",
    ".obj": "model/obj",
    ".stl": "model/stl",
    ".ply": "model/x-ply",
}
# The files that a glTF or an OBJ model can load next to it.
RESOURCE_TYPES = {
    ".bin": "application/octet-stream",
    ".mtl": "model/mtl",
    ".ktx2": "image/ktx2",
    ".tga": "image/x-tga",
    ".dds": "image/vnd-ms.dds",
}
SERVED_TYPES = {**MEDIA_TYPES, **RESOURCE_TYPES}

MAX_BYTES = 256 * 1024 * 1024  # a larger file is not copied or shown
MAX_FILES = 12  # files shown for one tool call
MAX_DIRS = 8  # named directories listed for one tool call
MAX_DIR_ENTRIES = 5000
MAX_SCAN = 200_000  # characters of one text value that are searched
SLACK = 2.0  # seconds: the mtime granularity of some file systems

_EXT = "|".join(sorted((e[1:] for e in MEDIA_TYPES), key=len, reverse=True))
_CHAR = r"""(?:\\ |[^\s"'`<>|;,()\[\]{}*?])"""  # a path character; "\ " is an escaped space
# A quoted path can hold spaces: "~/Desktop/A B/x.png".
_QUOTED = re.compile(r"""(["'`])([^"'`\n<>|*?]+?\.(?:%s))\1""" % _EXT, re.I)
_QUOTED_DIR = re.compile(r"""(["'`])((?:~|\.{1,2})?/[^"'`\n<>|*?]*)\1""")
_BARE = re.compile(
    r"""(?:^|(?<=[\s=:(\[{,>]))([~./\w]%s*\.(?:%s))(?=$|[\s"'`<>|;,)\]}.:!?])""" % (_CHAR, _EXT),
    re.I | re.M,
)
_DIR = re.compile(r"""(?:^|(?<=[\s=:(\[{,>"'`]))((?:~|\.{1,2})?/%s+)""" % _CHAR, re.M)
_SKIP_DIRS = {"/", "/tmp", "/var/tmp", "/home", str(Path.home())}
if os.environ.get("XDG_RUNTIME_DIR"):
    _SKIP_DIRS.add(os.environ["XDG_RUNTIME_DIR"])


def _texts(value: Any, out: list[str]) -> list[str]:
    """Every string in a JSON value, in order."""
    if isinstance(value, str):
        out.append(value[:MAX_SCAN])
    elif isinstance(value, dict):
        if value.get("type") in ("image", "base64"):
            return out  # inline image bytes (an MCP image result): no path
        for item in value.values():
            _texts(item, out)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _texts(item, out)
    elif value is not None and not isinstance(value, (int, float, bool)):
        out.append(str(value)[:MAX_SCAN])
    return out


def _strings(text: str) -> list[str]:
    """A JSON text can hold the paths in its string values (an MCP result)."""
    text = text.strip()
    if text[:1] in "[{":
        try:
            return _texts(json.loads(text), [])
        except ValueError:
            pass
    return [text]


def _widen(text: str, start: int, end: int, words: int = 4) -> list[str]:
    """An unquoted path in tool output can hold spaces ("Saved /a b/x.png").
    The match then starts inside the path, so try the words before it."""
    line = text.rfind("\n", 0, start) + 1
    out: list[str] = []
    pos = start
    for _ in range(words):
        if pos - 1 <= line:
            break
        space = text.rfind(" ", line, pos - 1)
        pos = space + 1 if space >= 0 else line
        path = text[pos:end].lstrip("([{<=:,")
        if path[:1] in ("/", "~"):
            out.append(path)
        if space < 0:
            break
    return out


def candidates(payloads: list[Any]) -> tuple[list[str], list[str]]:
    """The file paths and the directory paths that the payloads name."""
    files: list[str] = []
    dirs: list[str] = []
    for raw in _texts(payloads, []):
        for text in _strings(raw):
            line = text.strip()
            if "\n" not in line and Path(line).suffix.lower() in MEDIA_TYPES:
                files.append(line)  # a whole value that is one path (Write's file_path)
            files += [m.group(2) for m in _QUOTED.finditer(text)]
            for match in _BARE.finditer(text):
                files.append(match.group(1).replace("\\ ", " "))
                files += _widen(text, match.start(1), match.end(1))
            dirs += [m.group(1).replace("\\ ", " ") for m in _DIR.finditer(text)]
            dirs += [m.group(2) for m in _QUOTED_DIR.finditer(text)]
    dirs = [d.rstrip("/.") or "/" for d in dirs]
    return list(dict.fromkeys(files)), list(dict.fromkeys(dirs))


def _resolve(path: str, bases: list[str]) -> Path | None:
    path = os.path.expanduser(path.strip())
    for base in ([""] if os.path.isabs(path) else bases):
        full = Path(os.path.normpath(os.path.join(base, path)))
        if full.is_file():
            return full
    return None


def _recent(path: Path, since: float) -> os.stat_result | None:
    try:
        info = path.stat()
    except OSError:
        return None
    if not 0 < info.st_size <= MAX_BYTES or info.st_mtime < since:
        return None
    return info


def _digest(path: Path) -> str:
    sha = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            sha.update(chunk)
    return sha.hexdigest()[:32]


def _relative(uri: Any) -> str | None:
    """A model resource URI that stays inside the model's folder."""
    if not isinstance(uri, str) or not uri or uri.startswith("data:") or "://" in uri:
        return None
    rel = os.path.normpath(uri.replace("\\", "/").split("?")[0])
    if rel.startswith("..") or os.path.isabs(rel):
        return None
    return rel


def _resources(path: Path) -> list[str]:
    """The relative files that a glTF or an OBJ model loads."""
    found: list[str | None] = []
    try:
        if path.suffix.lower() == ".gltf":
            data = json.loads(path.read_text(encoding="utf-8"))
            found = [_relative(item.get("uri")) for key in ("buffers", "images")
                     for item in data.get(key) or [] if isinstance(item, dict)]
        elif path.suffix.lower() == ".obj":
            with path.open(encoding="utf-8", errors="replace") as handle:
                libraries = [line.split(None, 1)[1].strip() for line in handle
                             if line.startswith("mtllib ") and len(line.split(None, 1)) > 1]
            for library in libraries:
                rel = _relative(library)
                found.append(rel)
                mtl = path.parent / rel if rel else None
                if mtl and mtl.is_file():
                    for line in mtl.read_text(encoding="utf-8", errors="replace").splitlines():
                        parts = line.split()
                        if parts and parts[0].lower().startswith(("map_", "bump", "disp", "norm")):
                            found.append(_relative(os.path.join(os.path.dirname(rel), parts[-1])))
    except (OSError, ValueError, AttributeError):
        return []
    return [rel for rel in dict.fromkeys(found) if rel]


def snapshot(path: Path) -> Path:
    """Copy one file (and its model resources) into ``GENERATED``."""
    folder = GENERATED / _digest(path)
    target = folder / path.name
    if target.is_file():
        return target
    staging = GENERATED / f".{folder.name}.{uuid.uuid4().hex[:8]}"
    staging.mkdir(parents=True, exist_ok=True)
    try:
        shutil.copy2(path, staging / path.name)
        for rel in _resources(path):
            source = path.parent / rel
            if source.is_file() and source.stat().st_size <= MAX_BYTES:
                (staging / rel).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, staging / rel)
        try:
            staging.rename(folder)
        except OSError:  # another call made the same copy first
            shutil.rmtree(staging, ignore_errors=True)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return target


def served(path: str) -> Path | None:
    """The file that ``/hub-api/files/<path>`` may send: a copy in ``GENERATED``."""
    try:
        full = Path("/" + path.lstrip("/")).resolve()
        root = GENERATED.resolve()
    except (OSError, RuntimeError):
        return None
    if root not in full.parents or full.suffix.lower() not in SERVED_TYPES or not full.is_file():
        return None
    if any(part.startswith(".") for part in full.relative_to(root).parts):
        return None  # a copy that is not complete yet
    return full


def media_type(path: Path) -> str:
    return SERVED_TYPES.get(path.suffix.lower(), "application/octet-stream")


class FileWatch:
    """The media files that one CLI session makes. A session keeps one
    ``FileWatch``, so a file shows once per version (path and mtime)."""

    def __init__(self) -> None:
        self.calls: dict[str, tuple[float, Any]] = {}
        self.shown: set[tuple[str, int]] = set()

    def start(self, key: str, payload: Any) -> None:
        """A tool call started. ``payload`` is its input."""
        if key:
            # A CLI can report a running call more than once; keep its first time.
            first = self.calls.get(key, (time.time(), None))[0]
            self.calls[key] = (first, payload)

    async def finish(self, key: str, payload: Any, cwd: str, since: float) -> list[DataBlock]:
        """A tool call ended. ``payload`` is its output (and, for a call
        that ``start`` did not see, its input). ``since`` is the start of
        the turn: the start time of a call that ``start`` did not see."""
        started, given = self.calls.pop(key, (since, None))
        try:
            return await asyncio.to_thread(self._collect, [given, payload], cwd, started)
        except OSError:
            return []

    def _collect(self, payloads: list[Any], cwd: str, started: float) -> list[DataBlock]:
        files, dirs = candidates(payloads)
        bases = [cwd] + [d for d in (os.path.expanduser(d) for d in dirs) if os.path.isabs(d) and os.path.isdir(d)]
        found: dict[Path, os.stat_result] = {}
        for name in files:
            path = _resolve(name, bases)
            info = path and _recent(path, started - SLACK)
            if path and info:
                found[path] = info
        listed = 0
        for name in dirs:
            folder = Path(os.path.normpath(os.path.join(cwd, os.path.expanduser(name))))
            if listed >= MAX_DIRS or str(folder) in _SKIP_DIRS or not folder.is_dir():
                continue
            listed += 1
            try:
                with os.scandir(folder) as entries:
                    for count, entry in enumerate(entries):
                        if count >= MAX_DIR_ENTRIES:
                            break
                        if Path(entry.name).suffix.lower() in MEDIA_TYPES and entry.is_file():
                            info = _recent(Path(entry.path), started)
                            if info:
                                found[Path(entry.path)] = info
            except OSError:
                continue
        root = GENERATED.resolve()
        fresh: list[tuple[Path, Path, tuple[str, int]]] = []
        for path, info in sorted(found.items(), key=lambda item: item[1].st_mtime):
            real = path.resolve()
            version = (str(real), info.st_mtime_ns)
            if root not in real.parents and version not in self.shown:
                fresh.append((path, real, version))
        blocks: list[DataBlock] = []
        for path, real, version in fresh[-MAX_FILES:]:  # the newest files
            self.shown.add(version)
            try:
                copy = snapshot(real)
            except OSError:
                continue
            blocks.append(DataBlock(id=uuid.uuid4().hex, name=str(path),
                                    source=URLSource(url=copy.as_uri(), media_type=media_type(real))))
        return blocks
