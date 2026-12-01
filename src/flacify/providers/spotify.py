"""Spotify Web API client (Client Credentials Flow) for catalog search and album metadata."""

from __future__ import annotations

import base64
import logging
import time
from typing import Any

import httpx

from flacify.core.rate_limit import AsyncRateLimiter, retry_with_backoff
from flacify.exceptions import ConfigurationError, RateLimitError, SourceUnavailableError
from flacify.models import Album, Artist, SearchResult, SourceType, Track

logger = logging.getLogger(__name__)

SPOTIFY_TOKEN_URL = "https://accounts.spotify.com/api/token"
SPOTIFY_API_BASE = "https://api.spotify.com/v1"


class SpotifyClient:
    """Async Spotify Web API client with OAuth2 token management and pagination."""

    def __init__(
        self,
        client_id: str,
        client_secret: str,
        *,
        http_client: httpx.AsyncClient | None = None,
        rate_limiter: AsyncRateLimiter | None = None,
    ) -> None:
        self.client_id = client_id.strip()
        self.client_secret = client_secret.strip()
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(timeout=20.0)
        self._limiter = rate_limiter or AsyncRateLimiter(rate_per_sec=5.0, capacity=5)
        self._access_token: str | None = None
        self._token_expires_at: float = 0.0

    @property
    def is_configured(self) -> bool:
        return bool(self.client_id and self.client_secret)

    async def close(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def _ensure_token(self) -> str:
        if not self.is_configured:
            raise ConfigurationError("Spotify client_id and client_secret are not configured.")
        if self._access_token and time.monotonic() < self._token_expires_at - 30:
            return self._access_token

        auth_bytes = f"{self.client_id}:{self.client_secret}".encode("utf-8")
        auth_b64 = base64.b64encode(auth_bytes).decode("ascii")

        async def _request_token() -> httpx.Response:
            await self._limiter.acquire()
            resp = await self._client.post(
                SPOTIFY_TOKEN_URL,
                headers={"Authorization": f"Basic {auth_b64}"},
                data={"grant_type": "client_credentials"},
            )
            if resp.status_code == 429:
                retry_after = float(resp.headers.get("Retry-After", "2"))
                raise RateLimitError("Spotify token rate limited", retry_after=retry_after)
            return resp

        resp = await retry_with_backoff(_request_token, max_retries=3)
        if resp.status_code >= 400:
            raise SourceUnavailableError(f"Spotify auth failed with status {resp.status_code}")

        payload = resp.json()
        self._access_token = payload["access_token"]
        expires_in = int(payload.get("expires_in", 3600))
        self._token_expires_at = time.monotonic() + expires_in
        return self._access_token

    async def _api_get(self, url: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        async def _do_get() -> dict[str, Any]:
            token = await self._ensure_token()
            await self._limiter.acquire()
            resp = await self._client.get(
                url,
                params=params,
                headers={"Authorization": f"Bearer {token}"},
            )
            if resp.status_code == 401:
                self._access_token = None
                token = await self._ensure_token()
                resp = await self._client.get(
                    url,
                    params=params,
                    headers={"Authorization": f"Bearer {token}"},
                )
            if resp.status_code == 429:
                retry_after = float(resp.headers.get("Retry-After", "2"))
                raise RateLimitError("Spotify API rate limit exceeded", retry_after=retry_after)
            if resp.status_code >= 400:
                raise SourceUnavailableError(f"Spotify API error {resp.status_code} for {url}")
            return resp.json()

        return await retry_with_backoff(_do_get, max_retries=3)

    @staticmethod
    def _pick_image(images: list[dict[str, Any]] | None) -> str | None:
        if not images:
            return None
        return images[0].get("url")

    @staticmethod
    def _join_artists(artists: list[dict[str, Any]] | None) -> str:
        if not artists:
            return "Unknown Artist"
        return ", ".join(a.get("name", "Unknown") for a in artists if a.get("name")) or "Unknown Artist"

    def _parse_album_summary(self, raw: dict[str, Any]) -> Album:
        release_date = raw.get("release_date")
        year = release_date[:4] if release_date and len(release_date) >= 4 else None
        return Album(
            id=raw["id"],
            title=raw.get("name", "Unknown Album"),
            artist=self._join_artists(raw.get("artists")),
            release_date=release_date,
            year=year,
            total_tracks=int(raw.get("total_tracks") or 0),
            cover_url=self._pick_image(raw.get("images")),
            source=SourceType.SPOTIFY,
            external_url=(raw.get("external_urls") or {}).get("spotify"),
        )

    def _parse_track(
        self,
        raw: dict[str, Any],
        *,
        album_title: str | None = None,
        album_artist: str | None = None,
        year: str | None = None,
        total_tracks: int | None = None,
        cover_url: str | None = None,
    ) -> Track:
        album_obj = raw.get("album") or {}
        resolved_album = album_title or album_obj.get("name") or "Unknown Album"
        resolved_album_artist = album_artist or self._join_artists(album_obj.get("artists"))
        release_date = album_obj.get("release_date")
        resolved_year = year or (release_date[:4] if release_date and len(release_date) >= 4 else None)
        resolved_cover = cover_url or self._pick_image(album_obj.get("images"))
        resolved_total = total_tracks or album_obj.get("total_tracks")
        spotify_url = (raw.get("external_urls") or {}).get("spotify")
        isrc = (raw.get("external_ids") or {}).get("isrc")

        return Track(
            id=str(raw.get("id") or ""),
            title=raw.get("name", "Unknown Track"),
            artist=self._join_artists(raw.get("artists")),
            album=resolved_album,
            album_artist=resolved_album_artist,
            year=resolved_year,
            track_number=int(raw.get("track_number") or 1),
            total_tracks=int(resolved_total) if resolved_total else None,
            disc_number=int(raw.get("disc_number") or 1),
            duration_s=max(0, int(round((raw.get("duration_ms") or 0) / 1000))),
            isrc=isrc,
            cover_url=resolved_cover,
            source=SourceType.SPOTIFY,
            spotify_url=spotify_url,
            external_url=spotify_url,
        )

    async def search(
        self, query: str, search_type: str = "album", limit: int = 20
    ) -> SearchResult:
        """Search Spotify for albums, tracks, or artists."""
        sp_type = search_type if search_type in {"album", "track", "artist"} else "album"
        data = await self._api_get(
            f"{SPOTIFY_API_BASE}/search",
            params={"q": query, "type": sp_type, "limit": min(50, max(1, limit))},
        )
        result = SearchResult(query=query, search_type=sp_type, source=SourceType.SPOTIFY)

        if sp_type == "album":
            items = (data.get("albums") or {}).get("items") or []
            result.albums = [self._parse_album_summary(item) for item in items if item]
        elif sp_type == "track":
            items = (data.get("tracks") or {}).get("items") or []
            result.tracks = [self._parse_track(item) for item in items if item]
        elif sp_type == "artist":
            items = (data.get("artists") or {}).get("items") or []
            result.artists = [
                Artist(
                    id=item["id"],
                    name=item.get("name", "Unknown Artist"),
                    genres=list(item.get("genres") or []),
                    followers=(item.get("followers") or {}).get("total"),
                    image_url=self._pick_image(item.get("images")),
                    source=SourceType.SPOTIFY,
                    external_url=(item.get("external_urls") or {}).get("spotify"),
                )
                for item in items
                if item
            ]
            # Also fetch top albums for the top matched artist for immediate browsing
            if result.artists:
                try:
                    result.albums = await self.get_artist_albums(result.artists[0].id, limit=limit)
                except Exception as exc:
                    logger.debug("Could not fetch artist albums: %s", exc)
        return result

    async def get_artist_albums(self, artist_id: str, limit: int = 20) -> list[Album]:
        """Fetch albums for a Spotify artist."""
        data = await self._api_get(
            f"{SPOTIFY_API_BASE}/artists/{artist_id}/albums",
            params={"include_groups": "album,single", "limit": min(50, max(1, limit))},
        )
        items = data.get("items") or []
        return [self._parse_album_summary(item) for item in items if item]

    async def get_album(self, album_id: str) -> Album:
        """Fetch complete album metadata and paginated tracklist (supports 50+ track albums)."""
        raw_album = await self._api_get(f"{SPOTIFY_API_BASE}/albums/{album_id}")
        album = self._parse_album_summary(raw_album)

        tracks_page = raw_album.get("tracks") or {}
        raw_tracks: list[dict[str, Any]] = list(tracks_page.get("items") or [])
        next_url: str | None = tracks_page.get("next")

        while next_url:
            page_data = await self._api_get(next_url)
            raw_tracks.extend(page_data.get("items") or [])
            next_url = page_data.get("next")

        total = album.total_tracks or len(raw_tracks)
        parsed_tracks = [
            self._parse_track(
                t,
                album_title=album.title,
                album_artist=album.artist,
                year=album.resolved_year,
                total_tracks=total,
                cover_url=album.cover_url,
            )
            for t in raw_tracks
            if t
        ]

        # Batch fetch ISRC codes (up to 50 track IDs per call) if IDs are present
        track_ids = [t.id for t in parsed_tracks if t.id and not t.isrc]
        isrc_map: dict[str, str] = {}
        for idx in range(0, len(track_ids), 50):
            batch_ids = track_ids[idx : idx + 50]
            try:
                batch_data = await self._api_get(
                    f"{SPOTIFY_API_BASE}/tracks",
                    params={"ids": ",".join(batch_ids)},
                )
                for full_t in batch_data.get("tracks") or []:
                    if full_t and full_t.get("id"):
                        isrc_val = (full_t.get("external_ids") or {}).get("isrc")
                        if isrc_val:
                            isrc_map[full_t["id"]] = isrc_val
            except Exception as exc:
                logger.debug("Spotify ISRC batch lookup skipped: %s", exc)

        for track in parsed_tracks:
            if track.id in isrc_map:
                track.isrc = isrc_map[track.id]

        album.tracks = parsed_tracks
        album.total_tracks = total
        return album
