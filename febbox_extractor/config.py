"""Environment configuration and secret masking.

All configuration is read from environment variables. The Supabase secret is
never written to disk, committed, or logged.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Optional

DEFAULT_USER_AGENT = (
    "FebBoxTitleExtractor/1.0 "
    "(+https://github.com/khemirix/febbox-title-extractor)"
)

_VALID_LOG_LEVELS = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}


def mask_secret(value: Optional[str]) -> str:
    return "***" if value else "(unset)"


def redact_url(url: str) -> str:
    """Mask credential-bearing query values before logging a URL."""
    if not url:
        return ""
    cleaned = re.sub(
        r"(?i)([?&](?:api_key|apikey|token|access_token|key|secret|password|sig|signature)=)[^&#]*",
        r"\1***",
        str(url),
    )
    return cleaned[:500]


def _env_str(env: Mapping[str, str], name: str, default: str) -> str:
    raw = (env.get(name) or "").strip()
    return raw or default


def _env_int(
    env: Mapping[str, str],
    name: str,
    default: int,
    minimum: int,
    maximum: int,
) -> int:
    raw = (env.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer, got {raw!r}") from exc
    return max(minimum, min(maximum, value))


def _env_float(
    env: Mapping[str, str],
    name: str,
    default: float,
    minimum: float,
    maximum: float,
) -> float:
    raw = (env.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be a number, got {raw!r}") from exc
    return max(minimum, min(maximum, value))


def _env_bool(env: Mapping[str, str], name: str, default: bool = False) -> bool:
    raw = (env.get(name) or "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Config:
    supabase_url: str
    supabase_key: str
    urls_file: Path = Path("urls.txt")
    dry_run: bool = False
    max_urls_per_run: int = 25
    max_attempts_per_run: int = 100
    max_run_seconds: float = 480.0
    request_timeout: float = 20.0
    connect_timeout: float = 10.0
    max_retries: int = 3
    backoff_base: float = 1.0
    backoff_max: float = 30.0
    min_request_interval: float = 1.0
    max_redirects: int = 5
    max_html_bytes: int = 2_000_000
    max_retry_after: float = 60.0
    user_agent: str = DEFAULT_USER_AGENT
    log_level: str = "INFO"

    def validate(self) -> None:
        if not self.dry_run:
            if not self.supabase_url.startswith(("https://", "http://")):
                raise ValueError("SUPABASE_URL must start with https:// or http://")
            if not self.supabase_key:
                raise ValueError("SUPABASE_SECRET_KEY is required")
        if self.supabase_url and not self.supabase_url.startswith(("https://", "http://")):
            raise ValueError("SUPABASE_URL must start with https:// or http://")
        if self.max_urls_per_run < 1 or self.max_urls_per_run > 10_000:
            raise ValueError("MAX_URLS_PER_RUN must be between 1 and 10000")
        if self.max_attempts_per_run < 1 or self.max_attempts_per_run > 20_000:
            raise ValueError("MAX_ATTEMPTS_PER_RUN must be between 1 and 20000")
        if self.max_run_seconds < 30 or self.max_run_seconds > 21_000:
            raise ValueError("MAX_RUN_SECONDS must be between 30 and 21000")
        if self.request_timeout < 1 or self.request_timeout > 120:
            raise ValueError("REQUEST_TIMEOUT must be between 1 and 120 seconds")
        if self.connect_timeout < 1 or self.connect_timeout > 60:
            raise ValueError("CONNECT_TIMEOUT must be between 1 and 60 seconds")
        if self.max_retries < 0 or self.max_retries > 8:
            raise ValueError("MAX_RETRIES must be between 0 and 8")
        if self.backoff_base <= 0:
            raise ValueError("BACKOFF_BASE must be positive")
        if self.backoff_max < self.backoff_base:
            raise ValueError("BACKOFF_MAX must be >= BACKOFF_BASE")
        if self.min_request_interval < 0 or self.min_request_interval > 10:
            raise ValueError("MIN_REQUEST_INTERVAL must be between 0 and 10 seconds")
        if self.max_redirects < 0 or self.max_redirects > 10:
            raise ValueError("MAX_REDIRECTS must be between 0 and 10")
        if self.max_html_bytes < 100_000 or self.max_html_bytes > 10_000_000:
            raise ValueError("MAX_HTML_BYTES must be between 100000 and 10000000")
        if self.log_level not in _VALID_LOG_LEVELS:
            raise ValueError(f"LOG_LEVEL must be one of {sorted(_VALID_LOG_LEVELS)}")

    def public_dict(self) -> dict:
        """A log-safe representation. Never includes the secret value."""
        return {
            "urls_file": str(self.urls_file),
            "dry_run": self.dry_run,
            "max_urls_per_run": self.max_urls_per_run,
            "max_attempts_per_run": self.max_attempts_per_run,
            "max_run_seconds": self.max_run_seconds,
            "request_timeout": self.request_timeout,
            "connect_timeout": self.connect_timeout,
            "max_retries": self.max_retries,
            "backoff_base": self.backoff_base,
            "backoff_max": self.backoff_max,
            "min_request_interval": self.min_request_interval,
            "max_redirects": self.max_redirects,
            "max_html_bytes": self.max_html_bytes,
            "max_retry_after": self.max_retry_after,
            "user_agent": self.user_agent,
            "log_level": self.log_level,
            "supabase_url": redact_url(self.supabase_url),
            "supabase_key": mask_secret(self.supabase_key),
        }

    @classmethod
    def from_env(cls, env: Optional[Mapping[str, str]] = None) -> "Config":
        env = os.environ if env is None else env
        mode = (env.get("MODE") or "").strip().lower()
        dry_run = _env_bool(env, "DRY_RUN", mode == "dry_run")
        log_level = (env.get("LOG_LEVEL") or "INFO").strip().upper()

        urls_raw = (env.get("URLS_FILE") or "urls.txt").strip() or "urls.txt"

        return cls(
            supabase_url=(env.get("SUPABASE_URL") or "").strip().rstrip("/"),
            supabase_key=(env.get("SUPABASE_SECRET_KEY") or "").strip(),
            urls_file=Path(urls_raw),
            dry_run=dry_run,
            max_urls_per_run=_env_int(env, "MAX_URLS_PER_RUN", 25, 1, 10_000),
            max_attempts_per_run=_env_int(env, "MAX_ATTEMPTS_PER_RUN", 100, 1, 20_000),
            max_run_seconds=_env_float(env, "MAX_RUN_SECONDS", 480.0, 30.0, 21_000.0),
            request_timeout=_env_float(env, "REQUEST_TIMEOUT", 20.0, 1.0, 120.0),
            connect_timeout=_env_float(env, "CONNECT_TIMEOUT", 10.0, 1.0, 60.0),
            max_retries=_env_int(env, "MAX_RETRIES", 3, 0, 8),
            backoff_base=_env_float(env, "BACKOFF_BASE", 1.0, 0.1, 10.0),
            backoff_max=_env_float(env, "BACKOFF_MAX", 30.0, 1.0, 120.0),
            min_request_interval=_env_float(env, "MIN_REQUEST_INTERVAL", 1.0, 0.0, 10.0),
            max_redirects=_env_int(env, "MAX_REDIRECTS", 5, 0, 10),
            max_html_bytes=_env_int(env, "MAX_HTML_BYTES", 2_000_000, 100_000, 10_000_000),
            max_retry_after=_env_float(env, "MAX_RETRY_AFTER", 60.0, 0.0, 300.0),
            user_agent=_env_str(env, "USER_AGENT", DEFAULT_USER_AGENT),
            log_level=log_level,
        )
