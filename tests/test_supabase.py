from __future__ import annotations

import json
from typing import Any, Mapping, Optional

import pytest
import requests

from febbox_extractor.http_client import RetryPolicy
from febbox_extractor.supabase_client import (
    InsertOutcome,
    SupabaseError,
    SupabaseStore,
)
from febbox_extractor.worker_contract import ELIGIBLE_REASON

from tests.helpers import FakeResponse, RecordingSession, make_logger

URL = "https://example.supabase.co"
KEY = "sb_secret_test_key_123456789"


def json_response(status: int, payload: Any, headers: Optional[Mapping[str, str]] = None) -> FakeResponse:
    return FakeResponse(
        status,
        headers=headers,
        content=json.dumps(payload).encode("utf-8"),
        json_data=payload,
    )


def make_store(handler, *, max_retries: int = 0, key: str = KEY):
    session = RecordingSession(handler)
    logger, stream = make_logger()
    sleeps: list[float] = []
    store = SupabaseStore(
        URL,
        key,
        session=session,
        request_timeout=5.0,
        connect_timeout=2.0,
        retry_policy=RetryPolicy(
            max_retries=max_retries,
            base=1.0,
            max_delay=30.0,
            max_retry_after=60.0,
            jitter=False,
        ),
        logger=logger,
        sleep=sleeps.append,
        random_fn=lambda: 0.0,
    )
    return store, session, sleeps, stream


def record(**overrides: Any) -> dict[str, Any]:
    base = {
        "source_id": None,
        "source_name": "Mr. India (1987) Shared by ShowBox",
        "cleaned_title": "Mr. India",
        "uploader": "ShowBox",
        "share_url": "https://www.febbox.com/share/abc123",
        "share_key": "abc123",
        "reason": ELIGIBLE_REASON,
    }
    base.update(overrides)
    return base


def test_constructor_requires_url_and_key() -> None:
    with pytest.raises(ValueError):
        SupabaseStore("", KEY)
    with pytest.raises(ValueError):
        SupabaseStore(URL, "")


def test_existing_keys_queries_both_tables_and_unions() -> None:
    def handler(method, url, headers, params, data):
        if url.endswith("/unmatched_shares"):
            return json_response(200, [{"share_key": "a"}, {"share_key": "b"}])
        return json_response(200, [{"share_key": "b"}, {"share_key": "c"}])

    store, session, _, _ = make_store(handler)
    found = store.existing_keys(["a", "b", "c", "a", "bad key", "../x"])

    assert found == {"a", "b", "c"}
    assert len(session.calls) == 2
    assert session.calls[0]["method"] == "GET"
    assert session.calls[0]["url"] == f"{URL}/rest/v1/unmatched_shares"
    assert session.calls[0]["params"] == {
        "select": "share_key",
        "share_key": "in.(a,b,c)",
    }
    assert session.calls[1]["url"] == f"{URL}/rest/v1/febbox_shares"
    assert session.calls[0]["headers"]["apikey"] == KEY
    assert session.calls[0]["headers"]["Authorization"] == f"Bearer {KEY}"


def test_existing_keys_is_chunked() -> None:
    def handler(method, url, headers, params, data):
        return json_response(200, [])

    store, session, _, _ = make_store(handler)
    keys = [f"k{i}" for i in range(150)]
    assert store.existing_keys(keys) == set()
    assert len(session.calls) == 4
    filters = [call["params"]["share_key"] for call in session.calls]
    assert filters[0].count(",") == 99
    assert filters[2].count(",") == 49


def test_existing_keys_with_no_valid_keys_makes_no_calls() -> None:
    def handler(method, url, headers, params, data):
        raise AssertionError("no HTTP call expected")

    store, session, _, _ = make_store(handler)
    assert store.existing_keys([]) == set()
    assert store.existing_keys(["bad key", "../x", ""]) == set()
    assert session.calls == []


def test_lookup_non_array_is_fatal() -> None:
    def handler(method, url, headers, params, data):
        return json_response(200, {"not": "an array"})

    store, _, _, _ = make_store(handler)
    with pytest.raises(SupabaseError) as excinfo:
        store.existing_keys(["a"])
    assert excinfo.value.code == "invalid_response"
    assert excinfo.value.fatal is True


def test_lookup_invalid_json_is_fatal() -> None:
    def handler(method, url, headers, params, data):
        return FakeResponse(200, content=b"<html>not json</html>")

    store, _, _, _ = make_store(handler)
    with pytest.raises(SupabaseError) as excinfo:
        store.existing_keys(["a"])
    assert excinfo.value.code == "invalid_json"
    assert excinfo.value.fatal is True


def test_lookup_404_is_fatal() -> None:
    def handler(method, url, headers, params, data):
        return json_response(404, {"message": "relation does not exist"})

    store, _, _, _ = make_store(handler)
    with pytest.raises(SupabaseError) as excinfo:
        store.existing_keys(["a"])
    assert excinfo.value.code == "not_found"
    assert excinfo.value.fatal is True


def test_lookup_5xx_retries_then_succeeds() -> None:
    responses = [
        json_response(500, {"message": "boom"}),
        json_response(200, []),
        json_response(200, []),
    ]

    def handler(method, url, headers, params, data):
        return responses.pop(0)

    store, session, sleeps, _ = make_store(handler, max_retries=1)
    assert store.existing_keys(["a"]) == set()
    assert len(session.calls) == 3  # one failed lookup, one retry, one febbox lookup
    assert sleeps == [1.0]


def test_insert_success_returns_row_id_and_sends_contract_payload() -> None:
    def handler(method, url, headers, params, data):
        return json_response(201, [{"id": 42}])

    store, session, _, _ = make_store(handler)
    outcome = store.insert(record())

    assert outcome == InsertOutcome(status="inserted", share_key="abc123", row_id=42)
    call = session.calls[0]
    assert call["method"] == "POST"
    assert call["url"] == f"{URL}/rest/v1/unmatched_shares"
    assert "resolution=ignore-duplicates" in call["headers"]["Prefer"]
    assert "return=representation" in call["headers"]["Prefer"]
    assert json.loads(call["data"]) == record()
    assert call["headers"]["apikey"] == KEY


def test_insert_empty_representation_is_a_duplicate() -> None:
    def handler(method, url, headers, params, data):
        return json_response(201, [])

    store, _, _, _ = make_store(handler)
    outcome = store.insert(record())
    assert outcome.status == "duplicate"
    assert outcome.share_key == "abc123"


def test_insert_409_is_a_duplicate() -> None:
    def handler(method, url, headers, params, data):
        return json_response(409, {"code": "23505", "message": "duplicate key value"})

    store, _, _, _ = make_store(handler)
    assert store.insert(record()).status == "duplicate"


def test_insert_cross_table_trigger_is_classified() -> None:
    def handler(method, url, headers, params, data):
        return json_response(
            400,
            {
                "code": "P0001",
                "message": "Share already exists in febbox_shares (url=x key=abc123)",
            },
        )

    store, _, _, _ = make_store(handler)
    assert store.insert(record()).status == "cross_table_duplicate"


def test_insert_other_trigger_error_is_nonfatal_row_error() -> None:
    def handler(method, url, headers, params, data):
        return json_response(400, {"code": "P0001", "message": "some other trigger"})

    store, _, _, _ = make_store(handler)
    with pytest.raises(SupabaseError) as excinfo:
        store.insert(record())
    assert excinfo.value.code == "request_rejected"
    assert excinfo.value.fatal is False


def test_insert_check_constraint_is_nonfatal() -> None:
    def handler(method, url, headers, params, data):
        return json_response(400, {"code": "23514", "message": "check constraint"})

    store, _, _, _ = make_store(handler)
    with pytest.raises(SupabaseError) as excinfo:
        store.insert(record())
    assert excinfo.value.code == "request_rejected"
    assert excinfo.value.fatal is False


def test_insert_auth_error_is_fatal_and_not_retried() -> None:
    def handler(method, url, headers, params, data):
        return json_response(401, {"code": "401", "message": "invalid api key"})

    store, session, sleeps, _ = make_store(handler, max_retries=3)
    with pytest.raises(SupabaseError) as excinfo:
        store.insert(record())
    assert excinfo.value.code == "auth_error"
    assert excinfo.value.fatal is True
    assert len(session.calls) == 1
    assert sleeps == []


def test_insert_404_is_fatal() -> None:
    def handler(method, url, headers, params, data):
        return json_response(404, {"message": "relation does not exist"})

    store, _, _, _ = make_store(handler)
    with pytest.raises(SupabaseError) as excinfo:
        store.insert(record())
    assert excinfo.value.code == "not_found"
    assert excinfo.value.fatal is True


def test_insert_5xx_retries_then_succeeds() -> None:
    responses = [json_response(503, {"message": "unavailable"}), json_response(201, [{"id": 7}])]

    def handler(method, url, headers, params, data):
        return responses.pop(0)

    store, session, sleeps, _ = make_store(handler, max_retries=1)
    outcome = store.insert(record())
    assert outcome.row_id == 7
    assert len(session.calls) == 2
    assert sleeps == [1.0]


def test_insert_5xx_exhausts_retries() -> None:
    def handler(method, url, headers, params, data):
        return json_response(503, {"message": "unavailable"})

    store, session, _, _ = make_store(handler, max_retries=1)
    with pytest.raises(SupabaseError) as excinfo:
        store.insert(record())
    assert excinfo.value.code == "server_error"
    assert excinfo.value.retryable is True
    assert excinfo.value.attempts == 2
    assert len(session.calls) == 2


def test_insert_429_uses_retry_after() -> None:
    responses = [
        json_response(429, {"message": "slow down"}, headers={"retry-after": "2"}),
        json_response(201, [{"id": 8}]),
    ]

    def handler(method, url, headers, params, data):
        return responses.pop(0)

    store, _, sleeps, _ = make_store(handler, max_retries=1)
    assert store.insert(record()).row_id == 8
    assert sleeps == [2.0]


def test_insert_timeout_retries_then_reports() -> None:
    calls = {"count": 0}

    def handler(method, url, headers, params, data):
        calls["count"] += 1
        if calls["count"] == 1:
            raise requests.Timeout("slow")
        return json_response(201, [{"id": 9}])

    store, _, sleeps, _ = make_store(handler, max_retries=1)
    assert store.insert(record()).row_id == 9
    assert sleeps == [1.0]

    def always_timeout(method, url, headers, params, data):
        raise requests.Timeout("slow")

    failing, session, _, _ = make_store(always_timeout, max_retries=1)
    with pytest.raises(SupabaseError) as excinfo:
        failing.insert(record())
    assert excinfo.value.code == "timeout"
    assert excinfo.value.retryable is True
    assert excinfo.value.attempts == 2
    assert len(session.calls) == 2


def test_insert_rejects_invalid_contract_before_http() -> None:
    def handler(method, url, headers, params, data):
        raise AssertionError("no HTTP call expected")

    store, session, _, _ = make_store(handler)
    invalid_records = [
        record(share_key="bad key"),
        record(share_url="http://www.febbox.com/share/abc123"),
        record(reason="unidentifiable_name"),
        record(source_name="   "),
    ]
    for item in invalid_records:
        with pytest.raises(SupabaseError):
            store.insert(item)
    assert session.calls == []


def test_insert_non_array_response_is_fatal() -> None:
    def handler(method, url, headers, params, data):
        return json_response(201, {"unexpected": True})

    store, _, _, _ = make_store(handler)
    with pytest.raises(SupabaseError) as excinfo:
        store.insert(record())
    assert excinfo.value.code == "invalid_response"
    assert excinfo.value.fatal is True


def test_secret_is_not_written_to_logs() -> None:
    responses = [json_response(500, {"message": "boom"}), json_response(201, [{"id": 1}])]

    def handler(method, url, headers, params, data):
        return responses.pop(0)

    store, _, _, stream = make_store(handler, max_retries=1)
    store.insert(record())
    output = stream.getvalue()
    assert KEY not in output
    assert "sb_secret_" not in output
    assert "supabase_retry" in output
