"""Secret redaction before write (design item b), standard library only.

Source of the copied part: ``reme/steps/evolve/capture_policy.py``
lines 23 and 29-81 (``MASK``, the patterns and ``scrub_text``), ReMe checkout at commit ``2767836``.
Do not import the ReMe package: it goes away with the migration.

Changes to the copy: 3 more patterns (``Authorization:`` headers of any scheme, URL credentials
``scheme://user:pass@host``, ``Cookie:``/``Set-Cookie:`` values), ``scrub_obj`` for JSON values, and
``strip_injected`` for hook text such as ``<reme-context>``.
"""
from __future__ import annotations

import re

MASK = "[REDACTED]"

# --- copied from ReMe capture_policy.py:29-62 -------------------------------------------------------------
_PRIVATE_KEY = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)",
    re.DOTALL,
)
_BEARER = re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=-]{16,}")
_TOKEN_SHAPES = re.compile(
    r"\b(?:"
    r"sk-[A-Za-z0-9_-]{16,}"  # OpenAI, Anthropic (sk-ant-), OpenRouter (sk-or-) and similar keys
    r"|xai-[A-Za-z0-9_-]{20,}"
    r"|gh[pousr]_[A-Za-z0-9]{20,}"
    r"|github_pat_[A-Za-z0-9_]{20,}"
    r"|glpat-[A-Za-z0-9_-]{20,}"
    r"|AKIA[0-9A-Z]{16}"
    r"|AIza[0-9A-Za-z_-]{35}"
    r"|xox[abprs]-[A-Za-z0-9-]{10,}"
    r"|hf_[A-Za-z0-9]{30,}"
    r"|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"  # JWT
    r")"
)
_SECRET_NAME = r"(?:API_?KEY|SECRET|TOKEN|PASSWORD|PASSWD|PRIVATE_KEY|ACCESS_KEY|CREDENTIALS?)"
# .env style: UPPER_NAME=value or UPPER_NAME: value. A value that starts with $, < or { is a reference, not a secret.
_ENV_ASSIGN = re.compile(
    rf"\b([A-Z][A-Z0-9_]*{_SECRET_NAME}[A-Z0-9_]*)(\s*[=:]\s*)([\"']?)(?![$<{{])([^\s\"']{{6,}})\3",
)
# lower-case name with a quoted value: "password": "...", api_key = '...'
_QUOTED_ASSIGN = re.compile(
    r"(?i)\b((?:api[_-]?key|apikey|secret|client[_-]?secret|access[_-]?token|auth[_-]?token|token|password|passwd)"
    r"[\"']?\s*[=:]\s*)([\"'])(?![$<{])([^\"'\s]{8,})\2",
)
# lower-case name=value with no quotes and no spaces; the value must hold a digit (secrets do, identifiers seldom).
_BARE_ASSIGN = re.compile(
    r"(?i)\b((?:api[_-]?key|apikey|secret|client[_-]?secret|access[_-]?token|auth[_-]?token|token|password|passwd)=)"
    r"(?![$<{])(?=[^\s\"'&,;]*\d)([^\s\"'&,;]{6,})",
)
# --- end of the copy -----------------------------------------------------------------------------------------

# New 1: Authorization and Proxy-Authorization headers of any scheme (Basic, Digest, Token, Bearer, ...),
# also as a JSON or dict key. A value that starts with $, <, { or [ is a reference or already masked.
_AUTH_HEADER = re.compile(
    r"(?i)\b((?:proxy-)?authorization)([\"']?\s*[:=]\s*[\"']?)"
    r"(?!(?:[A-Za-z][A-Za-z0-9_-]*\s+)?[$<{\[])"
    r"((?:[A-Za-z][A-Za-z0-9_-]*\s+)?[^\s\"',;]{6,})",
)
# New 2: credentials in a URL. Keep the scheme and the user name; mask the password.
_URL_CREDENTIALS = re.compile(
    r"(?i)\b([a-z][a-z0-9+.-]*://)([^\s:/@\"'<>]+):(?![$<{\[])([^\s/@\"'<>]+)@",
)
# New 3: Cookie and Set-Cookie values (the value must hold "=", so plain prose does not match).
_COOKIE = re.compile(
    r"(?i)\b((?:set-)?cookie)([\"']?\s*:\s*)([\"']?)(?!\[REDACTED\])(?=[^\r\n\"']*=)([^\r\n\"']{3,})",
)


def scrub_text(text: str) -> tuple[str, int]:
    """Replace secrets with ``MASK``; return the new text and the number of replacements."""
    count = 0

    def sub(pattern: re.Pattern, repl, value: str) -> str:
        nonlocal count
        value, n = pattern.subn(repl, value)
        count += n
        return value

    text = sub(_PRIVATE_KEY, MASK, text)
    # The 3 new patterns run first, so that a masked header is not counted again by _BEARER.
    text = sub(_AUTH_HEADER, lambda m: f"{m.group(1)}{m.group(2)}{MASK}", text)
    text = sub(_URL_CREDENTIALS, lambda m: f"{m.group(1)}{m.group(2)}:{MASK}@", text)
    text = sub(_COOKIE, lambda m: f"{m.group(1)}{m.group(2)}{m.group(3)}{MASK}", text)
    text = sub(_BEARER, lambda m: f"{m.group(1)} {MASK}", text)
    text = sub(_ENV_ASSIGN, lambda m: f"{m.group(1)}{m.group(2)}{m.group(3)}{MASK}{m.group(3)}", text)
    text = sub(_QUOTED_ASSIGN, lambda m: f"{m.group(1)}{m.group(2)}{MASK}{m.group(2)}", text)
    text = sub(_BARE_ASSIGN, lambda m: f"{m.group(1)}{MASK}", text)
    text = sub(_TOKEN_SHAPES, MASK, text)
    return text, count


# A dict key that names a secret: its text value is masked whole (the value alone has no "name=" context).
_SECRET_KEY = re.compile(
    r"(?i)(?:proxy-)?authorization|(?:set-)?cookie|token|"
    r"[a-z0-9_-]*(?:api[_-]?key|apikey|secret|password|passwd|access[_-]?token|auth[_-]?token|private[_-]?key)"
    r"[a-z0-9_-]*")


def scrub_obj(value):
    """Scrub every string in a JSON-like value (dict keys stay). Return the new value and the count."""
    if isinstance(value, str):
        return scrub_text(value)
    if isinstance(value, dict):
        out, total = {}, 0
        for key, item in value.items():
            if (isinstance(key, str) and isinstance(item, str) and _SECRET_KEY.fullmatch(key)
                    and len(item) >= 6 and item[0] not in "$<{[" and item != MASK):
                out[key], n = MASK, 1
            else:
                out[key], n = scrub_obj(item)
            total += n
        return out, total
    if isinstance(value, (list, tuple)):
        out, total = [], 0
        for item in value:
            new, n = scrub_obj(item)
            out.append(new)
            total += n
        return out, total
    return value, 0


# Text that a hook injected into a prompt. It is not part of the work, and it repeats old memory.
_INJECTED = re.compile(r"<(reme-context)\b[^>]*>.*?</\1>\s*", re.DOTALL)


def strip_injected(text: str) -> str:
    """Remove ``<reme-context ...>...</reme-context>`` blocks."""
    return _INJECTED.sub("", text) if "<reme-context" in text else text
