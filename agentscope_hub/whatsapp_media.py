"""Media for the WhatsApp completion notices (``whatsapp_bridge.py``).

Owner request (2026-12-02): "when the completed task is visual (model and/or
animation) the image or video (depending on what it is) of the final work on
our in-game models is sent with the message".

Choice (``choose``):

1. A ``Media: <abs path>[, <abs path> ...]`` line in the report wins. Its paths
   go in their order: at most ``LINE_IMAGES`` stills and ``LINE_VIDEOS``
   videos. If the line has no usable path, no other path is used.
2. With no ``Media:`` line: the image and video paths that the report cites
   and that exist, newest first, at most ``CITED_IMAGES`` stills and
   ``CITED_VIDEOS`` video. A path under a concept, Blender, render or
   reference folder is skipped when a native capture is also cited.
3. A report with no usable path sends text only.

Allowed paths (``allowed``): absolute, a real file after symlinks resolve,
under the home folder, not under a secret folder (``REFUSED``), with a media
suffix on the real file, and under the size limit of its kind.

Preparation (``Converter``): WhatsApp takes a still up to about 5 MB and an
H.264/AAC mp4 up to about 16 MB. A larger still, a webp still, a gif, a
webm/mov/ogv video, a non-H.264 mp4 or a large mp4 goes through ffmpeg into
the private cache ``CACHE`` (at most 60 s and 720p for a video). The bridge
deletes a cache file after the send, and ``cleanup`` deletes files older than
24 hours and keeps the cache under ``CACHE_LIMIT``.
"""
from __future__ import annotations

import contextlib
import os
import re
import shutil
import subprocess
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

MB = 1024 * 1024
HOME = Path.home()
CACHE = Path(os.environ.get("XDG_CACHE_HOME", str(HOME / ".cache"))) / "agentscope-hub" / "whatsapp-media"
CACHE_LIMIT = 300 * MB
CACHE_AGE = 24 * 3600
IMAGE_SEND = 5 * MB
VIDEO_SEND = 16 * MB
IMAGE_SOURCE = 200 * MB
VIDEO_SOURCE = 4096 * MB  # ffmpeg reads only the first 60 s
VIDEO_SECONDS = 60
TIMEOUT = 300
LINE_IMAGES, LINE_VIDEOS = 4, 2
CITED_IMAGES, CITED_VIDEOS = 4, 1

IMAGES = {".png", ".jpg", ".jpeg", ".webp"}
VIDEOS = {".mp4", ".webm", ".mov", ".ogv", ".gif", ".mkv", ".m4v"}
SENDABLE_IMAGES = {".png", ".jpg", ".jpeg"}
# Secret or system folders. The home-relative ones hold keys, tokens and sessions.
SYSTEM_REFUSED = ("/proc", "/dev", "/sys", "/run", "/etc", "/boot", "/root")
HOME_REFUSED = (".ssh", ".config", ".gnupg", ".aws", ".kube", ".docker", ".pki", ".password-store", ".mozilla",
                ".local/share/keyrings", ".claude", ".codex", ".netrc", ".git-credentials")
# Folder names of work that is not a native in-game capture.
NOT_NATIVE = {"concept", "concepts", "concept-art", "concept_art", "conceptart", "blender", "blend", "render",
              "renders", "reference", "references", "refs", "moodboard", "tripo"}

LINE = re.compile(r"^[ \t]*(?:[-*>][ \t]*)?\**[ \t]*media[ \t]*\**[ \t]*:\**[ \t]*(.*)$", re.I | re.M)
PATH = re.compile(r"(?<![\w/.~-])((?:~/|/)[^\s`'\"<>()\[\]{}|,;*]+?\.(?:png|jpe?g|webp|gif|mp4|webm|mov|ogv|mkv|m4v))"
                  r"(?![\w/])", re.I)


def kind_of(path: Path | str) -> str | None:
    suffix = Path(path).suffix.lower()
    if suffix in IMAGES:
        return "image"
    if suffix in VIDEOS:
        return "video"
    return None


def _clean(raw: str) -> str:
    return raw.strip().strip("`'\"").strip().rstrip(".").strip("`'\"").strip()


def media_line(report: str) -> list[str] | None:
    """The paths of the last ``Media:`` line, or None when the report has no such line."""
    found = LINE.findall(report or "")
    if not found:
        return None
    return [path for path in (_clean(part) for part in found[-1].split(",")) if path]


def cited(report: str) -> list[str]:
    out: list[str] = []
    for raw in PATH.findall(report or ""):
        if raw not in out:
            out.append(raw)
    return out


def _under(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def allowed(raw: str, home: Path = HOME) -> Path | None:
    """The real path of an allowed media file, or None."""
    text = os.path.expanduser(raw) if raw.startswith("~/") else raw
    candidate = Path(text)
    if not candidate.is_absolute():
        return None
    try:
        real = candidate.resolve(strict=True)
        home_real = home.resolve()
    except (OSError, RuntimeError):
        return None
    if not real.is_file() or not _under(real, home_real):
        return None
    if any(_under(real, Path(root)) for root in SYSTEM_REFUSED):
        return None
    if any(_under(real, home_real / part) for part in HOME_REFUSED):
        return None
    kind = kind_of(real)
    if kind is None:
        return None
    size = real.stat().st_size
    if size == 0 or size > (IMAGE_SOURCE if kind == "image" else VIDEO_SOURCE):
        return None
    return real


def not_native(path: Path) -> bool:
    return any(part.lower() in NOT_NATIVE or "concept" in part.lower() for part in path.parent.parts)


@dataclass
class Choice:
    images: list[Path] = field(default_factory=list)
    videos: list[Path] = field(default_factory=list)
    source: str = "none"  # media_line, cited or none
    refused: list[str] = field(default_factory=list)  # file names only

    def empty(self) -> bool:
        return not self.images and not self.videos


def choose(report: str, home: Path = HOME) -> Choice:
    line = media_line(report)
    explicit = line is not None
    raws = line if explicit else cited(report)
    choice = Choice(source="media_line" if explicit else ("cited" if raws else "none"))
    valid: list[Path] = []
    for raw in raws:
        real = allowed(raw, home)
        if real is None:
            choice.refused.append(Path(raw).name[:80])
        elif real not in valid:
            valid.append(real)
    if not explicit:
        native = [path for path in valid if not not_native(path)]
        valid = native or valid
        valid.sort(key=lambda path: path.stat().st_mtime, reverse=True)
    images_cap, videos_cap = (LINE_IMAGES, LINE_VIDEOS) if explicit else (CITED_IMAGES, CITED_VIDEOS)
    choice.images = [path for path in valid if kind_of(path) == "image"][:images_cap]
    choice.videos = [path for path in valid if kind_of(path) == "video"][:videos_cap]
    return choice


class Converter:
    """ffmpeg preparation into a private cache. ``run`` is injectable for tests."""

    def __init__(self, cache: Path = CACHE, run=subprocess.run, which=shutil.which) -> None:
        self.cache = cache
        self.run = run
        self.which = which

    def _dir(self) -> Path:
        self.cache.mkdir(parents=True, exist_ok=True)
        os.chmod(self.cache, 0o700)
        return self.cache

    def _ffmpeg(self, args: list[str]) -> bool:
        binary = self.which("ffmpeg")
        if not binary:
            return False
        try:
            result = self.run([binary, "-nostdin", "-hide_banner", "-v", "error", "-y", *args],
                              capture_output=True, timeout=TIMEOUT, check=False)
        except (OSError, subprocess.SubprocessError):
            return False
        return result.returncode == 0

    def codec(self, path: Path) -> str:
        binary = self.which("ffprobe")
        if not binary:
            return ""
        try:
            result = self.run([binary, "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=codec_name",
                               "-of", "csv=p=0", str(path)], capture_output=True, text=True, timeout=60, check=False)
        except (OSError, subprocess.SubprocessError):
            return ""
        return (result.stdout or "").strip().splitlines()[0] if result.returncode == 0 and result.stdout else ""

    def _out(self, suffix: str) -> Path:
        return self._dir() / f"{uuid.uuid4().hex}{suffix}"

    @staticmethod
    def _fits(path: Path, limit: int) -> bool:
        return path.is_file() and 0 < path.stat().st_size <= limit

    def prepare_image(self, path: Path) -> tuple[Path | None, bool]:
        """(file to send, it is a cache file). (None, False) when it cannot be prepared."""
        if path.suffix.lower() in SENDABLE_IMAGES and path.stat().st_size <= IMAGE_SEND:
            return path, False
        for width in (1920, 1280):
            out = self._out(".jpg")
            if self._ffmpeg(["-i", str(path), "-frames:v", "1", "-vf", f"scale='min({width},iw)':-2",
                             "-q:v", "4", str(out)]) and self._fits(out, IMAGE_SEND):
                return out, True
            self.discard(out)
        return None, False

    def prepare_video(self, path: Path) -> tuple[Path | None, bool]:
        if (path.suffix.lower() == ".mp4" and path.stat().st_size <= VIDEO_SEND
                and self.codec(path) == "h264"):
            return path, False
        for height, crf in ((720, 28), (480, 34)):
            out = self._out(".mp4")
            args = ["-t", str(VIDEO_SECONDS), "-i", str(path),
                    "-vf", f"scale=-2:'min({height},trunc(ih/2)*2)'",
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf), "-pix_fmt", "yuv420p",
                    "-movflags", "+faststart", "-c:a", "aac", "-b:a", "96k", "-ac", "2", str(out)]
            if self._ffmpeg(args) and self._fits(out, VIDEO_SEND):
                return out, True
            self.discard(out)
        return None, False

    def discard(self, path: Path | str | None) -> None:
        """Delete a file of the cache. A file outside the cache is never touched."""
        if not path:
            return
        target = Path(path)
        with contextlib.suppress(OSError):
            if target.resolve().parent == self.cache.resolve():
                target.unlink()

    def cleanup(self, now: float | None = None, limit: int = CACHE_LIMIT, age: float = CACHE_AGE) -> int:
        """Delete files older than ``age``, then the oldest files over ``limit``. Returns the count."""
        if not self.cache.is_dir():
            return 0
        now = time.time() if now is None else now
        rows = []
        for entry in self.cache.iterdir():
            with contextlib.suppress(OSError):
                if entry.is_file():
                    stat = entry.stat()
                    rows.append((stat.st_mtime, stat.st_size, entry))
        rows.sort()
        removed = 0
        total = sum(size for _, size, _ in rows)
        for mtime, size, entry in rows:
            if now - mtime > age or total > limit:
                with contextlib.suppress(OSError):
                    entry.unlink()
                    removed += 1
                    total -= size
        return removed
