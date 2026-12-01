"""Deezer public metadata provider & strict DRM-compliant stream resolver."""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import quote

import httpx

from flacify.core.rate_limit import AsyncRateLimiter, retry_with_backoff
from flacify.exceptions import DRMProtectedError, RateLimitError, SourceUnavailableError
from flacify.models import Album, Artist, SearchResult, SourceType, StreamCandidate, Track

logger = logging.getLogger(__name__)

DEEZER_API_BASE = "https://api.deezer.com"


class DeezerProvider:
    """Official Deezer public API client.

    Supports album/track/artist metadata search, ISRC matching, official Deezer links,
    and user-configured DRM-free endpoints (`DEEZER_CUSTOM_FLAC_URL`). Commercial
    encrypted Deezer streams are explicitly flagged with `DRMProtectedError` and never
    decrypted or bypassed.
    """

    def __init__(
        self,
        *,
        arl: str = "",
        custom_flac_url: str = "",
        http_client: httpx.AsyncClient | None = None,
        rate_limiter: AsyncRateLimiter | None = None,
    ) -> None:
        self.arl = arl.strip()
        self.custom_flac_url = custom_flac_url.strip()
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(timeout=20.0)
        self._limiter = rate_limiter or AsyncRateLimiter(rate_per_sec=5.0, capacity=10)

    async def close(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def _api_get(self, url: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        async def _do_get() -> dict[str, Any]:
            await self._limiter.acquire()
            cookies = {"arl": self.arl} if self.arl else None
            resp = await self._client.get(url, params=params, cookies=cookies)
            if resp.status_code == 429:
                retry_after = float(resp.headers.get("Retry-After", "2"))
                raise RateLimitError("Deezer API rate limit exceeded", retry_after=retry_after)
            if resp.status_code >= 400:
                raise SourceUnavailableError(f"Deezer API error {resp.status_code} for {url}")
            data = resp.json()
            if isinstance(data, dict) and "error" in data:
                err = data["error"]
                code = err.get("code")
                if code == 4:  # Quota limit exceeded
                    raise RateLimitError("Deezer API quota exceeded", retry_after=2.0)
                raise SourceUnavailableError(f"Deezer API error: {err.get('message', err)}")
            return data

        return await retry_with_backoff(_do_get, max_retries=3)

    @staticmethod
    def _parse_album(raw: dict[str, Any]) -> Album:
        artist_obj = raw.get("artist") or {}
        release_date = raw.get("release_date")
        year = release_date[:4] if release_date and len(release_date) >= 4 else None
        cover = (
            raw.get("cover_xl")
            or raw.get("cover_big")
            or raw.get("cover_medium")
            or raw.get("cover")
        )
        return Album(
            id=str(raw["id"]),
            title=raw.get("title", "Unknown Album"),
            artist=artist_obj.get("name", "Unknown Artist"),
            release_date=release_date,
            year=year,
            total_tracks=int(raw.get("nb_tracks") or 0),
            cover_url=cover,
            source=SourceType.DEEZER,
            external_url=raw.get("link"),
        )

    @staticmethod
    def _parse_track(
        raw: dict[str, Any],
        *,
        album_title: str | None = None,
        album_artist: str | None = None,
        year: str | None = None,
        total_tracks: int | None = None,
        cover_url: str | None = None,
    ) -> Track:
        artist_obj = raw.get("artist") or {}
        album_obj = raw.get("album") or {}
        link = raw.get("link")
        resolved_album = album_title or album_obj.get("title") or "Unknown Album"
        resolved_artist = artist_obj.get("name") or "Unknown Artist"
        resolved_cover = (
            cover_url
            or album_obj.get("cover_xl")
            or album_obj.get("cover_big")
            or album_obj.get("cover_medium")
        )
        return Track(
            id=str(raw.get("id") or ""),
            title=raw.get("title", "Unknown Track"),
            artist=resolved_artist,
            album=resolved_album,
            album_artist=album_artist or resolved_artist,
            year=year,
            track_number=int(raw.get("track_position") or 1),
            total_tracks=total_tracks,
            disc_number=int(raw.get("disk_number") or 1),
            duration_s=int(raw.get("duration") or 0),
            isrc=raw.get("isrc"),
            cover_url=resolved_cover,
            source=SourceType.DEEZER,
            deezer_url=link,
            external_url=link,
        )

    async def search(
        self, query: str, search_type: str = "album", limit: int = 20
    ) -> SearchResult:
        """Search Deezer public catalog."""
        dz_type = search_type if search_type in {"album", "track", "artist"} else "album"
        data = await self._api_get(
            f"{DEEZER_API_BASE}/search/{dz_type}",
            params={"q": query, "limit": min(50, max(1, limit))},
        )
        items = data.get("data") or []
        result = SearchResult(query=query, search_type=dz_type, source=SourceType.DEEZER)

        if dz_type == "album":
            result.albums = [self._parse_album(item) for item in items if item]
        elif dz_type == "track":
            result.tracks = [self._parse_track(item) for item in items if item]
        elif dz_type == "artist":
            result.artists = [
                Artist(
                    id=str(item["id"]),
                    name=item.get("name", "Unknown Artist"),
                    followers=item.get("nb_fan"),
                    image_url=item.get("picture_xl") or item.get("picture_big"),
                    source=SourceType.DEEZER,
                    external_url=item.get("link"),
                )
                for item in items
                if item
            ]
            if result.artists:
                try:
                    alb_data = await self._api_get(
                        f"{DEEZER_API_BASE}/artist/{result.artists[0].id}/albums",
                        params={"limit": min(50, max(1, limit))},
                    )
                    result.albums = [
                        self._parse_album(a) for a in (alb_data.get("data") or []) if a
                    ]
                except Exception as exc:
                    logger.debug("Deezer artist albums fetch failed: %s", exc)
        return result

    async def get_album(self, album_id: str) -> Album:
        """Fetch full Deezer album details and paginated tracklist."""
        raw_album = await self._api_get(f"{DEEZER_API_BASE}/album/{album_id}")
        album = self._parse_album(raw_album)

        tracks_page = raw_album.get("tracks") or {}
        raw_tracks: list[dict[str, Any]] = list(tracks_page.get("data") or [])
        next_url: str | None = tracks_page.get("next")

        # Fallback if tracks list wasn't inline or has more pages
        if not raw_tracks:
            page = await self._api_get(
                f"{DEEZER_API_BASE}/album/{album_id}/tracks", params={"limit": 50}
            )
            raw_tracks.extend(page.get("data") or [])
            next_url = page.get("next")

        while next_url:
            page = await self._api_get(next_url)
            raw_tracks.extend(page.get("data") or [])
            next_url = page.get("next")

        total = album.total_tracks or len(raw_tracks)
        parsed = []
        for idx, item in enumerate(raw_tracks, start=1):
            t = self._parse_track(
                item,
                album_title=album.title,
                album_artist=album.artist,
                year=album.resolved_year,
                total_tracks=total,
                cover_url=album.cover_url,
            )
            if not item.get("track_position"):
                t.track_number = idx
            parsed.append(t)

        album.tracks = parsed
        album.total_tracks = total
        return album

    async def find_track_match(self, track: Track) -> dict[str, Any] | None:
        """Locate the track on Deezer via ISRC first, then artist+title search."""
        if track.isrc:
            try:
                by_isrc = await self._api_get(f"{DEEZER_API_BASE}/track/isrc:{track.isrc}")
                if by_isrc and by_isrc.get("id"):
                    return by_isrc
            except SourceUnavailableError:
                pass

        q = f'artist:"{track.artist}" track:"{track.title}"'
        try:
            search_res = await self._api_get(
                f"{DEEZER_API_BASE}/search/track",
                params={"q": q, "limit": 5},
            )
            items = search_res.get("data") or []
            if items:
                return items[0]
        except SourceUnavailableError:
            pass

        # Looser query without quotes
        try:
            loose = await self._api_get(
                f"{DEEZER_API_BASE}/search/track",
                params={"q": f"{track.artist} {track.title}", "limit": 5},
            )
            items = loose.get("data") or []
            return items[0] if items else None
        except SourceUnavailableError:
            return None

    async def resolve_stream(
        self, track: Track, *, quality: str = "flac_16_441"
    ) -> StreamCandidate:
        """Resolve an unencrypted stream or raise `DRMProtectedError` for commercial DRM tracks."""
        matched = await self.find_track_match(track)
        external_url = track.deezer_url
        if matched and matched.get("link"):
            external_url = matched["link"]
            track.deezer_url = external_url
        elif not external_url:
            external_url = f"https://www.deezer.com/search/{quote(track.display_label)}"

        if self.custom_flac_url:
            # Support custom licensed/local DRM-free endpoint template or JSON resolver
            url = self.custom_flac_url.format(
                id=matched.get("id", track.id) if matched else track.id,
                isrc=track.isrc or "",
                artist=quote(track.artist),
                title=quote(track.title),
                quality=quote(quality),
            )
            return StreamCandidate(
                provider=SourceType.DEEZER,
                url=url,
                is_drm=False,
                quality_label="FLAC 16-bit/44.1kHz",
                is_lossless=True,
                external_url=external_url,
                extension="flac",
            )

        if matched is None:
            raise SourceUnavailableError(
                f"Skladba '{track.display_label}' nebyla na Deezeru nalezena."
            )

        # Commercial Deezer full-track FLAC streams are DRM/encrypted; never bypass or decrypt.
        raise DRMProtectedError(
            f"Deezer plný FLAC stream pro '{track.display_label}' je chráněn DRM a je politikou blokován.",
            provider="deezer",
            track_label=track.display_label,
            external_url=external_url,
        )
