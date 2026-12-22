"""HTTP fetching with redirects, rate limiting, retries, and bounded bodies.

The client is intentionally conservative:

* only FebBox-family hosts are accepted (including redirects);
* 403 and Cloudflare challenges are not bypassed;
* 429 and 5xx are retried with exponential backoff and jitter;
* response bodies are capped;
* request headers and cookies are never logged.
"""

from __future__ import annotations

import logging
import random
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Callable, Mapping, Optional, Protocol, Tuple
from urllib.parse import urljoin, urlsplit

import requests

from .logging_utils import safe_url_for_log

_REDIRECT_STATUSES = {301, 302, 303, 307, 308}
_CHALLENGE_SIGNALS = (
    "__cf_chl_",
    "cf-chl-",
    "challenge-platform",
    "<title>just a moment",
    "<title>attention required",
    "checking your browser before accessing",
)
_ALLOWED_REDIRECT_HOST_SUFFIXES = (".febbox.com", ".febcloud.com")
_ALLOWED_REDIRECT_HOSTS = {
    "febbox.com",
    "www.febbox.com",
    "febcloud.com",
    "www.febcloud.com",
}


class FetchError(Exception):
    def __init__(
        self,
        code: str,
        *,
        status: Optional[int] = None,
        retryable: bool = False,
        retry_after: Optional[float] = None,
        detail: Optional[str] = None,
    ) -> None:
        super().__init__(code)
        self.code = code
        self.status = status
        self.retryable = retryable
        self.retry_after = retry_after
        self.detail = detail
        self.attempts = 1
        self.retries = 0
        self.rate_limits = 0


@dataclass(frozen=True)
class RawResponse:
    status: int
    headers: Mapping[str, str]
    content: bytes
    url: str
    encoding: Optional[str] = None


@dataclass(frozen=True)
class Page:
    url: str
    final_url: str
    status: int
    headers: Mapping[str, str]
    text: str
    content_type: str
    attempts: int
    retries: int
    rate_limits: int
    redirects: int
    duration_ms: int


class Transport(Protocol):
    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        timeout: Tuple[float, float],
        allow_redirects: bool,
    ) -> RawResponse:
        ...


class RequestsTransport:
    def __init__(
        self,
        session: Optional[requests.Session] = None,
        max_bytes: int = 2_000_000,
    ) -> None:
        self.session = session or requests.Session()
        self.max_bytes = max_bytes

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        timeout: Tuple[float, float],
        allow_redirects: bool,
    ) -> RawResponse:
        try:
            response = self.session.request(
                method,
                url,
                headers=dict(headers),
                timeout=timeout,
                allow_redirects=allow_redirects,
                stream=True,
            )
        except requests.Timeout as exc:
            raise FetchError("timeout", retryable=True, detail=type(exc).__name__) from exc
        except requests.ConnectionError as exc:
            raise FetchError("network_error", retryable=True, detail=type(exc).__name__) from exc
        except requests.RequestException as exc:
            raise FetchError("network_error", retryable=True, detail=type(exc).__name__) from exc

        try:
            chunks = []
            total = 0
            for chunk in response.iter_content(chunk_size=65536):
                if not chunk:
                    continue
                total += len(chunk)
                if total > self.max_bytes:
                    raise FetchError(
                        "response_too_large",
                        status=response.status_code,
                        retryable=False,
                        detail=f"more than {self.max_bytes} bytes",
                    )
                chunks.append(chunk)
        except FetchError:
            raise
        except requests.RequestException as exc:
            raise FetchError("network_error", retryable=True, detail=type(exc).__name__) from exc
        finally:
            response.close()

        response_headers = {
            str(key).lower(): str(value) for key, value in response.headers.items()
        }
        encoding = response.encoding
        content_type = response_headers.get("content-type", "")
        if "charset=" not in content_type.lower():
            # requests defaults to ISO-8859-1 for text/* without a charset.
            # Modern FebBox responses are UTF-8; prefer it unless declared.
            encoding = "utf-8"

        return RawResponse(
            status=response.status_code,
            headers=response_headers,
            content=b"".join(chunks),
            url=response.url,
            encoding=encoding,
        )


class RateLimiter:
    def __init__(
        self,
        min_interval: float,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.min_interval = max(0.0, float(min_interval))
        self.clock = clock
        self.sleep = sleep
        self._next = 0.0

    def wait(self) -> float:
        if self.min_interval <= 0:
            return 0.0
        now = self.clock()
        delay = max(0.0, self._next - now)
        if delay > 0:
            self.sleep(delay)
        self._next = max(now, self._next) + self.min_interval
        return delay


@dataclass(frozen=True)
class RetryPolicy:
    max_retries: int = 3
    base: float = 1.0
    max_delay: float = 30.0
    max_retry_after: float = 60.0
    jitter: bool = True

    def delay(self, failed_attempt: int, random_fn: Callable[[], float] = random.random) -> float:
        raw = min(self.max_delay, self.base * (2 ** max(0, failed_attempt - 1)))
        if self.jitter:
            raw *= 0.5 + 0.5 * max(0.0, min(1.0, random_fn()))
        return max(0.0, raw)

    def retry_after_delay(self, retry_after: Optional[float]) -> Optional[float]:
        if retry_after is None:
            return None
        return max(0.0, min(float(retry_after), self.max_retry_after))


def parse_retry_after(value: Optional[str], now: Optional[datetime] = None) -> Optional[float]:
    if not value:
        return None
    raw = value.strip()
    try:
        return max(0.0, float(raw))
    except ValueError:
        pass
    try:
        parsed = parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    current = now or datetime.now(timezone.utc)
    return max(0.0, (parsed - current).total_seconds())


def _decode(raw: RawResponse) -> str:
    encoding = raw.encoding or "utf-8"
    try:
        return raw.content.decode(encoding, errors="replace")
    except LookupError:
        return raw.content.decode("utf-8", errors="replace")


def _is_challenge(headers: Mapping[str, str], text: str) -> bool:
    if headers.get("cf-mitigated", "").lower() == "challenge":
        return True
    lower = text[:200_000].lower()
    return any(signal in lower for signal in _CHALLENGE_SIGNALS)


def _allowed_redirect(url: str) -> bool:
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    if parts.scheme.lower() not in {"http", "https"}:
        return False
    if parts.username or parts.password:
        return False
    host = (parts.hostname or "").lower().rstrip(".")
    if host not in _ALLOWED_REDIRECT_HOSTS and not host.endswith(_ALLOWED_REDIRECT_HOST_SUFFIXES):
        return False
    try:
        port = parts.port
    except ValueError:
        return False
    return port is None or port in {80, 443}


class PageFetcher:
    def __init__(
        self,
        transport: Transport,
        *,
        rate_limiter: Optional[RateLimiter] = None,
        retry_policy: Optional[RetryPolicy] = None,
        max_redirects: int = 5,
        request_timeout: float = 20.0,
        connect_timeout: float = 10.0,
        user_agent: str = "FebBoxTitleExtractor/1.0",
        logger: Optional[logging.Logger] = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        random_fn: Callable[[], float] = random.random,
    ) -> None:
        self.transport = transport
        self.rate_limiter = rate_limiter or RateLimiter(0.0)
        self.retry_policy = retry_policy or RetryPolicy()
        self.max_redirects = max(0, int(max_redirects))
        self.request_timeout = request_timeout
        self.connect_timeout = connect_timeout
        self.user_agent = user_agent
        self.logger = logger or logging.getLogger("extractor.http")
        self.sleep = sleep
        self.clock = clock
        self.random_fn = random_fn
        self.headers = {
            "User-Agent": user_agent,
            "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.1",
            "Accept-Language": "en-US,en;q=0.9",
            "Cache-Control": "no-cache",
            "Pragma": "no-cache",
        }

    def fetch(self, url: str) -> Page:
        started = self.clock()
        attempts = 0
        retries = 0
        rate_limits = 0

        while True:
            attempts += 1
            try:
                page = self._fetch_once(url)
            except FetchError as exc:
                if exc.code == "http_429":
                    rate_limits += 1
                if not exc.retryable or attempts > self.retry_policy.max_retries:
                    exc.attempts = attempts
                    exc.retries = retries
                    exc.rate_limits = rate_limits
                    raise

                retry_after = self.retry_policy.retry_after_delay(exc.retry_after)
                delay = retry_after if retry_after is not None else self.retry_policy.delay(
                    attempts, self.random_fn
                )
                self.logger.warning(
                    "http_retry",
                    extra={
                        "event": "http_retry",
                        "url": safe_url_for_log(url),
                        "status": exc.status,
                        "error": exc.code,
                        "attempt": attempts,
                        "delay_seconds": round(delay, 2),
                    },
                )
                self.sleep(delay)
                retries += 1
                continue

            duration_ms = int((self.clock() - started) * 1000)
            return Page(
                url=url,
                final_url=page.final_url,
                status=page.status,
                headers=page.headers,
                text=page.text,
                content_type=page.content_type,
                attempts=attempts,
                retries=retries,
                rate_limits=rate_limits,
                redirects=page.redirects,
                duration_ms=duration_ms,
            )

    def _fetch_once(self, url: str) -> Page:
        current = url
        visited: set[str] = set()
        redirects = 0

        while True:
            if current in visited:
                raise FetchError("redirect_loop", retryable=False)
            visited.add(current)
            self.rate_limiter.wait()

            raw = self.transport.request(
                "GET",
                current,
                headers=self.headers,
                timeout=(self.connect_timeout, self.request_timeout),
                allow_redirects=False,
            )
            status = raw.status

            if status in _REDIRECT_STATUSES:
                location = raw.headers.get("location")
                if not location:
                    raise FetchError("redirect_error", status=status, retryable=False)
                target = urljoin(current, location)
                if not _allowed_redirect(target):
                    raise FetchError(
                        "redirect_error",
                        status=status,
                        retryable=False,
                        detail="redirect target is not an allowed FebBox-family host",
                    )
                if redirects >= self.max_redirects:
                    raise FetchError("too_many_redirects", status=status, retryable=False)
                redirects += 1
                current = target
                continue

            text = _decode(raw)
            content_type = raw.headers.get("content-type", "")

            if status == 200 or 200 <= status < 300:
                if _is_challenge(raw.headers, text):
                    raise FetchError("cloudflare_challenge", status=status, retryable=False)
                return Page(
                    url=url,
                    final_url=raw.url or current,
                    status=status,
                    headers=raw.headers,
                    text=text,
                    content_type=content_type,
                    attempts=1,
                    retries=0,
                    rate_limits=0,
                    redirects=redirects,
                    duration_ms=0,
                )

            if status == 403:
                if _is_challenge(raw.headers, text):
                    raise FetchError("cloudflare_challenge", status=status, retryable=False)
                raise FetchError("http_403", status=status, retryable=False)

            if status == 429:
                raise FetchError(
                    "http_429",
                    status=status,
                    retryable=True,
                    retry_after=parse_retry_after(raw.headers.get("retry-after")),
                )

            if 500 <= status <= 599:
                raise FetchError("http_5xx", status=status, retryable=True)

            if status in {408, 425}:
                raise FetchError("http_timeout", status=status, retryable=True)

            if status == 404:
                raise FetchError("http_404", status=status, retryable=False)

            if 400 <= status < 500:
                raise FetchError("http_4xx", status=status, retryable=False)

            if 300 <= status < 400:
                raise FetchError("redirect_error", status=status, retryable=False)

            raise FetchError("http_error", status=status, retryable=False)
