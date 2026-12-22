"""Entry point: read urls.txt, extract titles, insert eligible rows.

The run is deliberately boring and bounded:

* at most ``MAX_URLS_PER_RUN`` URLs are fetched;
* at most ``MAX_ATTEMPTS_PER_RUN`` URL attempts are made;
* the run stops before ``MAX_RUN_SECONDS`` to stay inside the job timeout;
* URLs already present in unmatched_shares or febbox_shares are skipped;
* inserts rely on unique constraints and the cross-table trigger, so reruns
  never create duplicates and never modify existing rows.
"""

from __future__ import annotations

import logging
import os
import sys
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .config import Config
from .html_extract import ExtractionError, extract_page_title
from .http_client import (
    FetchError,
    Page,
    PageFetcher,
    RateLimiter,
    RequestsTransport,
    RetryPolicy,
)
from .logging_utils import configure_logging, safe_url_for_log
from .records import RecordError, build_unmatched_share
from .supabase_client import InsertOutcome, SupabaseError, SupabaseStore
from .urls import ParsedUrl, read_urls

_SCAN_FACTOR = 4
# Caps the dedup-lookup window. Keep it bounded (Supabase lookup is chunked),
# but large enough to support high-volume runs (e.g. 5000 URLs/run).
_LOOKUP_LIMIT = 10_000


class RunFailed(Exception):
    """A fatal, run-level failure (configuration, auth, database outage)."""

    def __init__(self, code: str, detail: Optional[str] = None) -> None:
        super().__init__(code)
        self.code = code
        self.detail = detail


@dataclass
class RunSummary:
    status: str = "ok"
    urls_total_lines: int = 0
    urls_comments: int = 0
    urls_empty: int = 0
    urls_duplicate_lines: int = 0
    urls_valid: int = 0
    urls_invalid: int = 0
    skipped_existing: int = 0
    batch_size: int = 0
    attempted: int = 0
    fetched: int = 0
    extracted: int = 0
    inserted: int = 0
    duplicates: int = 0
    skipped_processed: int = 0
    dry_run: int = 0
    failed_fetch: int = 0
    failed_extract: int = 0
    failed_record: int = 0
    failed_insert: int = 0
    retries: int = 0
    rate_limits: int = 0
    duration_ms: int = 0
    errors: Dict[str, int] = field(default_factory=dict)

    def add_error(self, code: str) -> None:
        self.errors[code] = self.errors.get(code, 0) + 1

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def select_window(
    valid: Sequence[ParsedUrl],
    run_number: int,
    limit: int,
    scan_factor: int = _SCAN_FACTOR,
) -> Tuple[List[ParsedUrl], int]:
    """Return the bounded rotating window for this run and its offset.

    The rotation offset advances by one full batch per run, so appended URLs
    and URLs that previously failed are eventually reached without keeping a
    cursor on disk. The window is capped so the batched Supabase lookup
    (``in.(...)``) and the per-run work stay short.
    """
    if not valid or limit <= 0:
        return [], 0
    offset = (max(0, int(run_number)) * limit) % len(valid)
    rotated = list(valid[offset:]) + list(valid[:offset])
    window_size = min(len(rotated), max(limit, limit * max(1, scan_factor)), _LOOKUP_LIMIT)
    return rotated[:window_size], offset


def select_batch(
    valid: Sequence[ParsedUrl],
    existing_keys: set[str],
    run_number: int,
    limit: int,
    scan_factor: int = _SCAN_FACTOR,
) -> Tuple[List[ParsedUrl], int]:
    """Choose up to ``limit`` pending URLs from the rotating window."""
    window, offset = select_window(valid, run_number, limit, scan_factor)
    pending = [item for item in window if item.share_key not in existing_keys]
    return pending[:limit], offset


def _log(logger: logging.Logger, event: str, level: int = logging.INFO, **fields: Any) -> None:
    logger.log(level, event, extra={"event": event, **fields})


def _sum_fetch_stats(summary: RunSummary, attempts: int, retries: int, rate_limits: int) -> None:
    summary.retries += max(0, retries)
    summary.rate_limits += max(0, rate_limits)


def run(
    config: Config,
    *,
    logger: logging.Logger,
    fetcher: PageFetcher,
    store: Optional[SupabaseStore] = None,
    run_number: int = 0,
    clock=time.monotonic,
) -> RunSummary:
    started = clock()
    summary = RunSummary()

    if not config.dry_run and store is None:
        raise RunFailed("store_missing", "SupabaseStore is required unless DRY_RUN is enabled")

    try:
        inventory = read_urls(config.urls_file)
    except FileNotFoundError as exc:
        raise RunFailed("urls_file_missing", str(config.urls_file)) from exc
    except OSError as exc:
        raise RunFailed("urls_file_unreadable", type(exc).__name__) from exc

    summary.urls_total_lines = inventory.total_lines
    summary.urls_comments = inventory.comments
    summary.urls_empty = inventory.empty
    summary.urls_duplicate_lines = inventory.duplicates
    summary.urls_valid = len(inventory.valid)
    summary.urls_invalid = len(inventory.invalid)

    _log(
        logger,
        "urls_read",
        urls_total_lines=inventory.total_lines,
        urls_comments=inventory.comments,
        urls_empty=inventory.empty,
        urls_duplicate_lines=inventory.duplicates,
        urls_valid=len(inventory.valid),
        urls_invalid=len(inventory.invalid),
    )
    for invalid in inventory.invalid:
        _log(
            logger,
            "url_invalid",
            level=logging.WARNING,
            line_no=invalid.line_no,
            raw=safe_url_for_log(invalid.raw),
            error=invalid.error,
        )
        summary.add_error(invalid.error)

    if not inventory.valid:
        summary.status = "idle"
        summary.duration_ms = int((clock() - started) * 1000)
        _log(logger, "run_summary", **summary.to_dict())
        return summary

    existing: set[str] = set()
    window, offset = select_window(
        inventory.valid,
        run_number=run_number,
        limit=config.max_urls_per_run,
    )
    if store is not None and not config.dry_run:
        try:
            existing = store.existing_keys([item.share_key for item in window])
        except SupabaseError as exc:
            _log(
                logger,
                "supabase_lookup_failed",
                level=logging.ERROR,
                error=exc.code,
                status=exc.status,
                fatal=exc.fatal,
                attempts=exc.attempts,
                detail=exc.detail,
            )
            if exc.fatal:
                raise RunFailed("supabase_lookup_failed", exc.code) from exc
            # A transient lookup failure is safe: the unique constraints and
            # the cross-table trigger still prevent duplicates.

    summary.skipped_existing = len(
        [item for item in window if item.share_key in existing]
    )

    batch = [
        item for item in window if item.share_key not in existing
    ][: config.max_urls_per_run]
    summary.batch_size = len(batch)
    _log(
        logger,
        "batch_selected",
        run_number=run_number,
        rotation_offset=offset,
        batch_size=len(batch),
        skipped_existing=summary.skipped_existing,
        dry_run=config.dry_run,
    )

    if not batch:
        summary.status = "idle"
        summary.duration_ms = int((clock() - started) * 1000)
        _log(logger, "run_summary", **summary.to_dict())
        return summary

    for item in batch:
        if summary.attempted >= config.max_attempts_per_run:
            _log(logger, "run_attempt_limit_reached", limit=config.max_attempts_per_run)
            break
        elapsed = clock() - started
        if elapsed >= config.max_run_seconds:
            _log(
                logger,
                "run_deadline_reached",
                limit_seconds=config.max_run_seconds,
                elapsed_seconds=round(elapsed, 2),
            )
            break

        summary.attempted += 1
        _log(
            logger,
            "url_start",
            line_no=item.line_no,
            share_key=item.share_key,
            share_url=item.canonical_url,
        )

        try:
            page: Page = fetcher.fetch(item.canonical_url)
        except FetchError as exc:
            _sum_fetch_stats(summary, exc.attempts, exc.retries, exc.rate_limits)
            summary.failed_fetch += 1
            summary.add_error(exc.code)
            _log(
                logger,
                "fetch_failed",
                level=logging.WARNING,
                line_no=item.line_no,
                share_key=item.share_key,
                error=exc.code,
                status=exc.status,
                retryable=exc.retryable,
                attempts=exc.attempts,
                retries=exc.retries,
                rate_limits=exc.rate_limits,
                detail=exc.detail,
            )
            continue

        _sum_fetch_stats(summary, page.attempts, page.retries, page.rate_limits)
        summary.fetched += 1
        _log(
            logger,
            "fetch_ok",
            line_no=item.line_no,
            share_key=item.share_key,
            status=page.status,
            final_url=safe_url_for_log(page.final_url),
            content_type=page.content_type,
            bytes=len(page.text.encode("utf-8", errors="replace")),
            redirects=page.redirects,
            attempts=page.attempts,
            retries=page.retries,
            rate_limits=page.rate_limits,
            duration_ms=page.duration_ms,
        )

        try:
            extracted = extract_page_title(
                page.text,
                final_url=page.final_url,
                content_type=page.content_type,
            )
        except ExtractionError as exc:
            summary.failed_extract += 1
            summary.add_error(exc.code)
            _log(
                logger,
                "extract_failed",
                level=logging.WARNING,
                line_no=item.line_no,
                share_key=item.share_key,
                error=exc.code,
                detail=exc.detail,
            )
            continue

        summary.extracted += 1
        _log(
            logger,
            "extract_ok",
            line_no=item.line_no,
            share_key=item.share_key,
            cleaned_title=extracted.cleaned_title,
            uploader=extracted.uploader,
            year=extracted.year,
            evidence=extracted.evidence,
            source_name=extracted.source_name,
        )

        try:
            record = build_unmatched_share(item, extracted)
        except RecordError as exc:
            summary.failed_record += 1
            summary.add_error("record_error")
            _log(
                logger,
                "record_failed",
                level=logging.ERROR,
                line_no=item.line_no,
                share_key=item.share_key,
                error=str(exc),
            )
            continue

        if config.dry_run:
            summary.dry_run += 1
            _log(
                logger,
                "dry_run_insert",
                line_no=item.line_no,
                share_key=item.share_key,
                record=record,
            )
            continue

        assert store is not None
        try:
            outcome: InsertOutcome = store.insert(record)
        except SupabaseError as exc:
            summary.failed_insert += 1
            summary.add_error(exc.code)
            _log(
                logger,
                "insert_failed",
                level=logging.ERROR,
                line_no=item.line_no,
                share_key=item.share_key,
                error=exc.code,
                status=exc.status,
                fatal=exc.fatal,
                attempts=exc.attempts,
                detail=exc.detail,
            )
            if exc.fatal:
                raise RunFailed("supabase_insert_failed", exc.code) from exc
            continue

        if outcome.status == "inserted":
            summary.inserted += 1
            _log(
                logger,
                "insert_ok",
                line_no=item.line_no,
                share_key=item.share_key,
                row_id=outcome.row_id,
            )
        elif outcome.status == "duplicate":
            summary.duplicates += 1
            _log(
                logger,
                "insert_duplicate",
                line_no=item.line_no,
                share_key=item.share_key,
            )
        elif outcome.status == "cross_table_duplicate":
            summary.skipped_processed += 1
            _log(
                logger,
                "insert_skipped_processed",
                line_no=item.line_no,
                share_key=item.share_key,
            )
        else:  # defensive: unknown outcomes are treated as failures
            summary.failed_insert += 1
            summary.add_error("unknown_insert_outcome")
            _log(
                logger,
                "insert_failed",
                level=logging.ERROR,
                line_no=item.line_no,
                share_key=item.share_key,
                error="unknown_insert_outcome",
                detail=outcome.status,
            )

    if (
        summary.failed_fetch
        or summary.failed_extract
        or summary.failed_record
        or summary.failed_insert
    ):
        summary.status = "partial"
    else:
        summary.status = "ok"
    summary.duration_ms = int((clock() - started) * 1000)
    _log(logger, "run_summary", **summary.to_dict())
    return summary


def _run_number() -> int:
    raw = (os.environ.get("GITHUB_RUN_NUMBER") or "").strip()
    if raw.isdigit():
        return int(raw)
    # Local runs rotate every 15 minutes so repeated manual runs do not
    # hammer the same failing URL forever.
    return int(time.time() // 900)


def build_fetcher(config: Config, logger: logging.Logger) -> PageFetcher:
    return PageFetcher(
        RequestsTransport(max_bytes=config.max_html_bytes),
        rate_limiter=RateLimiter(config.min_request_interval),
        retry_policy=RetryPolicy(
            max_retries=config.max_retries,
            base=config.backoff_base,
            max_delay=config.backoff_max,
            max_retry_after=config.max_retry_after,
        ),
        max_redirects=config.max_redirects,
        request_timeout=config.request_timeout,
        connect_timeout=config.connect_timeout,
        user_agent=config.user_agent,
        logger=logger,
    )


def build_store(config: Config, logger: logging.Logger) -> SupabaseStore:
    return SupabaseStore(
        config.supabase_url,
        config.supabase_key,
        request_timeout=config.request_timeout,
        connect_timeout=config.connect_timeout,
        retry_policy=RetryPolicy(
            max_retries=config.max_retries,
            base=config.backoff_base,
            max_delay=config.backoff_max,
            max_retry_after=config.max_retry_after,
        ),
        logger=logger,
    )


def main(argv: Optional[Sequence[str]] = None) -> int:
    try:
        config = Config.from_env()
        config.validate()
    except Exception as exc:
        logger = configure_logging("INFO")
        _log(
            logger,
            "config_invalid",
            level=logging.ERROR,
            error=type(exc).__name__,
            detail=str(exc),
        )
        return 2

    logger = configure_logging(config.log_level)
    run_number = _run_number()
    _log(
        logger,
        "run_start",
        config=config.public_dict(),
        run_number=run_number,
    )

    try:
        summary = run(
            config,
            logger=logger,
            fetcher=build_fetcher(config, logger),
            store=None if config.dry_run else build_store(config, logger),
            run_number=run_number,
        )
    except RunFailed as exc:
        _log(
            logger,
            "run_failed",
            level=logging.ERROR,
            error=exc.code,
            detail=exc.detail,
        )
        return 1
    except Exception as exc:  # never leak a traceback with secrets to stdout
        logger.exception("run_crashed", extra={"event": "run_crashed", "error": type(exc).__name__})
        return 1

    _log(
        logger,
        "run_complete",
        status=summary.status,
        inserted=summary.inserted,
        duplicates=summary.duplicates,
        skipped_processed=summary.skipped_processed,
        failed_fetch=summary.failed_fetch,
        failed_extract=summary.failed_extract,
        failed_insert=summary.failed_insert,
        duration_ms=summary.duration_ms,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
