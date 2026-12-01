"""DuckDuckGo fallback search provider for music metadata and YouTube/Deezer links."""

from __future__ import annotations

import logging
import re
from html import unescape
from urllib.parse import parse_qs, unquote, urlparse

import httpx

from flacify.core.rate_limit import AsyncRateLimiter, retry_with_backoff
from flacify.models import Album, SearchResult, SourceType, Track

logger = logging.getLogger(__name__)

DDG_API_URL = "https://api.duckduckgo.com/"
DDG_HTML_URL = "https://html.duckduckgo.com/html/"

_LINK_RE = re.compile(
    r'<a[^>]+class="result__a"[^>]+href="([^"]+)"[^>]*>(.*?)</a>',
    re.IGNORECASE | re.DOTALL,
)
_TAG_RE = re.compile(r"<[^>]+>")


def _unwrap_ddg_url(href: str) -> str:
    if "uddg=" in href:
        parsed = urlparse(href)
        uddg = parse_qs(parsed.query).get("uddg")
        if uddg:
            return unquote(uddg[0])
    if href.startswith("//"):
        return f"https:{href}"
    return href


class DuckDuckGoProvider:
    """Fallback search provider querying DuckDuckGo Instant Answer API + HTML search."""

    def __init__(
        self,
        *,
        http_client: httpx.AsyncClient | None = None,
        rate_limiter: AsyncRateLimiter | None = None,
    ) -> None:
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(
            timeout=15.0,
            follow_redirects=True,
            headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) Flacify/1.0"},
        )
        self._limiter = rate_limiter or AsyncRateLimiter(rate_per_sec=1.5, capacity=3)

    async def close(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def search(
        self, query: str, search_type: str = "album", limit: int = 10
    ) -> SearchResult:
        """Query DuckDuckGo for music links and basic album/track entries."""
        tracks: list[Track] = []
        seen_urls: set[str] = set()

        async def _fetch_ia() -> dict:
            await self._limiter.acquire()
            resp = await self._client.get(
                DDG_API_URL,
                params={"q": f"{query} music", "format": "json", "no_html": 1},
            )
            return resp.json() if resp.status_code == 200 else {}

        try:
            ia = await retry_with_backoff(_fetch_ia, max_retries=2)
            for topic in ia.get("RelatedTopics") or []:
                if isinstance(topic, dict) and topic.get("FirstURL") and topic.get("Text"):
                    url = str(topic["FirstURL"])
                    if url in seen_urls:
                        continue
                    seen_urls.add(url)
                    tracks.append(
                        Track(
                            id=f"ddg-{len(tracks)+1}",
                            title=str(topic["Text"])[:100],
                            artist=query,
                            album=query,
                            track_number=len(tracks) + 1,
                            source=SourceType.DUCKDUCKGO,
                            external_url=url,
                            youtube_url=url if "youtube.com" in url or "youtu.be" in url else None,
                            deezer_url=url if "deezer.com" in url else None,
                        )
                    )
                    if len(tracks) >= limit:
                        break
        except Exception as exc:
            logger.debug("DuckDuckGo IA lookup failed: %s", exc)

        if len(tracks) < limit:
            async def _fetch_html() -> str:
                await self._limiter.acquire()
                resp = await self._client.post(
                    DDG_HTML_URL,
                    data={"q": f"{query} flac OR album OR youtube OR deezer"},
                )
                return resp.text if resp.status_code == 200 else ""

            try:
                html_text = await retry_with_backoff(_fetch_html, max_retries=2)
                for raw_href, raw_title in _LINK_RE.findall(html_text):
                    clean_url = _unwrap_ddg_url(unescape(raw_href))
                    if not clean_url.startswith("http") or clean_url in seen_urls:
                        continue
                    seen_urls.add(clean_url)
                    title = unescape(_TAG_RE.sub("", raw_title)).strip() or query
                    artist = query
                    if " - " in title:
                        parts = title.split(" - ", 1)
                        artist, title = parts[0].strip(), parts[1].strip()
                    tracks.append(
                        Track(
                            id=f"ddg-{len(tracks)+1}",
                            title=title,
                            artist=artist,
                            album=query,
                            track_number=len(tracks) + 1,
                            source=SourceType.DUCKDUCKGO,
                            external_url=clean_url,
                            youtube_url=(
                                clean_url
                                if "youtube.com" in clean_url or "youtu.be" in clean_url
                                else None
                            ),
                            deezer_url=clean_url if "deezer.com" in clean_url else None,
                        )
                    )
                    if len(tracks) >= limit:
                        break
            except Exception as exc:
                logger.debug("DuckDuckGo HTML lookup failed: %s", exc)

        albums: list[Album] = []
        if tracks and search_type == "album":
            albums.append(
                Album(
                    id=f"ddg-album-1",
                    title=query,
                    artist=tracks[0].artist,
                    total_tracks=len(tracks),
                    source=SourceType.DUCKDUCKGO,
                    external_url=tracks[0].external_url,
                    tracks=tracks,
                )
            )

        return SearchResult(
            query=query,
            search_type=search_type,
            source=SourceType.DUCKDUCKGO,
            fallback_used=True,
            tracks=tracks,
            albums=albums,
        )
