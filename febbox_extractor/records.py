"""Build the exact public.unmatched_shares payload.

The database owns ``id`` and ``created_at``. The extractor sends only the
columns below and always uses the worker's existing eligible reason.
"""

from __future__ import annotations

from typing import Any, Dict

from .html_extract import ExtractedTitle
from .urls import ParsedUrl
from .worker_contract import (
    ELIGIBLE_REASON,
    RECORD_FIELDS,
    SHARE_KEY_RE,
    SHARE_URL_RE,
)


class RecordError(ValueError):
    """Raised when a record would violate the worker's contract."""


def build_unmatched_share(parsed: ParsedUrl, extracted: ExtractedTitle) -> Dict[str, Any]:
    if not SHARE_URL_RE.fullmatch(parsed.canonical_url):
        raise RecordError(f"non-canonical share_url: {parsed.canonical_url!r}")
    if not SHARE_KEY_RE.fullmatch(parsed.share_key):
        raise RecordError(f"invalid share_key: {parsed.share_key!r}")
    if not extracted.cleaned_title.strip():
        raise RecordError("cleaned_title is empty")
    if not extracted.source_name.strip():
        raise RecordError("source_name is empty")

    record: Dict[str, Any] = {
        "source_id": None,
        "source_name": extracted.source_name,
        "cleaned_title": extracted.cleaned_title,
        "uploader": extracted.uploader,
        "share_url": parsed.canonical_url,
        "share_key": parsed.share_key,
        "reason": ELIGIBLE_REASON,
    }

    if tuple(record.keys()) != RECORD_FIELDS:
        raise RecordError("record fields drifted from the worker contract")
    return record
