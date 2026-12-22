from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
import requests

from febbox_extractor.http_client import (
    FetchError,
    PageFetcher,
    RateLimiter,
    RawResponse,
    RequestsTransport,
    RetryPolicy,
    parse_retry_after,
)


def raw(
    status: int = 200,
    headers: dict[str, str] | None = None,
    content: bytes = b"",
    url: str = "",
    encoding: str | None = "utf-8",
) -> RawResponse:
    return RawResponse(
        status=status,
        headers={k.lower(): v for k, v in (headers or {}).items()},
        content=content,
        url=url,
        encoding=encoding,
    )


def make_fetcher(
    transport,
    *,
    max_retries: int = 1,
    max_redirects: int = 5,
    max_retry_after: float = 30.0,
    sleep=None,
) -> PageFetcher:
    return PageFetcher(
        transport,
        rate_limiter=RateLimiter(0.0),
        retry_policy=RetryPolicy(
            max_retries=max_retries,
            base=1.0,
            max_delay=30.0,
            max_retry_after=max_retry_after,
            jitter=False,
        ),
        max_redirects=max_redirects,
        request_timeout=5.0,
        connect_timeout=2.0,
        user_agent="TestAgent/1.0",
        sleep=sleep or (lambda delay: None),
        clock=lambda: 0.0,
        random_fn=lambda: 0.0,
    )


def test_successful_fetch_returns_page() -> None:
    from tests.helpers import FakeTransport

    transport = FakeTransport(
        [raw(200, {"content-type": "text/html; charset=utf-8"}, b"<html>ok</html>")]
    )
    page = make_fetcher(transport).fetch("https://www.febbox.com/share/a")

    assert page.text == "<html>ok</html>"
    assert page.status == 200
    assert page.attempts == 1
    assert page.retries == 0
    assert page.redirects == 0
    call = transport.calls[0]
    assert call["allow_redirects"] is False
    assert call["method"] == "GET"
    assert call["headers"]["User-Agent"] == "TestAgent/1.0"
    assert "text/html" in call["headers"]["Accept"]
    assert call["timeout"] == (2.0, 5.0)


def test_utf8_default_and_declared_charset() -> None:
    from tests.helpers import FakeTransport

    utf8 = FakeTransport([raw(200, {"content-type": "text/html"}, "café".encode("utf-8"), encoding=None)])
    assert make_fetcher(utf8).fetch("https://www.febbox.com/share/a").text == "café"

    latin1 = FakeTransport(
        [raw(200, {"content-type": "text/html"}, "café".encode("latin-1"), encoding="iso-8859-1")]
    )
    assert make_fetcher(latin1).fetch("https://www.febbox.com/share/a").text == "café"


def test_redirect_is_followed() -> None:
    from tests.helpers import FakeTransport

    transport = FakeTransport(
        [
            raw(302, {"location": "/share/b"}),
            raw(200, {"content-type": "text/html"}, b"<html>ok</html>"),
        ]
    )
    page = make_fetcher(transport).fetch("https://www.febbox.com/share/a")

    assert page.final_url == "https://www.febbox.com/share/b"
    assert page.redirects == 1
    assert len(transport.calls) == 2
    assert transport.calls[1]["url"] == "https://www.febbox.com/share/b"


def test_absolute_redirect_to_subdomain_is_followed() -> None:
    from tests.helpers import FakeTransport

    transport = FakeTransport(
        [
            raw(308, {"location": "https://www2.febbox.com/share/b"}),
            raw(200, {"content-type": "text/html"}, b"ok"),
        ]
    )
    page = make_fetcher(transport).fetch("https://www.febbox.com/share/a")
    assert page.redirects == 1
    assert page.final_url == "https://www2.febbox.com/share/b"


def test_redirect_to_febcloud_is_followed() -> None:
    from tests.helpers import FakeTransport

    transport = FakeTransport(
        [
            raw(301, {"location": "https://www.febcloud.com/share/b"}),
            raw(200, {"content-type": "text/html"}, b"<html>ok</html>"),
        ]
    )
    page = make_fetcher(transport).fetch("https://www.febbox.com/share/a")

    assert page.final_url == "https://www.febcloud.com/share/b"
    assert page.redirects == 1
    assert len(transport.calls) == 2
    assert transport.calls[1]["url"] == "https://www.febcloud.com/share/b"


def test_redirect_to_febcloud_subdomain_is_followed() -> None:
    from tests.helpers import FakeTransport

    transport = FakeTransport(
        [
            raw(302, {"location": "https://dl.febcloud.com/share/b"}),
            raw(200, {"content-type": "text/html"}, b"ok"),
        ]
    )
    page = make_fetcher(transport).fetch("https://www.febbox.com/share/a")
    assert page.redirects == 1
    assert page.final_url == "https://dl.febcloud.com/share/b"


def test_redirect_to_foreign_host_is_rejected() -> None:
    from tests.helpers import FakeTransport

    transport = FakeTransport([raw(302, {"location": "https://evil.com/share/b"})])
    with pytest.raises(FetchError) as excinfo:
        make_fetcher(transport).fetch("https://www.febbox.com/share/a")
    assert excinfo.value.code == "redirect_error"
    assert excinfo.value.status == 302
    assert excinfo.value.retryable is False
    assert len(transport.calls) == 1


def test_redirect_to_lookalike_host_is_rejected() -> None:
    from tests.helpers import FakeTransport

    transport = FakeTransport([raw(302, {"location": "https://febbox.com.evil.com/share/b"})])
    with pytest.raises(FetchError) as excinfo:
        make_fetcher(transport).fetch("https://www.febbox.com/share/a")
    assert excinfo.value.code == "redirect_error"


def test_redirect_to_febcloud_lookalike_host_is_rejected() -> None:
    from tests.helpers import FakeTransport

    transport = FakeTransport([raw(302, {"location": "https://febcloud.com.evil.com/share/b"})])
    with pytest.raises(FetchError) as excinfo:
        make_fetcher(transport).fetch("https://www.febbox.com/share/a")
    assert excinfo.value.code == "redirect_error"
    assert excinfo.value.status == 302
    assert excinfo.value.retryable is False
    assert len(transport.calls) == 1


def test_redirect_loop_is_rejected() -> None:
    from tests.helpers import FakeTransport

    target = "https://www.febbox.com/share/a"
    transport = FakeTransport([raw(302, {"location": target})])
    with pytest.raises(FetchError) as excinfo:
        make_fetcher(transport).fetch(target)
    assert excinfo.value.code == "redirect_loop"


def test_too_many_redirects() -> None:
    from tests.helpers import FakeTransport

    transport = FakeTransport(
        [
            raw(302, {"location": "/share/b"}),
            raw(302, {"location": "/share/c"}),
        ]
    )
    with pytest.raises(FetchError) as excinfo:
        make_fetcher(transport, max_redirects=1).fetch("https://www.febbox.com/share/a")
    assert excinfo.value.code == "too_many_redirects"


def test_redirect_without_location() -> None:
    from tests.helpers import FakeTransport

    transport = FakeTransport([raw(302, {})])
    with pytest.raises(FetchError) as excinfo:
        make_fetcher(transport).fetch("https://www.febbox.com/share/a")
    assert excinfo.value.code == "redirect_error"


def test_403_is_not_retried_or_bypassed() -> None:
    from tests.helpers import FakeTransport

    sleeps: list[float] = []
    transport = FakeTransport([raw(403, content=b"forbidden")])
    with pytest.raises(FetchError) as excinfo:
        make_fetcher(transport, sleep=sleeps.append).fetch("https://www.febbox.com/share/a")
    assert excinfo.value.code == "http_403"
    assert excinfo.value.status == 403
    assert excinfo.value.retryable is False
    assert excinfo.value.attempts == 1
    assert sleeps == []
    assert len(transport.calls) == 1


def test_403_cloudflare_challenge_is_classified() -> None:
    from tests.helpers import FakeTransport

    transport = FakeTransport(
        [raw(403, {"cf-mitigated": "challenge"}, b"<html>challenge</html>")]
    )
    with pytest.raises(FetchError) as excinfo:
        make_fetcher(transport).fetch("https://www.febbox.com/share/a")
    assert excinfo.value.code == "cloudflare_challenge"


def test_200_cloudflare_challenge_is_classified() -> None:
    from tests.helpers import FakeTransport

    transport = FakeTransport(
        [raw(200, {"content-type": "text/html"}, b"<title>Just a moment...</title>")]
    )
    with pytest.raises(FetchError) as excinfo:
        make_fetcher(transport).fetch("https://www.febbox.com/share/a")
    assert excinfo.value.code == "cloudflare_challenge"


def test_429_retries_after_retry_after_header() -> None:
    from tests.helpers import FakeTransport

    sleeps: list[float] = []
    transport = FakeTransport(
        [
            raw(429, {"retry-after": "2"}, b"slow down"),
            raw(200, {"content-type": "text/html"}, b"ok"),
        ]
    )
    page = make_fetcher(transport, max_retries=1, sleep=sleeps.append).fetch(
        "https://www.febbox.com/share/a"
    )
    assert sleeps == [2.0]
    assert page.attempts == 2
    assert page.retries == 1
    assert page.rate_limits == 1


def test_429_retry_after_is_capped() -> None:
    from tests.helpers import FakeTransport

    sleeps: list[float] = []
    transport = FakeTransport(
        [raw(429, {"retry-after": "999"}), raw(200, content=b"ok")]
    )
    make_fetcher(transport, max_retries=1, max_retry_after=5.0, sleep=sleeps.append).fetch(
        "https://www.febbox.com/share/a"
    )
    assert sleeps == [5.0]


def test_429_without_retry_after_uses_backoff() -> None:
    from tests.helpers import FakeTransport

    sleeps: list[float] = []
    transport = FakeTransport([raw(429), raw(200, content=b"ok")])
    make_fetcher(transport, max_retries=1, sleep=sleeps.append).fetch(
        "https://www.febbox.com/share/a"
    )
    assert sleeps == [1.0]


def test_5xx_is_retried_with_exponential_backoff() -> None:
    from tests.helpers import FakeTransport

    sleeps: list[float] = []
    transport = FakeTransport(
        [raw(500), raw(502), raw(200, {"content-type": "text/html"}, b"ok")]
    )
    page = make_fetcher(transport, max_retries=2, sleep=sleeps.append).fetch(
        "https://www.febbox.com/share/a"
    )
    assert sleeps == [1.0, 2.0]
    assert page.attempts == 3
    assert page.retries == 2


def test_5xx_exhausts_retries_with_structured_error() -> None:
    from tests.helpers import FakeTransport

    transport = FakeTransport([raw(503), raw(503)])
    with pytest.raises(FetchError) as excinfo:
        make_fetcher(transport, max_retries=1).fetch("https://www.febbox.com/share/a")
    assert excinfo.value.code == "http_5xx"
    assert excinfo.value.status == 503
    assert excinfo.value.retryable is True
    assert excinfo.value.attempts == 2
    assert excinfo.value.retries == 1


def test_timeout_is_retried_then_reported() -> None:
    from tests.helpers import FakeTransport

    transport = FakeTransport(
        [requests.Timeout("slow"), raw(200, {"content-type": "text/html"}, b"ok")]
    )
    page = make_fetcher(transport, max_retries=1).fetch("https://www.febbox.com/share/a")
    assert page.attempts == 2
    assert page.retries == 1

    failing = FakeTransport([requests.Timeout("slow")])
    with pytest.raises(FetchError) as excinfo:
        make_fetcher(failing, max_retries=0).fetch("https://www.febbox.com/share/a")
    assert excinfo.value.code == "timeout"
    assert excinfo.value.retryable is True


def test_connection_error_is_retried_then_reported() -> None:
    from tests.helpers import FakeTransport

    transport = FakeTransport([requests.ConnectionError("down")])
    with pytest.raises(FetchError) as excinfo:
        make_fetcher(transport, max_retries=0).fetch("https://www.febbox.com/share/a")
    assert excinfo.value.code == "network_error"
    assert excinfo.value.retryable is True


def test_404_and_other_4xx_are_permanent() -> None:
    from tests.helpers import FakeTransport

    for status, code in ((404, "http_404"), (418, "http_4xx"), (400, "http_4xx")):
        transport = FakeTransport([raw(status)])
        with pytest.raises(FetchError) as excinfo:
            make_fetcher(transport).fetch("https://www.febbox.com/share/a")
        assert excinfo.value.code == code
        assert excinfo.value.retryable is False


def test_408_is_retryable() -> None:
    from tests.helpers import FakeTransport

    transport = FakeTransport([raw(408), raw(200, content=b"ok")])
    page = make_fetcher(transport, max_retries=1).fetch("https://www.febbox.com/share/a")
    assert page.attempts == 2


def test_unknown_status_is_reported() -> None:
    from tests.helpers import FakeTransport

    transport = FakeTransport([raw(300)])
    with pytest.raises(FetchError) as excinfo:
        make_fetcher(transport).fetch("https://www.febbox.com/share/a")
    assert excinfo.value.code == "redirect_error"


def test_requests_transport_enforces_max_bytes() -> None:
    class StreamResponse:
        status_code = 200
        headers = {"content-type": "text/html; charset=utf-8"}
        encoding = "utf-8"
        url = "https://www.febbox.com/share/a"

        def iter_content(self, chunk_size: int):
            yield b"x" * 10
            yield b"y" * 10

        def close(self) -> None:
            pass

    class Session:
        def request(self, *args, **kwargs):
            return StreamResponse()

    transport = RequestsTransport(session=Session(), max_bytes=15)
    with pytest.raises(FetchError) as excinfo:
        transport.request(
            "GET",
            "https://www.febbox.com/share/a",
            headers={},
            timeout=(1, 2),
            allow_redirects=False,
        )
    assert excinfo.value.code == "response_too_large"


def test_requests_transport_decodes_and_lowercases_headers() -> None:
    class StreamResponse:
        status_code = 200
        headers = {"Content-Type": "text/html; charset=utf-8"}
        encoding = "utf-8"
        url = "https://www.febbox.com/share/a"

        def iter_content(self, chunk_size: int):
            yield b"<html>ok</html>"

        def close(self) -> None:
            pass

    class Session:
        def request(self, *args, **kwargs):
            return StreamResponse()

    response = RequestsTransport(session=Session()).request(
        "GET",
        "https://www.febbox.com/share/a",
        headers={},
        timeout=(1, 2),
        allow_redirects=False,
    )
    assert response.status == 200
    assert response.headers["content-type"].startswith("text/html")
    assert response.content == b"<html>ok</html>"


def test_rate_limiter_spaces_requests() -> None:
    now = [0.0]
    sleeps: list[float] = []

    def clock() -> float:
        return now[0]

    def sleep(delay: float) -> None:
        sleeps.append(delay)
        now[0] += delay

    limiter = RateLimiter(2.0, clock=clock, sleep=sleep)
    assert limiter.wait() == 0.0
    assert limiter.wait() == 2.0
    assert limiter.wait() == 2.0
    assert sleeps == [2.0, 2.0]


def test_rate_limiter_disabled() -> None:
    limiter = RateLimiter(0.0)
    assert limiter.wait() == 0.0
    assert limiter.wait() == 0.0


def test_retry_policy_delay_and_jitter() -> None:
    policy = RetryPolicy(max_retries=4, base=2.0, max_delay=10.0, jitter=False)
    assert [policy.delay(n) for n in (1, 2, 3, 4, 5)] == [2.0, 4.0, 8.0, 10.0, 10.0]

    jittered = RetryPolicy(base=2.0, max_delay=10.0, jitter=True)
    assert jittered.delay(1, random_fn=lambda: 0.0) == 1.0
    assert jittered.delay(1, random_fn=lambda: 1.0) == 2.0
    assert jittered.delay(2, random_fn=lambda: 0.5) == 3.0


def test_retry_after_delay_is_clamped() -> None:
    policy = RetryPolicy(max_retry_after=5.0)
    assert policy.retry_after_delay(None) is None
    assert policy.retry_after_delay(-1) == 0.0
    assert policy.retry_after_delay(3) == 3.0
    assert policy.retry_after_delay(30) == 5.0


def test_parse_retry_after_variants() -> None:
    assert parse_retry_after("3") == 3.0
    assert parse_retry_after("0") == 0.0
    assert parse_retry_after("-2") == 0.0
    assert parse_retry_after("garbage") is None
    assert parse_retry_after(None) is None

    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    future = (now + timedelta(seconds=30)).strftime("%a, %d %b %Y %H:%M:%S GMT")
    past = (now - timedelta(seconds=30)).strftime("%a, %d %b %Y %H:%M:%S GMT")
    assert parse_retry_after(future, now=now) == pytest.approx(30.0)
    assert parse_retry_after(past, now=now) == 0.0
