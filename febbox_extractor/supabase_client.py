"""Minimal PostgREST client for public.unmatched_shares.

Only two operations are exposed:

* ``existing_keys`` — a read-only batched lookup used to skip URLs that were
  already queued or already processed.
* ``insert`` — an insert that relies on the database's unique constraints and
  cross-table trigger for durable deduplication.

The client never issues UPDATE or DELETE and never touches movies,
febbox_shares, worker_state, worker_failures, or tmdb_cache.
"""

from __future__ import annotations

import json
import logging
import random
import time
from dataclasses import dataclass
from typing import Any, Callable, Iterable, List, Mapping, Optional, Protocol, Sequence

import requests

from .http_client import RetryPolicy, parse_retry_after
from .logging_utils import safe_url_for_log
from .worker_contract import ELIGIBLE_REASON, SHARE_KEY_RE, SHARE_URL_RE

_LOOKUP_CHUNK = 100
_INSERT_PREFER = "resolution=ignore-duplicates,return=representation"
_LOOKUP_PREFER = "count=exact"


class SupabaseError(Exception):
    """A Supabase/PostgREST failure with a machine-readable classification."""

    def __init__(
        self,
        code: str,
        *,
        status: Optional[int] = None,
        retryable: bool = False,
        fatal: bool = False,
        detail: Optional[str] = None,
        retry_after: Optional[float] = None,
    ) -> None:
        super().__init__(code)
        self.code = code
        self.status = status
        self.retryable = retryable
        self.fatal = fatal
        self.detail = detail
        self.retry_after = retry_after
        self.attempts = 1


@dataclass(frozen=True)
class InsertOutcome:
    """One of: inserted, duplicate, cross_table_duplicate."""

    status: str
    share_key: str
    row_id: Optional[int] = None


class SessionLike(Protocol):
    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        timeout: tuple[float, float],
        params: Optional[Mapping[str, str]] = None,
        data: Optional[bytes] = None,
    ) -> Any:
        ...


def _in_filter(keys: Sequence[str]) -> str:
    # Share keys are already restricted to [A-Za-z0-9_-], so no quoting is
    # needed. Rejecting anything else happens before this helper is called.
    return "in.(" + ",".join(keys) + ")"


def _json_error(response: Any) -> Mapping[str, Any]:
    try:
        payload = response.json()
    except Exception:
        return {}
    if isinstance(payload, dict):
        return payload
    return {}


class SupabaseStore:
    def __init__(
        self,
        url: str,
        key: str,
        *,
        session: Optional[SessionLike] = None,
        request_timeout: float = 20.0,
        connect_timeout: float = 10.0,
        retry_policy: Optional[RetryPolicy] = None,
        logger: Optional[logging.Logger] = None,
        sleep: Callable[[float], None] = time.sleep,
        random_fn: Optional[Callable[[], float]] = None,
    ) -> None:
        if not url or not key:
            raise ValueError("Supabase URL and key are required")
        self.base_url = url.rstrip("/") + "/rest/v1"
        self.key = key
        self.session = session or requests.Session()
        self.request_timeout = request_timeout
        self.connect_timeout = connect_timeout
        self.retry_policy = retry_policy or RetryPolicy(max_retries=3, base=1.0, max_delay=30.0)
        self.logger = logger or logging.getLogger("extractor.supabase")
        self.sleep = sleep
        self.random_fn = random_fn
        self.headers = {
            "apikey": key,
            "Authorization": f"Bearer {key}",
            "Accept": "application/json",
            "Content-Type": "application/json",
            "X-Client-Info": "febbox-title-extractor/1.0",
        }

    # ------------------------------------------------------------------ read

    def existing_keys(self, keys: Iterable[str]) -> set[str]:
        """Return share keys already present in either queue table.

        A missing or malformed key is ignored; all keys reaching this method
        have already been validated by the URL parser.
        """
        unique: List[str] = []
        seen: set[str] = set()
        for key in keys:
            if key in seen or not SHARE_KEY_RE.fullmatch(key):
                continue
            seen.add(key)
            unique.append(key)

        found: set[str] = set()
        for start in range(0, len(unique), _LOOKUP_CHUNK):
            chunk = unique[start : start + _LOOKUP_CHUNK]
            for table in ("unmatched_shares", "febbox_shares"):
                found.update(self._lookup_table(table, chunk))
        return found

    def _lookup_table(self, table: str, keys: Sequence[str]) -> set[str]:
        params = {"select": "share_key", "share_key": _in_filter(keys)}
        payload = self._request_json(
            "GET",
            f"{self.base_url}/{table}",
            params=params,
            operation=f"lookup_{table}",
        )
        if not isinstance(payload, list):
            raise SupabaseError(
                "invalid_response",
                fatal=True,
                detail=f"{table} lookup did not return a JSON array",
            )
        result: set[str] = set()
        for row in payload:
            if isinstance(row, dict) and isinstance(row.get("share_key"), str):
                result.add(row["share_key"])
        return result

    # ----------------------------------------------------------------- write

    def insert(self, record: Mapping[str, Any]) -> InsertOutcome:
        """Insert one unmatched_shares row, relying on database dedup.

        Returns ``inserted`` when PostgREST reports the new row, ``duplicate``
        when a unique conflict was ignored, and ``cross_table_duplicate`` when
        the existing trigger rejected a URL already present in febbox_shares.
        """
        share_key = str(record.get("share_key") or "")
        share_url = str(record.get("share_url") or "")
        if not SHARE_KEY_RE.fullmatch(share_key):
            raise SupabaseError("invalid_share_key", fatal=True, detail=share_key)
        if not SHARE_URL_RE.fullmatch(share_url):
            raise SupabaseError("invalid_share_url", fatal=True, detail=share_url)
        if record.get("reason") != ELIGIBLE_REASON:
            raise SupabaseError("invalid_reason", fatal=True, detail=str(record.get("reason")))
        if not str(record.get("source_name") or "").strip():
            raise SupabaseError("missing_source_name", fatal=True)

        try:
            payload = self._request_json(
                "POST",
                f"{self.base_url}/unmatched_shares",
                body=dict(record),
                prefer=_INSERT_PREFER,
                operation="insert",
                allow_empty=True,
                share_key=share_key,
            )
        except SupabaseError as exc:
            if exc.code == "duplicate":
                return InsertOutcome(status="duplicate", share_key=share_key)
            if exc.code == "cross_table_duplicate":
                return InsertOutcome(status="cross_table_duplicate", share_key=share_key)
            raise
        if isinstance(payload, list):
            if payload:
                row_id = payload[0].get("id") if isinstance(payload[0], dict) else None
                return InsertOutcome(
                    status="inserted",
                    share_key=share_key,
                    row_id=row_id if isinstance(row_id, int) else None,
                )
            return InsertOutcome(status="duplicate", share_key=share_key)
        raise SupabaseError(
            "invalid_response",
            fatal=True,
            detail="insert did not return a JSON array",
        )

    # --------------------------------------------------------------- request

    def _request_json(
        self,
        method: str,
        url: str,
        *,
        params: Optional[Mapping[str, str]] = None,
        body: Optional[Mapping[str, Any]] = None,
        prefer: Optional[str] = None,
        operation: str,
        allow_empty: bool = False,
        share_key: Optional[str] = None,
    ) -> Any:
        headers = dict(self.headers)
        if prefer:
            headers["Prefer"] = prefer
        data = json.dumps(body).encode("utf-8") if body is not None else None
        attempts = 0

        while True:
            attempts += 1
            try:
                response = self.session.request(
                    method,
                    url,
                    headers=headers,
                    timeout=(self.connect_timeout, self.request_timeout),
                    params=params,
                    data=data,
                )
            except requests.Timeout as exc:
                failure = SupabaseError(
                    "timeout",
                    retryable=True,
                    detail=type(exc).__name__,
                )
            except requests.ConnectionError as exc:
                failure = SupabaseError(
                    "network_error",
                    retryable=True,
                    detail=type(exc).__name__,
                )
            except requests.RequestException as exc:
                failure = SupabaseError(
                    "network_error",
                    retryable=True,
                    detail=type(exc).__name__,
                )
            else:
                try:
                    status = int(response.status_code)
                except Exception:
                    status = 0

                if 200 <= status < 300:
                    if allow_empty and not getattr(response, "content", b""):
                        return []
                    try:
                        return response.json()
                    except Exception as exc:
                        raise SupabaseError(
                            "invalid_json",
                            status=status,
                            fatal=True,
                            detail=type(exc).__name__,
                        ) from exc

                failure = self._classify_response(response, status)

            failure.attempts = attempts
            if not failure.retryable or attempts > self.retry_policy.max_retries:
                raise failure

            retry_after = self.retry_policy.retry_after_delay(failure.retry_after)
            delay = (
                retry_after
                if retry_after is not None
                else self.retry_policy.delay(attempts, self.random_fn or random.random)
            )
            self.logger.warning(
                "supabase_retry",
                extra={
                    "event": "supabase_retry",
                    "operation": operation,
                    "status": failure.status,
                    "error": failure.code,
                    "attempt": attempts,
                    "delay_seconds": round(delay, 2),
                    "share_key": share_key,
                    "url": safe_url_for_log(url),
                },
            )
            self.sleep(delay)

    def _classify_response(self, response: Any, status: int) -> SupabaseError:
        error = _json_error(response)
        code = str(error.get("code") or "")
        message = str(error.get("message") or "")
        detail = str(error.get("details") or "") or message or None

        if status == 409 or code == "23505":
            # A conflict here is an ignored duplicate in practice; PostgREST
            # only returns 409 when ignore-duplicates was not honored.
            return SupabaseError(
                "duplicate",
                status=status,
                fatal=False,
                detail=detail,
            )

        if status == 400 and code == "P0001" and "febbox_shares" in message:
            return SupabaseError(
                "cross_table_duplicate",
                status=status,
                fatal=False,
                detail=detail,
            )

        if status in {401, 403}:
            return SupabaseError(
                "auth_error",
                status=status,
                fatal=True,
                detail=detail,
            )

        if status == 404:
            return SupabaseError(
                "not_found",
                status=status,
                fatal=True,
                detail=detail,
            )

        if status == 429:
            return SupabaseError(
                "rate_limited",
                status=status,
                retryable=True,
                retry_after=parse_retry_after(
                    (getattr(response, "headers", {}) or {}).get("retry-after")
                ),
                detail=detail,
            )

        if 500 <= status <= 599:
            return SupabaseError(
                "server_error",
                status=status,
                retryable=True,
                detail=detail,
            )

        if status in {408, 425}:
            return SupabaseError(
                "timeout",
                status=status,
                retryable=True,
                detail=detail,
            )

        if 400 <= status < 500:
            return SupabaseError(
                "request_rejected",
                status=status,
                fatal=False,
                detail=detail,
            )

        return SupabaseError(
            "unexpected_status",
            status=status,
            fatal=True,
            detail=detail,
        )
