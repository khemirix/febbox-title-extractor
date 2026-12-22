"""FebBox URL validation, canonicalization, and urls.txt inventory."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional
from urllib.parse import unquote, urlsplit

from .worker_contract import CANONICAL_URL_PREFIX, SHARE_KEY_RE, SHARE_URL_RE

# FebBox share links now redirect to febcloud.com. Accept both as input, but
# always canonicalize to the existing DB/worker contract (febbox.com).
_ALLOWED_HOSTS = {
    "febbox.com",
    "www.febbox.com",
    "febcloud.com",
    "www.febcloud.com",
}
_BARE_HOST_PREFIXES = (
    "febbox.com/",
    "www.febbox.com/",
    "febcloud.com/",
    "www.febcloud.com/",
)
_MAX_RAW_URL = 2048
_MAX_KEY_LENGTH = 128


@dataclass(frozen=True)
class ParseResult:
    ok: bool
    canonical_url: Optional[str] = None
    share_key: Optional[str] = None
    error: Optional[str] = None


@dataclass(frozen=True)
class ParsedUrl:
    line_no: int
    raw: str
    canonical_url: str
    share_key: str


@dataclass(frozen=True)
class InvalidUrl:
    line_no: int
    raw: str
    error: str


@dataclass
class UrlInventory:
    valid: List[ParsedUrl] = field(default_factory=list)
    invalid: List[InvalidUrl] = field(default_factory=list)
    total_lines: int = 0
    comments: int = 0
    empty: int = 0
    duplicates: int = 0


def _error(code: str) -> ParseResult:
    return ParseResult(ok=False, error=code)


def parse_febbox_share_url(raw: Optional[str]) -> ParseResult:
    """Parse a FebBox share URL and return its canonical form.

    Accepted variants include http/https, optional ``www``, a missing scheme
    for a bare FebBox/FebCloud host, trailing slashes, query strings, and fragments.
    FebCloud input is accepted but canonicalized to the existing FebBox URL
    contract required by the database and data worker.
    The path must be exactly ``/share/<key>``. The key is restricted to
    ``[A-Za-z0-9_-]``; percent-encoded keys are decoded once and re-validated.
    """
    if raw is None:
        return _error("empty")
    value = str(raw).lstrip("\ufeff")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        return _error("control_characters")
    value = value.strip()
    if not value:
        return _error("empty")
    if len(value) > _MAX_RAW_URL:
        return _error("too_long")

    if "://" not in value:
        if value.startswith("//"):
            value = "https:" + value
        elif value.lower().startswith(_BARE_HOST_PREFIXES):
            value = "https://" + value
        else:
            return _error("unsupported_scheme")

    try:
        parts = urlsplit(value)
    except ValueError:
        return _error("unparseable")

    if parts.scheme.lower() not in {"http", "https"}:
        return _error("unsupported_scheme")
    if parts.username or parts.password:
        return _error("userinfo_not_allowed")

    host = (parts.hostname or "").lower().rstrip(".")
    if host not in _ALLOWED_HOSTS:
        return _error("invalid_host")

    try:
        port = parts.port
    except ValueError:
        return _error("invalid_port")
    if port is not None and port not in {80, 443}:
        return _error("invalid_port")

    path = unquote(parts.path)
    if any(ord(ch) < 32 for ch in path):
        return _error("control_characters")
    match = re.fullmatch(r"/share/([A-Za-z0-9_-]+)/?", path)
    if not match:
        return _error("invalid_path")

    key = match.group(1)
    if len(key) > _MAX_KEY_LENGTH or not SHARE_KEY_RE.fullmatch(key):
        return _error("invalid_share_key")

    canonical = CANONICAL_URL_PREFIX + key
    if not SHARE_URL_RE.fullmatch(canonical):  # defensive; should be unreachable
        return _error("canonicalization_failed")
    return ParseResult(ok=True, canonical_url=canonical, share_key=key)


def read_urls(path: Path) -> UrlInventory:
    """Read urls.txt without ever modifying it.

    Blank lines and full-line comments (after optional whitespace) are ignored.
    Valid URLs are deduplicated by share key; the first occurrence wins.
    """
    inventory = UrlInventory()
    seen: set[str] = set()

    with path.open("r", encoding="utf-8-sig", errors="replace", newline="") as handle:
        for line_no, line in enumerate(handle, start=1):
            inventory.total_lines += 1
            raw = line.rstrip("\r\n")
            stripped = raw.strip()
            if not stripped:
                inventory.empty += 1
                continue
            if stripped.startswith("#"):
                inventory.comments += 1
                continue

            result = parse_febbox_share_url(stripped)
            if not result.ok:
                inventory.invalid.append(
                    InvalidUrl(line_no=line_no, raw=stripped, error=result.error or "invalid")
                )
                continue

            assert result.share_key and result.canonical_url
            if result.share_key in seen:
                inventory.duplicates += 1
                continue
            seen.add(result.share_key)
            inventory.valid.append(
                ParsedUrl(
                    line_no=line_no,
                    raw=stripped,
                    canonical_url=result.canonical_url,
                    share_key=result.share_key,
                )
            )

    return inventory
