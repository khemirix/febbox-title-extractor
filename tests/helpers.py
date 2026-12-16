"""Shared offline fakes. No test opens a socket or touches Supabase."""

from __future__ import annotations

import io
import json
import logging
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence

import requests

from febbox_extractor.config import Config
from febbox_extractor.http_client import FetchError, Page
from febbox_extractor.logging_utils import JsonFormatter
from febbox_extractor.supabase_client import InsertOutcome


class FakeResponse:
    def __init__(
        self,
        status_code: int = 200,
        *,
        headers: Optional[Mapping[str, str]] = None,
        content: bytes = b"",
        json_data: Any = None,
        url: str = "https://www.febbox.com/share/test",
    ) -> None:
        self.status_code = status_code
        self.headers = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
        self.content = content
        self._json_data = json_data
        self.url = url

    def json(self) -> Any:
        if self._json_data is None:
            raise ValueError("response has no JSON body")
        return self._json_data

    def close(self) -> None:  # requests.Response compatibility
        pass


class RecordingSession:
    """A requests.Session stand-in driven by a handler."""

    def __init__(self, handler: Callable[..., FakeResponse]) -> None:
        self.handler = handler
        self.calls: List[Dict[str, Any]] = []

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        timeout: tuple[float, float],
        params: Optional[Mapping[str, str]] = None,
        data: Optional[bytes] = None,
    ) -> FakeResponse:
        call = {
            "method": method,
            "url": url,
            "headers": dict(headers),
            "timeout": timeout,
            "params": dict(params or {}),
            "data": data,
        }
        self.calls.append(call)
        return self.handler(method, url, headers, params, data)


class FakeTransport:
    """Transport that returns queued RawResponses or raises queued errors."""

    def __init__(self, items: Sequence[Any]) -> None:
        self.items = list(items)
        self.calls: List[Dict[str, Any]] = []

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        timeout: tuple[float, float],
        allow_redirects: bool,
    ):
        self.calls.append(
            {
                "method": method,
                "url": url,
                "headers": dict(headers),
                "timeout": timeout,
                "allow_redirects": allow_redirects,
            }
        )
        if not self.items:
            raise AssertionError("FakeTransport ran out of queued responses")
        item = self.items.pop(0)
        if isinstance(item, Exception):
            if isinstance(item, requests.Timeout):
                raise FetchError("timeout", retryable=True, detail=type(item).__name__) from item
            if isinstance(item, requests.ConnectionError):
                raise FetchError(
                    "network_error", retryable=True, detail=type(item).__name__
                ) from item
            if isinstance(item, requests.RequestException):
                raise FetchError(
                    "network_error", retryable=True, detail=type(item).__name__
                ) from item
            raise item
        if callable(item):
            return item(url)
        return item


class FakePageFetcher:
    def __init__(self, pages: Sequence[Any]) -> None:
        self.pages = list(pages)
        self.calls: List[str] = []

    def fetch(self, url: str) -> Page:
        self.calls.append(url)
        if not self.pages:
            raise AssertionError(f"FakePageFetcher ran out of pages for {url}")
        item = self.pages.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class FakeStore:
    def __init__(
        self,
        *,
        existing: Optional[set[str]] = None,
        outcomes: Optional[Sequence[Any]] = None,
    ) -> None:
        self.existing = set(existing or set())
        self.outcomes = list(outcomes or [])
        self.lookup_calls: List[List[str]] = []
        self.inserted: List[Mapping[str, Any]] = []
        self.insert_calls = 0

    def existing_keys(self, keys: Sequence[str]) -> set[str]:
        self.lookup_calls.append(list(keys))
        return {key for key in keys if key in self.existing}

    def insert(self, record: Mapping[str, Any]) -> InsertOutcome:
        self.insert_calls += 1
        self.inserted.append(dict(record))
        if self.outcomes:
            item = self.outcomes.pop(0)
            if isinstance(item, Exception):
                raise item
            return item
        return InsertOutcome(status="inserted", share_key=str(record["share_key"]), row_id=1)


def make_page(
    html: str,
    *,
    url: str = "https://www.febbox.com/share/test",
    final_url: Optional[str] = None,
    status: int = 200,
    content_type: str = "text/html; charset=utf-8",
    attempts: int = 1,
    retries: int = 0,
    rate_limits: int = 0,
    redirects: int = 0,
    duration_ms: int = 10,
) -> Page:
    return Page(
        url=url,
        final_url=final_url or url,
        status=status,
        headers={},
        text=html,
        content_type=content_type,
        attempts=attempts,
        retries=retries,
        rate_limits=rate_limits,
        redirects=redirects,
        duration_ms=duration_ms,
    )


def make_config(tmp_path: Path, urls_text: str = "", **overrides: Any) -> Config:
    urls_file = Path(overrides.pop("urls_file", tmp_path / "urls.txt"))
    urls_file.parent.mkdir(parents=True, exist_ok=True)
    urls_file.write_text(urls_text, encoding="utf-8", newline="")
    base = Config(
        supabase_url="https://example.supabase.co",
        supabase_key="test-secret-key",
        urls_file=urls_file,
        dry_run=False,
        max_urls_per_run=25,
        max_attempts_per_run=100,
        max_run_seconds=480.0,
        request_timeout=5.0,
        connect_timeout=2.0,
        max_retries=1,
        backoff_base=0.01,
        backoff_max=0.05,
        min_request_interval=0.0,
        max_redirects=3,
        max_html_bytes=2_000_000,
        max_retry_after=5.0,
    )
    return replace(base, **overrides)


def make_logger(name: str = "test.extractor") -> tuple[logging.Logger, io.StringIO]:
    stream = io.StringIO()
    logger = logging.getLogger(name)
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter())
    logger.addHandler(handler)
    return logger, stream


def log_events(stream: io.StringIO) -> List[Dict[str, Any]]:
    events = []
    for line in stream.getvalue().splitlines():
        line = line.strip()
        if not line:
            continue
        events.append(json.loads(line))
    return events
