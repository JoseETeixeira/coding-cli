"""Grok image generation when OpenAI has no credits.

The OpenAI model stays fixed. This path runs only after OpenAI reports that
credits or quota are gone. A mask edit stays on OpenAI: the Grok edit API
has no mask. The result is transcoded to the requested file format.
"""
from __future__ import annotations

import base64
import json
import urllib.error
import urllib.request
from dataclasses import dataclass
from io import BytesIO
from typing import Any, Callable

import anyio
from PIL import Image as PILImage

from . import constants, errors

XAI_IMAGE_MODEL = "grok-imagine-image-2.0"
_GENERATE_URL = "https://api.x.ai/v1/images/generations"
_EDIT_URL = "https://api.x.ai/v1/images/edits"
_QUOTA_MARKERS = (
    "insufficient_quota",
    "insufficient credits",
    "no credits",
    "credit balance",
    "exceeded your current quota",
    "billing_hard_limit",
    "billing hard limit",
)
_RATIOS = (
    (1, 1, "1:1"),
    (4, 3, "4:3"),
    (3, 4, "3:4"),
    (16, 9, "16:9"),
    (9, 16, "9:16"),
    (3, 2, "3:2"),
    (2, 3, "2:3"),
    (2, 1, "2:1"),
    (1, 2, "1:2"),
    (19.5, 9, "19.5:9"),
    (9, 19.5, "9:19.5"),
    (20, 9, "20:9"),
    (9, 20, "9:20"),
    (21, 9, "21:9"),
    (5, 2, "5:2"),
)

Post = Callable[[str, dict, str, float], tuple[int, dict]]


@dataclass(frozen=True)
class GrokImages:
    payloads: tuple[str, ...]


def credits_exhausted(status: object, code: object, message: object) -> bool:
    """True only for a quota or credit refusal, not for a normal rate limit."""
    blob = f"{code or ''} {message or ''}".lower()
    quota = any(marker in blob for marker in _QUOTA_MARKERS)
    if "rate_limit_exceeded" in blob and not quota:
        return False
    if status == 402:
        return True
    if status not in (402, 429, 403):
        return False
    return quota


def aspect_ratio(size: str) -> str:
    if size == constants.SIZE_AUTO or "x" not in size:
        return "auto"
    width_text, height_text = size.split("x", 1)
    width, height = float(width_text), float(height_text)
    if width <= 0 or height <= 0:
        return "auto"
    target = width / height
    return min(_RATIOS, key=lambda item: abs((item[0] / item[1]) - target))[2]


def grok_quality(quality: str) -> str:
    if quality in ("low", "medium", "auto"):
        return quality
    return "medium"


def _data_url(path_name: str, data: bytes, mime: str) -> str:
    return f"data:{mime};base64,{base64.b64encode(data).decode()}"


def _to_format(raw: bytes, output_format: str) -> str:
    image = PILImage.open(BytesIO(raw))
    current = constants.FORMAT_BY_PILLOW_NAME.get(image.format or "")
    if current == output_format:
        encoded = raw
    else:
        pillow_format = {"png": "PNG", "jpeg": "JPEG", "webp": "WEBP"}[output_format]
        if pillow_format == "JPEG" and image.mode in ("RGBA", "LA", "P"):
            image = image.convert("RGB")
        buffer = BytesIO()
        extra: dict[str, Any] = {"quality": 95} if pillow_format in ("JPEG", "WEBP") else {}
        image.save(buffer, format=pillow_format, **extra)
        encoded = buffer.getvalue()
    return base64.b64encode(encoded).decode()


def _payloads(body: dict, output_format: str) -> tuple[str, ...]:
    data = body.get("data")
    if not isinstance(data, list) or not data:
        raise errors.ImageToolError(errors.OUTPUT_ERROR, "Grok returned no image data.")
    payloads: list[str] = []
    for item in data:
        b64 = item.get("b64_json") if isinstance(item, dict) else None
        if not isinstance(b64, str) or not b64:
            raise errors.ImageToolError(errors.OUTPUT_ERROR, "Grok returned no base64 image.")
        try:
            raw = base64.b64decode(b64, validate=True)
            payloads.append(_to_format(raw, output_format))
        except (ValueError, OSError):
            raise errors.ImageToolError(
                errors.OUTPUT_ERROR, "Grok returned image data that could not be decoded."
            ) from None
    return tuple(payloads)


def _post(url: str, payload: dict, token: str, timeout: float) -> tuple[int, dict]:
    request = urllib.request.Request(
        url, data=json.dumps(payload).encode(), method="POST",
        headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = json.loads(response.read().decode())
            return response.status, body if isinstance(body, dict) else {}
    except urllib.error.HTTPError as exc:
        return exc.code, {}


async def _call(url: str, payload: dict, token: str, timeout: float, output_format: str, post: Post | None) -> GrokImages:
    sender = post or _post
    status, body = await anyio.to_thread.run_sync(lambda: sender(url, payload, token, timeout))
    if status != 200:
        raise errors.ImageToolError(
            errors.SERVICE_ERROR,
            f"Grok image generation failed (HTTP {status}) after OpenAI reported no credits.",
            status_code=status if isinstance(status, int) else None,
        )
    return GrokImages(_payloads(body, output_format))


async def generate(request: Any, *, timeout: float, token: str | None, post: Post | None = None) -> GrokImages | None:
    if not token:
        return None
    payload = {
        "model": XAI_IMAGE_MODEL,
        "prompt": request.prompt,
        "n": request.n,
        "response_format": "b64_json",
        "aspect_ratio": aspect_ratio(request.size),
        "quality": grok_quality(request.quality),
    }
    return await _call(_GENERATE_URL, payload, token, timeout, request.output_format, post)


async def edit(request: Any, *, timeout: float, token: str | None, post: Post | None = None) -> GrokImages | None:
    if not token or request.mask is not None:
        return None
    images = []
    for ref in request.references:
        name, data, mime = _read_reference(ref)
        images.append({"url": _data_url(name, data, mime)})
    payload: dict[str, Any] = {
        "model": XAI_IMAGE_MODEL,
        "prompt": request.prompt,
        "n": request.n,
        "response_format": "b64_json",
        "quality": grok_quality(request.quality),
    }
    if len(images) == 1:
        payload["image"] = images[0]
    else:
        payload["images"] = images
        payload["aspect_ratio"] = aspect_ratio(request.size)
    return await _call(_EDIT_URL, payload, token, timeout, request.output_format, post)


def _read_reference(local_image: Any) -> tuple[str, bytes, str]:
    from .api import _file_tuple

    return _file_tuple(local_image)
