from __future__ import annotations

import pytest

from febbox_extractor.html_extract import ExtractedTitle
from febbox_extractor.records import RecordError, build_unmatched_share
from febbox_extractor.urls import ParsedUrl
from febbox_extractor.worker_contract import (
    ELIGIBLE_REASON,
    RECORD_FIELDS,
    SHARE_URL_RE,
)


def parsed(key: str = "abc123") -> ParsedUrl:
    return ParsedUrl(
        line_no=1,
        raw=f"https://www.febbox.com/share/{key}",
        canonical_url=f"https://www.febbox.com/share/{key}",
        share_key=key,
    )


def extracted(**overrides) -> ExtractedTitle:
    base = ExtractedTitle(
        cleaned_title="Mr. India",
        source_name="Mr. India (1987) Shared by ShowBox",
        uploader="ShowBox",
        year=1987,
        evidence="json_ld",
    )
    return ExtractedTitle(**{**base.__dict__, **overrides})


def test_record_matches_the_worker_contract() -> None:
    record = build_unmatched_share(parsed(), extracted())
    assert tuple(record.keys()) == RECORD_FIELDS
    assert record == {
        "source_id": None,
        "source_name": "Mr. India (1987) Shared by ShowBox",
        "cleaned_title": "Mr. India",
        "uploader": "ShowBox",
        "share_url": "https://www.febbox.com/share/abc123",
        "share_key": "abc123",
        "reason": ELIGIBLE_REASON,
    }
    assert ELIGIBLE_REASON == "tmdb_not_identified_no_api_key"
    assert SHARE_URL_RE.fullmatch(record["share_url"])


def test_record_without_year_or_uploader() -> None:
    record = build_unmatched_share(
        parsed(),
        ExtractedTitle(
            cleaned_title="Some Movie",
            source_name="Some Movie",
            uploader=None,
            year=None,
            evidence="og_title",
        ),
    )
    assert record["source_name"] == "Some Movie"
    assert record["cleaned_title"] == "Some Movie"
    assert record["uploader"] is None
    assert record["source_id"] is None


def test_non_canonical_url_is_rejected() -> None:
    bad = ParsedUrl(
        line_no=1,
        raw="http://febbox.com/share/abc123",
        canonical_url="http://febbox.com/share/abc123",
        share_key="abc123",
    )
    with pytest.raises(RecordError):
        build_unmatched_share(bad, extracted())


def test_invalid_key_is_rejected() -> None:
    bad = ParsedUrl(
        line_no=1,
        raw="https://www.febbox.com/share/bad key",
        canonical_url="https://www.febbox.com/share/bad key",
        share_key="bad key",
    )
    with pytest.raises(RecordError):
        build_unmatched_share(bad, extracted())


@pytest.mark.parametrize("field", ["cleaned_title", "source_name"])
def test_empty_text_is_rejected(field: str) -> None:
    with pytest.raises(RecordError):
        build_unmatched_share(parsed(), extracted(**{field: "   "}))
