from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from febbox_extractor.config import Config, mask_secret, redact_url
from febbox_extractor.logging_utils import redact_text, safe_url_for_log


def test_defaults_from_empty_environment() -> None:
    config = Config.from_env({})
    assert config.supabase_url == ""
    assert config.supabase_key == ""
    assert config.urls_file == Path("urls.txt")
    assert config.dry_run is False
    assert config.max_urls_per_run == 25
    assert config.max_attempts_per_run == 100
    assert config.max_run_seconds == 480.0
    assert config.request_timeout == 20.0
    assert config.connect_timeout == 10.0
    assert config.max_retries == 3
    assert config.min_request_interval == 1.0
    assert config.max_redirects == 5
    assert config.max_html_bytes == 2_000_000
    assert config.log_level == "INFO"


def test_environment_overrides_and_normalization() -> None:
    config = Config.from_env(
        {
            "SUPABASE_URL": "https://example.supabase.co/",
            "SUPABASE_SECRET_KEY": " sb_secret_abc ",
            "URLS_FILE": "data/urls.txt",
            "DRY_RUN": "true",
            "MAX_URLS_PER_RUN": "10",
            "MAX_ATTEMPTS_PER_RUN": "20",
            "MAX_RUN_SECONDS": "120",
            "REQUEST_TIMEOUT": "5",
            "CONNECT_TIMEOUT": "3",
            "MAX_RETRIES": "2",
            "BACKOFF_BASE": "0.5",
            "BACKOFF_MAX": "4",
            "MIN_REQUEST_INTERVAL": "0.25",
            "MAX_REDIRECTS": "2",
            "MAX_HTML_BYTES": "500000",
            "USER_AGENT": "Custom/2.0",
            "LOG_LEVEL": "debug",
        }
    )
    assert config.supabase_url == "https://example.supabase.co"
    assert config.supabase_key == "sb_secret_abc"
    assert config.urls_file == Path("data/urls.txt")
    assert config.dry_run is True
    assert config.max_urls_per_run == 10
    assert config.max_attempts_per_run == 20
    assert config.max_run_seconds == 120.0
    assert config.request_timeout == 5.0
    assert config.connect_timeout == 3.0
    assert config.max_retries == 2
    assert config.backoff_base == 0.5
    assert config.backoff_max == 4.0
    assert config.min_request_interval == 0.25
    assert config.max_redirects == 2
    assert config.max_html_bytes == 500000
    assert config.user_agent == "Custom/2.0"
    assert config.log_level == "DEBUG"


def test_mode_dry_run_alias() -> None:
    assert Config.from_env({"MODE": "dry_run"}).dry_run is True
    assert Config.from_env({"MODE": "run"}).dry_run is False
    assert Config.from_env({"DRY_RUN": "yes"}).dry_run is True
    assert Config.from_env({"DRY_RUN": "on"}).dry_run is True
    assert Config.from_env({"DRY_RUN": "1"}).dry_run is True
    assert Config.from_env({"DRY_RUN": "false"}).dry_run is False


def test_values_are_clamped_to_safe_bounds() -> None:
    config = Config.from_env(
        {
            "MAX_URLS_PER_RUN": "999999",
            "MAX_ATTEMPTS_PER_RUN": "999999",
            "MAX_RUN_SECONDS": "999999",
            "MAX_RETRIES": "-5",
            "MAX_HTML_BYTES": "1",
            "MIN_REQUEST_INTERVAL": "999",
        }
    )
    assert config.max_urls_per_run == 10_000
    assert config.max_attempts_per_run == 20_000
    assert config.max_run_seconds == 21_000.0
    assert config.max_retries == 0
    assert config.max_html_bytes == 100_000
    assert config.min_request_interval == 10.0


def test_high_volume_values_are_accepted() -> None:
    config = Config.from_env(
        {
            "DRY_RUN": "true",
            "MAX_URLS_PER_RUN": "5000",
            "MAX_ATTEMPTS_PER_RUN": "5000",
            "MAX_RUN_SECONDS": "17400",
            "MIN_REQUEST_INTERVAL": "1.0",
        }
    )
    assert config.max_urls_per_run == 5000
    assert config.max_attempts_per_run == 5000
    assert config.max_run_seconds == 17400.0
    assert config.min_request_interval == 1.0
    config.validate()


@pytest.mark.parametrize("value", ["abc", "1.5", ""])
def test_invalid_integer_is_rejected(value: str) -> None:
    if value == "":
        # Empty means "use the default" by design.
        assert Config.from_env({"MAX_URLS_PER_RUN": value}).max_urls_per_run == 25
        return
    with pytest.raises(ValueError):
        Config.from_env({"MAX_URLS_PER_RUN": value})


def test_invalid_float_is_rejected() -> None:
    with pytest.raises(ValueError):
        Config.from_env({"REQUEST_TIMEOUT": "soon"})


def test_validate_requires_supabase_unless_dry_run() -> None:
    with pytest.raises(ValueError, match="SUPABASE_URL"):
        Config.from_env({}).validate()
    with pytest.raises(ValueError, match="SUPABASE_SECRET_KEY"):
        Config.from_env({"SUPABASE_URL": "https://example.supabase.co"}).validate()

    dry = Config.from_env({"DRY_RUN": "true"})
    dry.validate()


def test_validate_rejects_bad_bounds() -> None:
    base = Config.from_env(
        {"SUPABASE_URL": "https://example.supabase.co", "SUPABASE_SECRET_KEY": "key"}
    )
    with pytest.raises(ValueError):
        replace(base, supabase_url="example.supabase.co").validate()
    with pytest.raises(ValueError):
        replace(base, log_level="TRACE").validate()
    with pytest.raises(ValueError):
        replace(base, max_run_seconds=1).validate()
    with pytest.raises(ValueError):
        replace(base, max_urls_per_run=10_001).validate()
    with pytest.raises(ValueError):
        replace(base, max_attempts_per_run=20_001).validate()
    with pytest.raises(ValueError):
        replace(base, max_run_seconds=21_001).validate()
    with pytest.raises(ValueError):
        replace(base, backoff_base=0).validate()
    with pytest.raises(ValueError):
        replace(base, backoff_max=0.1).validate()


def test_public_dict_never_contains_the_secret() -> None:
    config = Config.from_env(
        {
            "SUPABASE_URL": "https://example.supabase.co",
            "SUPABASE_SECRET_KEY": "sb_secret_super_secret",
            "DRY_RUN": "true",
        }
    )
    public = config.public_dict()
    assert public["supabase_key"] == "***"
    assert "sb_secret_super_secret" not in str(public)
    assert public["max_run_seconds"] == 480.0


def test_mask_secret() -> None:
    assert mask_secret(None) == "(unset)"
    assert mask_secret("") == "(unset)"
    assert mask_secret("abc") == "***"


def test_redact_url_masks_credentials_and_caps_length() -> None:
    assert redact_url("https://x.test/a?api_key=secret&b=1") == "https://x.test/a?api_key=***&b=1"
    assert redact_url("https://x.test/a?token=abc#frag") == "https://x.test/a?token=***#frag"
    assert redact_url("https://x.test/a?x=1") == "https://x.test/a?x=1"
    assert len(redact_url("https://x.test/" + "a" * 1000)) == 500
    assert redact_url("") == ""


def test_log_redaction_covers_common_secret_shapes() -> None:
    text = (
        "key=sb_secret_abcdef123456 "
        "auth=Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.signature123 "
        "api_key=plainvalue"
    )
    redacted = redact_text(text)
    assert "sb_secret_abcdef123456" not in redacted
    assert "eyJhbGciOiJIUzI1NiJ9" not in redacted
    assert "plainvalue" not in redacted


def test_safe_url_for_log_masks_query_values() -> None:
    assert safe_url_for_log("https://x.test/a?token=abc&x=1") == "https://x.test/a?token=***&x=1"
    assert safe_url_for_log("") == ""
    assert len(safe_url_for_log("https://x.test/" + "a" * 1000)) == 500
