"""SSRF-safe web search (with bounded TTL caching) and public URL fetch tools."""

import html as html_lib
import ipaddress
import re
import time
from html.parser import HTMLParser
from urllib.parse import urlparse

import httpx

from llm_proxy.config import Settings
from llm_proxy.models import validate_http_url
from llm_proxy.ui.workspace_tools import _MAX_OUTPUT_CHARS

_DDG_LINK_RE = re.compile(
    r'<a[^>]*class="result__a"[^>]*href="([^"]+)"[^>]*>(.*?)</a>',
    re.IGNORECASE | re.DOTALL,
)
_DDG_SNIPPET_RE = re.compile(
    r'<a[^>]*class="result__snippet"[^>]*>(.*?)</a>',
    re.IGNORECASE | re.DOTALL,
)
_TAG_STRIP_RE = re.compile(r"<[^>]+>")
_WEB_SEARCH_CACHE: dict[tuple[str, str, int], tuple[float, str]] = {}


class _TextExtractorParser(HTMLParser):
    """Extract readable plain text from HTML while ignoring script/style blocks."""

    def __init__(self) -> None:
        super().__init__()
        self._skip_depth = 0
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        del attrs
        if tag.lower() in {"script", "style", "noscript"}:
            self._skip_depth += 1

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in {"script", "style", "noscript"} and self._skip_depth > 0:
            self._skip_depth -= 1
        elif tag.lower() in {"p", "div", "li", "h1", "h2", "h3", "h4", "br", "tr"}:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            cleaned = " ".join(data.split())
            if cleaned:
                self._parts.append(cleaned + " ")

    def get_text(self) -> str:
        """Return extracted text with blank lines collapsed."""
        raw = "".join(self._parts)
        lines = [line.strip() for line in raw.splitlines()]
        return "\n".join(line for line in lines if line)


def _validate_public_fetch_url(raw_url: str) -> str:
    cleaned = raw_url.strip()
    validate_http_url(cleaned, allow_empty=False, allow_loopback=False)
    hostname = (urlparse(cleaned).hostname or "").strip().lower().rstrip(".")
    if not hostname:
        raise ValueError("URL host is required")
    try:
        ip = ipaddress.ip_address(hostname)
    except ValueError:
        return cleaned
    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
    ):
        raise ValueError(
            "Private or non-public IP targets are not allowed for web fetch"
        )
    return cleaned


def clear_web_search_cache() -> None:
    """Clear the in-memory web search result cache."""
    _WEB_SEARCH_CACHE.clear()


def _cache_web_search(
    key: tuple[str, str, int],
    value: str,
    *,
    ttl_seconds: int,
    max_entries: int,
) -> None:
    if ttl_seconds <= 0 or max_entries <= 0:
        return
    now = time.monotonic()
    expired = [k for k, (exp, _v) in _WEB_SEARCH_CACHE.items() if exp <= now]
    for k in expired:
        _WEB_SEARCH_CACHE.pop(k, None)
    while len(_WEB_SEARCH_CACHE) >= max_entries:
        oldest_key = next(iter(_WEB_SEARCH_CACHE))
        _WEB_SEARCH_CACHE.pop(oldest_key, None)
    _WEB_SEARCH_CACHE[key] = (now + ttl_seconds, value)


def _strip_tags(raw: str) -> str:
    return html_lib.unescape(_TAG_STRIP_RE.sub("", raw)).strip()


async def web_search(
    query: str,
    *,
    limit: int = 5,
    settings: Settings,
    http_client: httpx.AsyncClient,
) -> str:
    """Query the configured web search provider (Brave, SearXNG, Tavily, or DuckDuckGo) with TTL caching."""
    cleaned_q = query.strip()
    if not cleaned_q:
        raise ValueError("Search query cannot be empty")
    safe_limit = max(1, min(10, limit))
    provider = settings.web_search_provider

    if provider == "none":
        raise ValueError("Web search is disabled")

    norm_q = " ".join(cleaned_q.lower().split())
    cache_key = (provider, norm_q, safe_limit)
    ttl = max(0, settings.web_search_cache_ttl_seconds)
    max_entries = max(1, settings.web_search_cache_max_entries)
    if ttl > 0:
        cached = _WEB_SEARCH_CACHE.get(cache_key)
        if cached is not None:
            expires_at, cached_text = cached
            if expires_at > time.monotonic():
                return cached_text
            _WEB_SEARCH_CACHE.pop(cache_key, None)

    async def _run_search() -> str:
        if provider == "searxng":
            base = settings.web_search_url.strip().rstrip("/")
            if not base:
                raise ValueError("WEB_SEARCH_URL must be configured for SearXNG")
            validate_http_url(
                base,
                allow_empty=False,
                allow_loopback=settings.allow_loopback_upstreams,
            )
            resp = await http_client.get(
                f"{base}/search",
                params={"q": cleaned_q, "format": "json"},
                timeout=15.0,
            )
            resp.raise_for_status()
            items = (resp.json() or {}).get("results", [])[:safe_limit]
            lines = [
                f"- {r.get('title', '')} ({r.get('url', '')}): {str(r.get('content', ''))[:240]}"
                for r in items
                if isinstance(r, dict)
            ]
            return "\n".join(lines) if lines else "(no search results)"

        if provider == "brave":
            key = settings.web_search_api_key.strip()
            if not key:
                raise ValueError("WEB_SEARCH_API_KEY is required for Brave Search")
            resp = await http_client.get(
                "https://api.search.brave.com/res/v1/web/search",
                params={"q": cleaned_q, "count": safe_limit},
                headers={"X-Subscription-Token": key, "Accept": "application/json"},
                timeout=15.0,
            )
            resp.raise_for_status()
            results = (((resp.json() or {}).get("web") or {}).get("results") or [])[
                :safe_limit
            ]
            lines = [
                f"- {r.get('title', '')} ({r.get('url', '')}): {str(r.get('description', ''))[:240]}"
                for r in results
                if isinstance(r, dict)
            ]
            return "\n".join(lines) if lines else "(no search results)"

        if provider == "tavily":
            key = settings.web_search_api_key.strip()
            if not key:
                raise ValueError("WEB_SEARCH_API_KEY is required for Tavily")
            resp = await http_client.post(
                "https://api.tavily.com/search",
                json={"api_key": key, "query": cleaned_q, "max_results": safe_limit},
                timeout=15.0,
            )
            resp.raise_for_status()
            results = ((resp.json() or {}).get("results") or [])[:safe_limit]
            lines = [
                f"- {r.get('title', '')} ({r.get('url', '')}): {str(r.get('content', ''))[:240]}"
                for r in results
                if isinstance(r, dict)
            ]
            return "\n".join(lines) if lines else "(no search results)"

        resp = await http_client.get(
            "https://html.duckduckgo.com/html/",
            params={"q": cleaned_q},
            headers={"User-Agent": "llm-proxy/1.0"},
            timeout=15.0,
        )
        resp.raise_for_status()
        links = _DDG_LINK_RE.findall(resp.text)
        snippets = [_strip_tags(s) for s in _DDG_SNIPPET_RE.findall(resp.text)]
        lines = []
        for idx, (href, raw_title) in enumerate(links[:safe_limit]):
            snip = snippets[idx][:220] if idx < len(snippets) else ""
            lines.append(f"- {_strip_tags(raw_title)} ({href}): {snip}")
        return "\n".join(lines) if lines else "(no search results)"

    result = await _run_search()
    _cache_web_search(cache_key, result, ttl_seconds=ttl, max_entries=max_entries)
    return result


async def fetch_url(
    url: str,
    *,
    http_client: httpx.AsyncClient,
) -> str:
    """Fetch a public HTTP(S) page with SSRF guards and return extracted plain text."""
    safe_url = _validate_public_fetch_url(url)
    resp = await http_client.get(
        safe_url,
        follow_redirects=False,
        headers={"User-Agent": "llm-proxy/1.0"},
        timeout=15.0,
    )
    if resp.status_code >= 300 and resp.status_code < 400:
        location = resp.headers.get("location", "")
        raise ValueError(f"Redirect refused for safety ({location[:120]})")
    resp.raise_for_status()
    raw = resp.text[:256_000]
    ctype = (resp.headers.get("content-type") or "").lower()
    if "html" in ctype or "<html" in raw[:512].lower():
        parser = _TextExtractorParser()
        parser.feed(raw)
        parser.close()
        text = parser.get_text()
    else:
        text = raw.strip()
    if len(text) > _MAX_OUTPUT_CHARS:
        return text[:_MAX_OUTPUT_CHARS] + "\n... (truncated)"
    return text or "(empty response)"
