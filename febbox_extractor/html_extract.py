"""Extract a real shared-content title from a FebBox HTML page.

Priority is deliberate:

1. JSON-LD structured data with a content type (Movie/TVSeries/VideoObject).
2. Explicit share-title fields in ``__NEXT_DATA__``.
3. Page-specific meta tags (``og:title``, ``twitter:title``, share-title).
4. The HTML ``<title>`` only as a last resort, and never when it looks generic
   or like a file name.

Generic/error/login/Cloudflare titles are rejected rather than inserted.
"""

from __future__ import annotations

import html as html_lib
import json
import re
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Any, Iterable, List, Optional, Tuple
from urllib.parse import urlsplit

_MAX_TITLE = 300
_MAX_UPLOADER = 80
_MAX_SOURCE_NAME = 500
_MAX_HTML_CHARS = 2_000_000
_MAX_TEXT_CHARS = 200_000

_ALLOWED_JSONLD_TYPES = {
    "movie",
    "tvseries",
    "tvshow",
    "videoobject",
    "creativework",
    "episode",
    "season",
}

_GENERIC_EXACT = {
    "febbox",
    "febbox com",
    "login",
    "log in",
    "sign in",
    "signin",
    "error",
    "not found",
    "404",
    "403",
    "access denied",
    "forbidden",
    "cloudflare",
    "just a moment",
    "attention required",
    "checking your browser",
    "please wait",
    "security check",
    "captcha",
    "untitled",
    "home",
    "watch",
    "download",
    "page not found",
    "share not found",
    "invalid share",
    "content not available",
    "not found",
    "404 not found",
    "403 forbidden",
    "401 unauthorized",
    "unauthorized",
    "500 internal server error",
    "internal server error",
    "service unavailable",
    "bad gateway",
    "gateway timeout",
    "error 404",
    "oops",
}

_GENERIC_CONTAINS = (
    "just a moment",
    "attention required",
    "checking your browser",
    "cloudflare",
    "access denied",
    "page not found",
    "share not found",
    "enable javascript",
    "verify you are human",
    "ddos protection",
    "security check",
    "captcha",
    "watch movies online",
    "watch movies free",
    "watch tv shows",
    "watch series online",
    "stream movies online",
    "download movies",
    "free movies online",
    "watch free",
    "watch online",
    "stream movies",
    "stream tv",
    "stream free",
    "free download",
    "something went wrong",
    "page you are looking for",
    "this page could not be found",
    "content unavailable",
    "video not found",
    "file not found",
    "share has been deleted",
    "link expired",
)

_VIDEO_EXT_RE = re.compile(r"\.(?:mkv|mp4|avi|mov|wmv|m4v|ts|flv)$", re.IGNORECASE)
_RELEASE_TAG_RE = re.compile(
    r"\b(?:480p|720p|1080p|2160p|4k|uhd|hdr|x264|x265|h264|h265|hevc|"
    r"webrip|web[- ]?dl|bluray|brrip|bdrip|dvdrip|hdtv|remux)\b",
    re.IGNORECASE,
)
_SHARED_BY_RE = re.compile(r"\s+Shared\s+by\s+(.+?)\s*$", re.IGNORECASE)
_YEAR_SUFFIX_RE = re.compile(r"\s*[\(\[]((?:19|20)\d{2})[\)\]]\s*$")
_UPLOADER_TEXT_RE = re.compile(
    r"\bShared\s+by\s+([A-Za-z0-9][A-Za-z0-9._@-]{0,79})",
    re.IGNORECASE,
)


class ExtractionError(Exception):
    def __init__(self, code: str, detail: Optional[str] = None) -> None:
        super().__init__(code)
        self.code = code
        self.detail = detail


@dataclass(frozen=True)
class ExtractedTitle:
    cleaned_title: str
    source_name: str
    uploader: Optional[str]
    year: Optional[int]
    evidence: str


@dataclass(frozen=True)
class _Candidate:
    raw_title: str
    priority: int
    evidence: str
    uploader: Optional[str] = None


@dataclass(frozen=True)
class _Prepared:
    cleaned_title: str
    year: Optional[int]
    uploader: Optional[str]
    source_name: str
    evidence: str
    priority: int
    raw_title: str


class _PageParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.meta: dict[str, str] = {}
        self.title_parts: List[str] = []
        self.json_ld: List[str] = []
        self.next_data: str = ""
        self.text_parts: List[str] = []
        self.seen_html = False
        self._in_title = False
        self._in_script = False
        self._script_type = ""
        self._script_id = ""
        self._script_parts: List[str] = []
        self._skip_depth = 0
        self._text_len = 0

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        tag = tag.lower()
        values = {key.lower(): (value or "") for key, value in attrs}
        if tag in {"html", "head", "body"}:
            self.seen_html = True
        if tag == "meta":
            key = (values.get("property") or values.get("name") or "").strip().lower()
            content = values.get("content")
            if key and content is not None:
                self.meta.setdefault(key, content)
        elif tag == "title":
            self._in_title = True
        elif tag == "script":
            self._in_script = True
            self._script_type = (values.get("type") or "").strip().lower()
            self._script_id = (values.get("id") or "").strip().lower()
            self._script_parts = []
        elif tag in {"style", "noscript"}:
            self._skip_depth += 1

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag == "title":
            self._in_title = False
        elif tag == "script":
            if self._in_script:
                raw = "".join(self._script_parts)
                if self._script_type == "application/ld+json":
                    self.json_ld.append(raw)
                elif self._script_id == "__next_data__":
                    self.next_data = raw
            self._in_script = False
            self._script_parts = []
        elif tag in {"style", "noscript"} and self._skip_depth > 0:
            self._skip_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title_parts.append(data)
        elif self._in_script:
            self._script_parts.append(data)
        elif self._skip_depth == 0 and self._text_len < _MAX_TEXT_CHARS:
            self.text_parts.append(data)
            self._text_len += len(data)


def _clean_text(value: Optional[str]) -> str:
    text = html_lib.unescape(value or "")
    text = (
        text.replace("\u00a0", " ")
        .replace("\u200b", "")
        .replace("\ufeff", "")
    )
    text = re.sub(r"<[^>]{0,300}>", " ", text)
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def _strip_site_markers(value: str) -> str:
    text = _clean_text(value)
    text = re.sub(r"^\s*FebBox(?:\.com)?\s*[-–—|:]\s*", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\s*[-–—|:]\s*FebBox(?:\.com)?\s*$", "", text, flags=re.IGNORECASE)
    for pattern in (
        r"\s*[-–—|]\s*Watch(?:\s+.*)?$",
        r"\s*[-–—|]\s*Stream(?:\s+.*)?$",
        r"\s*[-–—|]\s*Download(?:\s+.*)?$",
        r"\s*[-–—|]\s*Free(?:\s+.*)?$",
    ):
        candidate = re.sub(pattern, "", text, flags=re.IGNORECASE)
        if candidate.strip():
            text = candidate
    return text.strip(" -–—|:")


def _split_shared_by(value: str) -> Tuple[str, Optional[str]]:
    match = _SHARED_BY_RE.search(value)
    if match:
        title = value[: match.start()].strip()
        uploader = _clean_uploader(match.group(1))
        if title:
            return title, uploader
    return value, None


def _split_year(value: str) -> Tuple[str, Optional[int]]:
    match = _YEAR_SUFFIX_RE.search(value)
    if match:
        title = value[: match.start()].strip()
        if title:
            return title, int(match.group(1))
    return value, None


def _clean_uploader(value: Optional[str]) -> Optional[str]:
    text = _clean_text(value)
    text = re.sub(r"^by\s+", "", text, flags=re.IGNORECASE).strip(" -–—|:")
    if not text:
        return None
    text = re.sub(r"\s+", " ", text)
    if len(text) > _MAX_UPLOADER:
        text = text[:_MAX_UPLOADER].rstrip()
    if not any(ch.isalnum() for ch in text):
        return None
    normalized = re.sub(r"[^a-z0-9]+", " ", text.casefold()).strip()
    if normalized in _GENERIC_EXACT:
        return None
    return text


def _is_generic_title(value: str) -> bool:
    normalized = re.sub(r"[^a-z0-9]+", " ", value.casefold()).strip()
    if not normalized:
        return True
    if normalized in _GENERIC_EXACT:
        return True
    if any(phrase in normalized for phrase in _GENERIC_CONTAINS):
        return True
    if normalized == "febbox" or normalized.startswith("febbox "):
        return True
    if re.fullmatch(r"(?:19|20)\d{2}", normalized):
        return True
    return False


def _looks_like_filename(value: str) -> bool:
    if _VIDEO_EXT_RE.search(value):
        return True
    if _RELEASE_TAG_RE.search(value):
        return True
    return False


def _norm_compare(value: str) -> str:
    text = _YEAR_SUFFIX_RE.sub("", value)
    text = text.casefold()
    normalized = re.sub(r"[^a-z0-9]+", " ", text)
    normalized = re.sub(r"\s+", " ", normalized).strip()
    if normalized:
        return normalized
    return re.sub(r"\s+", " ", text).strip()


def _compatible(left: str, right: str) -> bool:
    a = _norm_compare(left)
    b = _norm_compare(right)
    if not a or not b:
        return left.casefold().strip() == right.casefold().strip()
    if a == b:
        return True
    if a in b or b in a:
        return min(len(a), len(b)) >= 3
    return False


def _iter_dicts(value: Any, max_nodes: int = 5000, max_depth: int = 20) -> Iterable[dict]:
    stack: List[Tuple[Any, int]] = [(value, 0)]
    nodes = 0
    while stack:
        item, depth = stack.pop()
        nodes += 1
        if nodes > max_nodes:
            return
        if isinstance(item, dict):
            yield item
            if depth < max_depth:
                for child in item.values():
                    if isinstance(child, (dict, list)):
                        stack.append((child, depth + 1))
        elif isinstance(item, list) and depth < max_depth:
            for child in item:
                if isinstance(child, (dict, list)):
                    stack.append((child, depth + 1))


def _json_types(obj: dict) -> set[str]:
    raw = obj.get("@type")
    if isinstance(raw, str):
        return {raw.lower()}
    if isinstance(raw, list):
        return {str(item).lower() for item in raw}
    return set()


def _uploader_from_object(obj: dict) -> Optional[str]:
    for key in ("uploader", "sharedBy", "shared_by"):
        value = obj.get(key)
        if isinstance(value, str):
            cleaned = _clean_uploader(value)
            if cleaned:
                return cleaned
        elif isinstance(value, dict):
            name = value.get("name")
            if isinstance(name, str):
                cleaned = _clean_uploader(name)
                if cleaned:
                    return cleaned
    return None


def _jsonld_candidates(scripts: Iterable[str]) -> List[_Candidate]:
    candidates: List[_Candidate] = []
    for raw in scripts:
        try:
            data = json.loads(raw)
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
        for obj in _iter_dicts(data):
            if not (_json_types(obj) & _ALLOWED_JSONLD_TYPES):
                continue
            title = obj.get("name") or obj.get("headline")
            if isinstance(title, str) and title.strip():
                candidates.append(
                    _Candidate(
                        raw_title=title,
                        priority=100,
                        evidence="json_ld",
                        uploader=_uploader_from_object(obj),
                    )
                )
    return candidates


def _next_data_candidates(raw: str) -> List[_Candidate]:
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except (TypeError, ValueError, json.JSONDecodeError):
        return []

    candidates: List[_Candidate] = []
    for obj in _iter_dicts(data):
        for share_key in ("share", "shareInfo", "share_info"):
            child = obj.get(share_key)
            if isinstance(child, dict):
                title = (
                    child.get("title")
                    or child.get("name")
                    or child.get("shareName")
                    or child.get("share_name")
                )
                if isinstance(title, str) and title.strip():
                    candidates.append(
                        _Candidate(
                            raw_title=title,
                            priority=90,
                            evidence=f"next_data_{share_key}",
                            uploader=_uploader_from_object(child),
                        )
                    )
        for title_key in ("shareName", "share_name", "shareTitle", "share_title"):
            title = obj.get(title_key)
            if isinstance(title, str) and title.strip():
                candidates.append(
                    _Candidate(
                        raw_title=title,
                        priority=90,
                        evidence="next_data",
                        uploader=_uploader_from_object(obj),
                    )
                )
    return candidates


def _uploader_from_text(text: str) -> Optional[str]:
    matches = {
        cleaned
        for match in _UPLOADER_TEXT_RE.findall(text or "")
        for cleaned in [_clean_uploader(match)]
        if cleaned
    }
    if len(matches) == 1:
        return next(iter(matches))
    return None


def _strong_challenge(html_lower: str) -> bool:
    signals = (
        "__cf_chl_",
        "cf-chl-",
        "challenge-platform",
        "cf-mitigated",
        "<title>just a moment",
        "<title>attention required",
        "checking your browser before accessing",
    )
    return any(signal in html_lower for signal in signals)


def _prepare_candidate(candidate: _Candidate) -> Tuple[Optional[_Prepared], Optional[str]]:
    raw = _clean_text(candidate.raw_title)
    if not raw:
        return None, "empty_title"

    text = _strip_site_markers(raw)
    text, shared_uploader = _split_shared_by(text)
    text, year = _split_year(text)
    text = text.strip(" -–—|:\"'“”‘’")

    if not text:
        return None, "empty_title"
    if len(text) > _MAX_TITLE:
        return None, "title_too_long"
    if _is_generic_title(text):
        return None, "generic_title"
    if _looks_like_filename(text):
        return None, "filename_only"
    if not any(ch.isalnum() for ch in text):
        return None, "no_alphanumeric"
    if re.search(r"<[^>]+>", text):
        return None, "html_in_title"
    if re.match(r"(?i)^https?://", text):
        return None, "url_title"

    uploader = _clean_uploader(candidate.uploader) or shared_uploader
    if uploader and uploader.casefold() == text.casefold():
        uploader = None

    source_name = text
    if year:
        source_name += f" ({year})"
    if uploader:
        source_name += f" Shared by {uploader}"
    if len(source_name) > _MAX_SOURCE_NAME:
        return None, "source_name_too_long"

    return (
        _Prepared(
            cleaned_title=text,
            year=year,
            uploader=uploader,
            source_name=source_name,
            evidence=candidate.evidence,
            priority=candidate.priority,
            raw_title=raw,
        ),
        None,
    )


def _resolve_uploader(
    prepared: List[_Prepared],
    text_uploader: Optional[str],
    title: str,
) -> Optional[str]:
    values = {
        value.casefold(): value
        for value in [text_uploader] + [item.uploader for item in prepared]
        if value
    }
    if len(values) == 1:
        uploader = next(iter(values.values()))
    else:
        uploader = prepared[0].uploader if prepared and prepared[0].uploader else None
    if uploader and uploader.casefold() == title.casefold():
        return None
    return uploader


def extract_page_title(
    html_text: str,
    final_url: str = "",
    content_type: Optional[str] = None,
) -> ExtractedTitle:
    """Extract a validated title or raise ExtractionError.

    ``content_type`` is advisory; obvious binary responses are rejected. The
    function never returns a placeholder or an error message as a title.
    """
    if not html_text or not html_text.strip():
        raise ExtractionError("empty_response")
    if content_type:
        lowered_type = content_type.lower()
        if lowered_type.startswith(
            ("image/", "video/", "audio/", "application/pdf", "application/octet-stream")
        ):
            raise ExtractionError("invalid_content_type", content_type)

    if final_url:
        path = urlsplit(final_url).path.lower()
        if path in {"/login", "/signin", "/sign-in"} or path.startswith(
            ("/login/", "/signin/", "/sign-in/")
        ):
            raise ExtractionError("login_page")

    sample = html_text[:_MAX_HTML_CHARS]
    if _strong_challenge(sample.lower()):
        raise ExtractionError("cloudflare_challenge")

    parser = _PageParser()
    try:
        parser.feed(sample)
        parser.close()
    except Exception as exc:  # HTMLParser is tolerant, but never trust it blindly
        raise ExtractionError("invalid_html", type(exc).__name__) from exc

    if not parser.seen_html and not parser.meta and not parser.title_parts:
        raise ExtractionError("invalid_html")

    candidates: List[_Candidate] = []
    candidates.extend(_jsonld_candidates(parser.json_ld))
    candidates.extend(_next_data_candidates(parser.next_data))

    meta = parser.meta
    for key, priority, evidence in (
        ("share:title", 95, "share_meta_title"),
        ("share-title", 95, "share_meta_title"),
        ("febbox:title", 95, "febbox_meta_title"),
        ("og:title", 80, "og_title"),
        ("twitter:title", 70, "twitter_title"),
        ("title", 50, "meta_title"),
    ):
        value = meta.get(key)
        if value:
            candidates.append(
                _Candidate(
                    raw_title=value,
                    priority=priority,
                    evidence=evidence,
                    uploader=_clean_uploader(meta.get("uploader")),
                )
            )

    html_title = _clean_text("".join(parser.title_parts))
    if html_title:
        candidates.append(
            _Candidate(
                raw_title=html_title,
                priority=20,
                evidence="html_title",
                uploader=_clean_uploader(meta.get("uploader")),
            )
        )

    prepared: List[_Prepared] = []
    failures: List[str] = []
    for candidate in candidates:
        item, error = _prepare_candidate(candidate)
        if item is not None:
            prepared.append(item)
        elif error:
            failures.append(error)

    if not prepared:
        for code in (
            "generic_title",
            "filename_only",
            "title_too_long",
            "source_name_too_long",
            "url_title",
            "html_in_title",
            "no_alphanumeric",
        ):
            if code in failures:
                raise ExtractionError(code)
        raise ExtractionError("no_title_metadata")

    prepared.sort(key=lambda item: (-item.priority, -len(item.cleaned_title)))

    # Keep compatible candidates: a high-confidence source may supply the
    # title while a compatible lower-priority source supplies the year or
    # uploader. Exact duplicates are harmless.
    unique: List[_Prepared] = list(prepared)

    top = unique[0]
    conflict_floor = 90 if top.priority >= 90 else 70
    for other in unique[1:]:
        if other.priority >= conflict_floor and not _compatible(
            top.cleaned_title, other.cleaned_title
        ):
            raise ExtractionError(
                "conflicting_metadata",
                f"{top.evidence}={top.cleaned_title!r} vs {other.evidence}={other.cleaned_title!r}",
            )

    # A higher-priority source (for example JSON-LD) may carry the title while
    # a compatible lower-priority source carries the year. Merge only when the
    # titles agree, and never override a year that the top candidate has.
    year = top.year
    if year is None:
        for other in unique[1:]:
            if other.year and _compatible(top.cleaned_title, other.cleaned_title):
                year = other.year
                break

    description_text = " ".join(
        value
        for value in (meta.get("og:description"), meta.get("description"))
        if value
    )
    visible_text = " ".join(parser.text_parts)
    text_uploader = _uploader_from_text(f"{description_text} {visible_text}")
    uploader = _resolve_uploader(unique, text_uploader, top.cleaned_title)

    source_name = top.cleaned_title
    if year:
        source_name += f" ({year})"
    if uploader:
        source_name += f" Shared by {uploader}"
    if len(source_name) > _MAX_SOURCE_NAME:
        raise ExtractionError("source_name_too_long")

    return ExtractedTitle(
        cleaned_title=top.cleaned_title,
        source_name=source_name,
        uploader=uploader,
        year=year,
        evidence=top.evidence,
    )
