from __future__ import annotations

from pathlib import Path

import pytest

from febbox_extractor.urls import (
    UrlInventory,
    parse_febbox_share_url,
    read_urls,
)
from febbox_extractor.worker_contract import SHARE_URL_RE


@pytest.mark.parametrize(
    ("raw", "key"),
    [
        ("https://www.febbox.com/share/abc123", "abc123"),
        ("http://www.febbox.com/share/abc123", "abc123"),
        ("https://febbox.com/share/abc123", "abc123"),
        ("http://febbox.com/share/abc123/", "abc123"),
        ("//www.febbox.com/share/abc123", "abc123"),
        ("www.febbox.com/share/abc123", "abc123"),
        ("febbox.com/share/abc123", "abc123"),
        ("HTTPS://WWW.FEBBOX.COM/share/AbC-_9", "AbC-_9"),
        ("  https://www.febbox.com/share/abc123  ", "abc123"),
        ("https://www.febbox.com/share/abc123?foo=bar", "abc123"),
        ("https://www.febbox.com/share/abc123?foo=bar#frag", "abc123"),
        ("https://www.febbox.com/share/abc123#frag", "abc123"),
        ("https://www.febbox.com./share/abc123", "abc123"),
        ("https://www.febbox.com/share/abc%2D123", "abc-123"),
        ("https://www.febbox.com/share/abc_123-xyz", "abc_123-xyz"),
        # FebCloud is an accepted input alias, but canonical output stays FebBox.
        ("https://www.febcloud.com/share/abc123", "abc123"),
        ("http://www.febcloud.com/share/abc123", "abc123"),
        ("https://febcloud.com/share/abc123", "abc123"),
        ("http://febcloud.com/share/abc123/", "abc123"),
        ("//www.febcloud.com/share/abc123", "abc123"),
        ("www.febcloud.com/share/abc123", "abc123"),
        ("febcloud.com/share/abc123", "abc123"),
        ("https://www.febcloud.com/share/abc123?foo=bar#frag", "abc123"),
        ("https://www.febcloud.com./share/abc123", "abc123"),
    ],
)
def test_valid_variants_canonicalize(raw: str, key: str) -> None:
    result = parse_febbox_share_url(raw)
    assert result.ok is True
    assert result.share_key == key
    assert result.canonical_url == f"https://www.febbox.com/share/{key}"
    assert SHARE_URL_RE.fullmatch(result.canonical_url or "")


@pytest.mark.parametrize(
    "raw",
    [
        None,
        "",
        "   ",
        "\ufeff",
        "ftp://www.febbox.com/share/abc",
        "javascript:alert(1)",
        "https://evil.com/share/abc",
        "https://www.febbox.com.evil.com/share/abc",
        "https://evilfebbox.com/share/abc",
        "https://www.febcloud.com.evil.com/share/abc123",
        "https://evilfebcloud.com/share/abc123",
        "https://www.febbox.com/share/",
        "https://www.febbox.com/share/abc/extra",
        "https://www.febbox.com/share/ab%2Fcd",
        "https://www.febbox.com/share/abc def",
        "https://www.febbox.com/share/abc!",
        "https://www.febbox.com/share/abc\"def",
        "https://www.febbox.com/other/abc",
        "https://www.febbox.com/share/" + "a" * 200,
        "https://user:pass@www.febbox.com/share/abc",
        "https://www.febbox.com:8443/share/abc",
        "https://www.febbox.com/share/abc\nnext",
        "https://www.febbox.com/share/abc?x=1\n",
        "febbox.com",
        "www.febbox.com",
        "febcloud.com",
        "www.febcloud.com",
        "https://www.febbox.com/share/abc\\def",
        "https://www.febbox.com/share/abc/../../etc/passwd",
        "https://www.febbox.com/share/abc%00def",
    ],
)
def test_invalid_variants_are_rejected(raw: str | None) -> None:
    result = parse_febbox_share_url(raw)
    assert result.ok is False
    assert result.error
    assert result.canonical_url is None
    assert result.share_key is None


def test_parse_error_codes_are_specific() -> None:
    assert parse_febbox_share_url("").error == "empty"
    assert parse_febbox_share_url("ftp://x/share/a").error == "unsupported_scheme"
    assert parse_febbox_share_url("https://evil.com/share/a").error == "invalid_host"
    assert parse_febbox_share_url("https://www.febbox.com/share/").error == "invalid_path"
    assert parse_febbox_share_url("https://www.febbox.com/share/a/b").error == "invalid_path"
    assert parse_febbox_share_url("https://u:p@www.febbox.com/share/a").error == "userinfo_not_allowed"
    assert parse_febbox_share_url("https://www.febbox.com:8443/share/a").error == "invalid_port"


def test_read_urls_ignores_blanks_comments_and_dedupes(tmp_path: Path) -> None:
    path = tmp_path / "urls.txt"
    path.write_text(
        "\ufeff# comment\n"
        "\n"
        "   \t \n"
        "  # indented comment\n"
        "https://www.febbox.com/share/one\n"
        "http://febbox.com/share/one/\n"
        "https://www.febbox.com/share/one?x=1\n"
        "https://www.febbox.com/share/two?utm=abc\n"
        "https://example.com/share/bad\n"
        "not a url\n",
        encoding="utf-8",
        newline="",
    )

    inventory = read_urls(path)

    assert inventory.total_lines == 10
    assert inventory.comments == 2
    assert inventory.empty == 2
    assert inventory.duplicates == 2
    assert [item.share_key for item in inventory.valid] == ["one", "two"]
    assert [item.canonical_url for item in inventory.valid] == [
        "https://www.febbox.com/share/one",
        "https://www.febbox.com/share/two",
    ]
    assert [item.line_no for item in inventory.valid] == [5, 8]
    assert len(inventory.invalid) == 2
    assert [item.line_no for item in inventory.invalid] == [9, 10]
    assert inventory.invalid[0].error == "invalid_host"


def test_read_urls_never_modifies_the_file(tmp_path: Path) -> None:
    path = tmp_path / "urls.txt"
    original = (
        "# keep me\n"
        "https://www.febbox.com/share/abc\n"
        "garbage\n"
    ).encode("utf-8")
    path.write_bytes(original)

    read_urls(path)

    assert path.read_bytes() == original


def test_appended_urls_are_discovered(tmp_path: Path) -> None:
    path = tmp_path / "urls.txt"
    path.write_text("https://www.febbox.com/share/first\n", encoding="utf-8")
    first = read_urls(path)
    assert [item.share_key for item in first.valid] == ["first"]

    with path.open("a", encoding="utf-8", newline="") as handle:
        handle.write("https://www.febbox.com/share/second\n")

    second = read_urls(path)
    assert [item.share_key for item in second.valid] == ["first", "second"]


def test_missing_file_raises(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        read_urls(tmp_path / "does-not-exist.txt")


def test_inventory_defaults_are_empty() -> None:
    inventory = UrlInventory()
    assert inventory.valid == []
    assert inventory.invalid == []
    assert inventory.total_lines == 0
