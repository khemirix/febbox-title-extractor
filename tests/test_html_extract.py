from __future__ import annotations

import pytest

from febbox_extractor.html_extract import ExtractionError, extract_page_title


def html(head: str, body: str = "") -> str:
    return f"<!doctype html><html><head>{head}</head><body>{body}</body></html>"


def test_jsonld_movie_with_compatible_og_year_and_uploader() -> None:
    page = html(
        """
        <script type="application/ld+json">
        {"@context": "https://schema.org", "@type": "Movie", "name": "Mr. India"}
        </script>
        <meta property="og:title" content="Mr. India (1987) Shared by ShowBox">
        """
    )
    extracted = extract_page_title(page)
    assert extracted.cleaned_title == "Mr. India"
    assert extracted.year == 1987
    assert extracted.uploader == "ShowBox"
    assert extracted.source_name == "Mr. India (1987) Shared by ShowBox"
    assert extracted.evidence == "json_ld"


def test_jsonld_graph_and_tvseries() -> None:
    page = html(
        """
        <script type="application/ld+json">
        {
          "@context": "https://schema.org",
          "@graph": [
            {"@type": "WebSite", "name": "FebBox"},
            {"@type": "TVSeries", "name": "Dark"}
          ]
        }
        </script>
        """
    )
    extracted = extract_page_title(page)
    assert extracted.cleaned_title == "Dark"
    assert extracted.evidence == "json_ld"


def test_next_data_share_title_and_uploader() -> None:
    page = html(
        """
        <script id="__NEXT_DATA__" type="application/json">
        {"props": {"pageProps": {"share": {"title": "The Matrix", "uploader": "Neo"}}}}
        </script>
        """
    )
    extracted = extract_page_title(page)
    assert extracted.cleaned_title == "The Matrix"
    assert extracted.uploader == "Neo"
    assert extracted.source_name == "The Matrix Shared by Neo"
    assert extracted.evidence == "next_data_share"


def test_og_title_with_entities_and_year() -> None:
    page = html('<meta property="og:title" content="Tom &amp; Jerry (2021) Shared by CartoonHub">')
    extracted = extract_page_title(page)
    assert extracted.cleaned_title == "Tom & Jerry"
    assert extracted.year == 2021
    assert extracted.uploader == "CartoonHub"
    assert extracted.source_name == "Tom & Jerry (2021) Shared by CartoonHub"


def test_twitter_title_fallback() -> None:
    page = html('<meta name="twitter:title" content="Fear Factor: House of Fear">')
    extracted = extract_page_title(page)
    assert extracted.cleaned_title == "Fear Factor: House of Fear"
    assert extracted.evidence == "twitter_title"


def test_html_title_fallback_strips_site_suffix() -> None:
    page = html("<title>Some Real Movie | FebBox</title>")
    extracted = extract_page_title(page)
    assert extracted.cleaned_title == "Some Real Movie"
    assert extracted.evidence == "html_title"


def test_html_title_fallback_strips_site_prefix() -> None:
    page = html("<title>FebBox - Some Real Movie</title>")
    extracted = extract_page_title(page)
    assert extracted.cleaned_title == "Some Real Movie"


def test_share_meta_title_has_high_priority() -> None:
    page = html(
        '<meta property="share:title" content="Priority Title">'
        '<meta property="og:title" content="Other Title">'
    )
    extracted = extract_page_title(page)
    assert extracted.cleaned_title == "Priority Title"
    assert extracted.evidence == "share_meta_title"


def test_uploader_from_description() -> None:
    page = html(
        '<meta property="og:title" content="Some Movie">'
        '<meta property="og:description" content="Shared by ShowBox on FebBox">'
    )
    extracted = extract_page_title(page)
    assert extracted.cleaned_title == "Some Movie"
    assert extracted.uploader == "ShowBox"
    assert extracted.source_name == "Some Movie Shared by ShowBox"


def test_year_without_uploader() -> None:
    page = html('<meta property="og:title" content="Mr. India (1987)">')
    extracted = extract_page_title(page)
    assert extracted.cleaned_title == "Mr. India"
    assert extracted.year == 1987
    assert extracted.uploader is None
    assert extracted.source_name == "Mr. India (1987)"


def test_uploader_that_equals_title_is_dropped() -> None:
    page = html('<meta property="og:title" content="ShowBox Shared by ShowBox">')
    extracted = extract_page_title(page)
    assert extracted.cleaned_title == "ShowBox"
    assert extracted.uploader is None


def test_invalid_jsonld_is_ignored() -> None:
    page = html(
        '<script type="application/ld+json">{not json}</script>'
        '<meta property="og:title" content="Fallback Title">'
    )
    extracted = extract_page_title(page)
    assert extracted.cleaned_title == "Fallback Title"
    assert extracted.evidence == "og_title"


@pytest.mark.parametrize(
    ("title", "code"),
    [
        ("FebBox", "generic_title"),
        ("FebBox - Watch movies online", "generic_title"),
        ("Login", "generic_title"),
        ("Sign in", "generic_title"),
        ("404", "generic_title"),
        ("404 Not Found", "generic_title"),
        ("Page not found", "generic_title"),
        ("Access denied", "generic_title"),
        ("Untitled", "generic_title"),
        ("Home", "generic_title"),
        ("Share not found", "generic_title"),
        ("Service Unavailable", "generic_title"),
        ("Watch Free", "generic_title"),
        ("Something Went Wrong", "generic_title"),
        ("This page could not be found", "generic_title"),
        ("Just a moment...", "cloudflare_challenge"),
        ("Attention Required! | Cloudflare", "cloudflare_challenge"),
    ],
)
def test_generic_and_error_titles_are_rejected(title: str, code: str) -> None:
    with pytest.raises(ExtractionError) as excinfo:
        extract_page_title(html(f"<title>{title}</title>"))
    assert excinfo.value.code == code


def test_cloudflare_marker_is_rejected() -> None:
    page = html("<title>Checking</title>", body="__cf_chl_tk=abc")
    with pytest.raises(ExtractionError) as excinfo:
        extract_page_title(page)
    assert excinfo.value.code == "cloudflare_challenge"


def test_filename_only_title_is_rejected() -> None:
    with pytest.raises(ExtractionError) as excinfo:
        extract_page_title(html("<title>Movie.2020.1080p.WEB-DL.mkv</title>"))
    assert excinfo.value.code == "filename_only"


def test_release_tag_title_is_rejected() -> None:
    with pytest.raises(ExtractionError) as excinfo:
        extract_page_title(html("<title>Some Movie 2160p HDR</title>"))
    assert excinfo.value.code == "filename_only"


def test_url_title_is_rejected() -> None:
    with pytest.raises(ExtractionError) as excinfo:
        extract_page_title(html('<meta property="og:title" content="https://example.com/x">'))
    assert excinfo.value.code == "url_title"


def test_title_too_long_is_rejected() -> None:
    with pytest.raises(ExtractionError) as excinfo:
        extract_page_title(html(f'<meta property="og:title" content="{"A" * 350}">'))
    assert excinfo.value.code == "title_too_long"


def test_conflicting_metadata_is_rejected() -> None:
    page = html(
        '<meta property="og:title" content="Alpha Movie">'
        '<meta name="twitter:title" content="Beta Movie">'
    )
    with pytest.raises(ExtractionError) as excinfo:
        extract_page_title(page)
    assert excinfo.value.code == "conflicting_metadata"


def test_compatible_punctuation_is_not_a_conflict() -> None:
    page = html(
        '<meta property="og:title" content="Mr. India (1987)">'
        '<meta name="twitter:title" content="Mr India">'
    )
    extracted = extract_page_title(page)
    assert extracted.cleaned_title == "Mr. India"


def test_empty_response_is_rejected() -> None:
    for value in ("", "   ", "\n\t"):
        with pytest.raises(ExtractionError) as excinfo:
            extract_page_title(value)
        assert excinfo.value.code == "empty_response"


def test_binary_content_type_is_rejected() -> None:
    with pytest.raises(ExtractionError) as excinfo:
        extract_page_title("<html></html>", content_type="image/png")
    assert excinfo.value.code == "invalid_content_type"


def test_login_redirect_is_rejected() -> None:
    with pytest.raises(ExtractionError) as excinfo:
        extract_page_title(
            html('<meta property="og:title" content="Real Title">'),
            final_url="https://www.febbox.com/login",
        )
    assert excinfo.value.code == "login_page"


def test_non_html_response_is_rejected() -> None:
    for value in ("not html at all", "<html"):
        with pytest.raises(ExtractionError) as excinfo:
            extract_page_title(value)
        assert excinfo.value.code == "invalid_html"


def test_meta_title_without_html_tag_is_accepted() -> None:
    extracted = extract_page_title('<meta property="og:title" content="Standalone Title">')
    assert extracted.cleaned_title == "Standalone Title"


def test_name_meta_title_is_used_last() -> None:
    page = html('<meta name="title" content="Named Meta Title">')
    extracted = extract_page_title(page)
    assert extracted.cleaned_title == "Named Meta Title"
    assert extracted.evidence == "meta_title"


def test_uploader_with_spaces_and_punctuation() -> None:
    page = html('<meta property="og:title" content="Some Movie Shared by John.Doe_42">')
    extracted = extract_page_title(page)
    assert extracted.uploader == "John.Doe_42"


def test_uploader_is_capped() -> None:
    uploader = "A" * 120
    page = html(f'<meta property="og:title" content="Some Movie Shared by {uploader}">')
    extracted = extract_page_title(page)
    assert extracted.uploader is not None
    assert len(extracted.uploader) <= 80


def test_title_is_cleaned_of_whitespace_and_nbsp() -> None:
    page = html('<meta property="og:title" content="  Some\u00a0\u00a0Movie  ">')
    extracted = extract_page_title(page)
    assert extracted.cleaned_title == "Some Movie"


def test_no_title_metadata() -> None:
    with pytest.raises(ExtractionError) as excinfo:
        extract_page_title(html("<meta name='description' content='nothing useful'>"))
    assert excinfo.value.code == "no_title_metadata"
