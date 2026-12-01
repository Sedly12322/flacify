"""iTunes / Apple Music public Search & Lookup API provider (no API key required)."""

from __future__ import annotations

import logging
import re
from typing import Any

import httpx

from flacify.core.rate_limit import AsyncRateLimiter, retry_with_backoff
from flacify.exceptions import RateLimitError, SourceUnavailableError
from flacify.models import Album, Artist, SearchResult, SourceType, Track

logger = logging.getLogger(__name__)

ITUNES_SEARCH_URL = "https://itunes.apple.com/search"
ITUNES_LOOKUP_URL = "https://itunes.apple.com/lookup"

_ARTWORK_SIZE_RE = re.compile(r"/\d+x\d+bb\.(jpg|png|webp)$", re.IGNORECASE)


def _upgrade_artwork(url: str | None) -> str | None:
    if not url:
        return None
    return _ARTWORK_SIZE_RE.sub("/1000x1000bb.jpg", url)


class ITunesProvider:
    """Metadata search and full album tracklist lookup via Apple iTunes public API."""

    def __init__(
        self,
        *,
        country: str = "US",
        http_client: httpx.AsyncClient | None = None,
        rate_limiter: AsyncRateLimiter | None = None,
    ) -> None:
        self.country = country
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(timeout=15.0, follow_redirects=True)
        self._limiter = rate_limiter or AsyncRateLimiter(rate_per_sec=4.0, capacity=8)

    async def close(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def _api_get(self, url: str, params: dict[str, Any]) -> dict[str, Any]:
        async def _do_get() -> dict[str, Any]:
            await self._limiter.acquire()
            resp = await self._client.get(url, params=params)
            if resp.status_code == 429:
                retry_after = float(resp.headers.get("Retry-After", "2"))
                raise RateLimitError("iTunes API rate limited", retry_after=retry_after)
            if resp.status_code >= 400:
                raise SourceUnavailableError(f"iTunes API error {resp.status_code}")
            return resp.json()

        return await retry_with_backoff(_do_get, max_retries=3)

    @staticmethod
    def _parse_album(raw: dict[str, Any]) -> Album:
        rel = str(raw.get("releaseDate") or "")
        year = rel[:4] if len(rel) >= 4 else None
        cover = _upgrade_artwork(raw.get("artworkUrl100") or raw.get("artworkUrl60"))
        return Album(
            id=str(raw.get("collectionId") or ""),
            title=str(raw.get("collectionName") or "Unknown Album"),
            artist=str(raw.get("artistName") or "Unknown Artist"),
            release_date=rel[:10] if rel else None,
            year=year,
            total_tracks=int(raw.get("trackCount") or 0),
            cover_url=cover,
            source=SourceType.ITUNES,
            external_url=raw.get("collectionViewUrl"),
        )

    @staticmethod
    def _parse_track(
        raw: dict[str, Any],
        *,
        album_artist: str | None = None,
        total_tracks: int | None = None,
    ) -> Track:
        rel = str(raw.get("releaseDate") or "")
        year = rel[:4] if len(rel) >= 4 else None
        cover = _upgrade_artwork(raw.get("artworkUrl100") or raw.get("artworkUrl60"))
        duration_ms = int(raw.get("trackTimeMillis") or 0)
        url = raw.get("trackViewUrl") or raw.get("collectionViewUrl")
        return Track(
            id=str(raw.get("trackId") or ""),
            title=str(raw.get("trackName") or "Unknown Track"),
            artist=str(raw.get("artistName") or "Unknown Artist"),
            album=str(raw.get("collectionName") or "Unknown Album"),
            album_artist=album_artist or str(raw.get("artistName") or "Unknown Artist"),
            year=year,
            track_number=int(raw.get("trackNumber") or 1),
            total_tracks=total_tracks or (int(raw["trackCount"]) if raw.get("trackCount") else None),
            disc_number=int(raw.get("discNumber") or 1),
            duration_s=max(0, int(round(duration_ms / 1000))),
            cover_url=cover,
            source=SourceType.ITUNES,
            external_url=url,
        )

    async def search(
        self, query: str, search_type: str = "album", limit: int = 20
    ) -> SearchResult:
        """Search iTunes for albums, tracks, or artists."""
        entity_map = {"album": "album", "track": "song", "artist": "musicArtist"}
        entity = entity_map.get(search_type, "album")
        data = await self._api_get(
            ITUNES_SEARCH_URL,
            params={
                "term": query,
                "media": "music",
                "entity": entity,
                "country": self.country,
                "limit": min(50, max(1, limit)),
            },
        )
        items = data.get("results") or []
        result = SearchResult(query=query, search_type=search_type, source=SourceType.ITUNES)

        if search_type == "album":
            result.albums = [
                self._parse_album(it)
                for it in items
                if it.get("collectionId")
            ]
        elif search_type == "track":
            result.tracks = [
                self._parse_track(it)
                for it in items
                if it.get("trackId")
            ]
        elif search_type == "artist":
            result.artists = [
                Artist(
                    id=str(it["artistId"]),
                    name=str(it.get("artistName") or "Unknown Artist"),
                    genres=[it["primaryGenreName"]] if it.get("primaryGenreName") else [],
                    source=SourceType.ITUNES,
                    external_url=it.get("artistLinkUrl"),
                )
                for it in items
                if it.get("artistId")
            ]
            if result.artists:
                try:
                    alb_data = await self._api_get(
                        ITUNES_LOOKUP_URL,
                        params={
                            "id": result.artists[0].id,
                            "entity": "album",
                            "country": self.country,
                            "limit": min(50, max(1, limit)),
                        },
                    )
                    result.albums = [
                        self._parse_album(it)
                        for it in (alb_data.get("results") or [])
                        if it.get("wrapperType") == "collection" and it.get("collectionId")
                    ]
                except Exception as exc:
                    logger.debug("iTunes artist album lookup failed: %s", exc)
        return result

    async def get_album(self, album_id: str) -> Album:
        """Fetch complete album metadata and tracklist from iTunes Lookup API."""
        data = await self._api_get(
            ITUNES_LOOKUP_URL,
            params={"id": album_id, "entity": "song", "country": self.country, "limit": 200},
        )
        items = data.get("results") or []
        if not items:
            raise SourceUnavailableError(f"Album {album_id} nebylo na iTunes nalezeno.")

        album_raw = next((it for it in items if it.get("wrapperType") == "collection"), items[0])
        album = self._parse_album(album_raw)
        track_items = [it for it in items if it.get("wrapperType") == "track"]
        total = album.total_tracks or len(track_items)

        parsed_tracks = [
            self._parse_track(
                it,
                album_artist=album.artist,
                total_tracks=total,
            )
            for it in track_items
        ]
        parsed_tracks.sort(key=lambda t: (t.disc_number, t.track_number))
        album.tracks = parsed_tracks
        album.total_tracks = total
        return album
