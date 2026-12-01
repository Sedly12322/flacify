"""MusicBrainz + Cover Art Archive public metadata provider (no API key required)."""

from __future__ import annotations

import logging
from typing import Any

import httpx

from flacify.core.rate_limit import AsyncRateLimiter, retry_with_backoff
from flacify.exceptions import RateLimitError, SourceUnavailableError
from flacify.models import Album, Artist, SearchResult, SourceType, Track

logger = logging.getLogger(__name__)

MB_API_BASE = "https://musicbrainz.org/ws/2"
CAA_BASE = "https://coverartarchive.org/release"


def _format_artist_credit(credits: list[Any] | None) -> str:
    if not credits:
        return "Unknown Artist"
    parts: list[str] = []
    for entry in credits:
        if isinstance(entry, dict):
            name = entry.get("name") or (entry.get("artist") or {}).get("name") or ""
            joinphrase = entry.get("joinphrase") or ""
            parts.append(f"{name}{joinphrase}")
        elif isinstance(entry, str):
            parts.append(entry)
    joined = "".join(parts).strip()
    return joined or "Unknown Artist"


class MusicBrainzProvider:
    """Public MusicBrainz API v2 client with Cover Art Archive covers and ISRCs."""

    def __init__(
        self,
        *,
        http_client: httpx.AsyncClient | None = None,
        rate_limiter: AsyncRateLimiter | None = None,
    ) -> None:
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(
            timeout=20.0,
            follow_redirects=True,
            headers={
                "User-Agent": "Flacify/1.0.0 (https://github.com/Sedly12322/flacify)",
                "Accept": "application/json",
            },
        )
        # MusicBrainz enforces ~1 req/sec for anonymous User-Agents
        self._limiter = rate_limiter or AsyncRateLimiter(rate_per_sec=1.0, capacity=2)

    async def close(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def _api_get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        merged = dict(params or {})
        merged["fmt"] = "json"

        async def _do_get() -> dict[str, Any]:
            await self._limiter.acquire()
            resp = await self._client.get(f"{MB_API_BASE}{path}", params=merged)
            if resp.status_code in {429, 503}:
                retry_after = float(resp.headers.get("Retry-After", "2"))
                raise RateLimitError("MusicBrainz rate limited", retry_after=retry_after)
            if resp.status_code >= 400:
                raise SourceUnavailableError(f"MusicBrainz API error {resp.status_code}")
            return resp.json()

        return await retry_with_backoff(_do_get, max_retries=3)

    @staticmethod
    def _parse_release(raw: dict[str, Any]) -> Album:
        mbid = str(raw.get("id") or "")
        date_str = str(raw.get("date") or "")
        year = date_str[:4] if len(date_str) >= 4 else None
        total_tracks = int(raw.get("track-count") or 0)
        if not total_tracks and raw.get("media"):
            total_tracks = sum(int(m.get("track-count") or len(m.get("tracks") or [])) for m in raw["media"])
        return Album(
            id=mbid,
            title=str(raw.get("title") or "Unknown Album"),
            artist=_format_artist_credit(raw.get("artist-credit")),
            release_date=date_str or None,
            year=year,
            total_tracks=total_tracks,
            cover_url=f"{CAA_BASE}/{mbid}/front-500" if mbid else None,
            source=SourceType.MUSICBRAINZ,
            external_url=f"https://musicbrainz.org/release/{mbid}" if mbid else None,
        )

    async def search(
        self, query: str, search_type: str = "album", limit: int = 20
    ) -> SearchResult:
        """Search MusicBrainz for releases, recordings, or artists."""
        clean_limit = min(25, max(1, limit))
        result = SearchResult(
            query=query, search_type=search_type, source=SourceType.MUSICBRAINZ
        )

        if search_type == "album":
            data = await self._api_get("/release", params={"query": query, "limit": clean_limit})
            result.albums = [
                self._parse_release(r)
                for r in (data.get("releases") or [])
                if r.get("id")
            ]
        elif search_type == "track":
            data = await self._api_get("/recording", params={"query": query, "limit": clean_limit})
            tracks: list[Track] = []
            for idx, rec in enumerate(data.get("recordings") or [], start=1):
                rid = str(rec.get("id") or "")
                releases = rec.get("releases") or []
                first_rel = releases[0] if releases else {}
                rel_id = str(first_rel.get("id") or "")
                rel_date = str(first_rel.get("date") or rec.get("first-release-date") or "")
                year = rel_date[:4] if len(rel_date) >= 4 else None
                artist = _format_artist_credit(rec.get("artist-credit"))
                dur_ms = int(rec.get("length") or 0)
                isrcs = rec.get("isrcs") or []
                tracks.append(
                    Track(
                        id=rid or f"mb-{idx}",
                        title=str(rec.get("title") or "Unknown Track"),
                        artist=artist,
                        album=str(first_rel.get("title") or "Unknown Album"),
                        album_artist=artist,
                        year=year,
                        track_number=idx,
                        duration_s=max(0, int(round(dur_ms / 1000))),
                        isrc=str(isrcs[0]) if isrcs else None,
                        cover_url=f"{CAA_BASE}/{rel_id}/front-500" if rel_id else None,
                        source=SourceType.MUSICBRAINZ,
                        external_url=f"https://musicbrainz.org/recording/{rid}" if rid else None,
                    )
                )
            result.tracks = tracks
        elif search_type == "artist":
            data = await self._api_get("/artist", params={"query": query, "limit": clean_limit})
            result.artists = [
                Artist(
                    id=str(a["id"]),
                    name=str(a.get("name") or "Unknown Artist"),
                    genres=[t["name"] for t in (a.get("tags") or [])[:5] if t.get("name")],
                    source=SourceType.MUSICBRAINZ,
                    external_url=f"https://musicbrainz.org/artist/{a['id']}",
                )
                for a in (data.get("artists") or [])
                if a.get("id")
            ]
            if result.artists:
                try:
                    rel_data = await self._api_get(
                        "/release",
                        params={"artist": result.artists[0].id, "limit": clean_limit},
                    )
                    result.albums = [
                        self._parse_release(r)
                        for r in (rel_data.get("releases") or [])
                        if r.get("id")
                    ]
                except Exception as exc:
                    logger.debug("MusicBrainz artist releases lookup failed: %s", exc)
        return result

    async def get_album(self, album_id: str) -> Album:
        """Fetch full release tracklist (including discs & ISRCs) from MusicBrainz."""
        raw = await self._api_get(
            f"/release/{album_id}",
            params={"inc": "recordings+artist-credits+isrcs"},
        )
        album = self._parse_release(raw)
        tracks: list[Track] = []
        media_list = raw.get("media") or []

        for disc_idx, medium in enumerate(media_list, start=1):
            disc_no = int(medium.get("position") or disc_idx)
            for pos_idx, t_raw in enumerate(medium.get("tracks") or [], start=1):
                rec = t_raw.get("recording") or {}
                artist = _format_artist_credit(
                    t_raw.get("artist-credit") or rec.get("artist-credit")
                )
                if artist == "Unknown Artist":
                    artist = album.artist
                dur_ms = int(t_raw.get("length") or rec.get("length") or 0)
                isrcs = rec.get("isrcs") or []
                t_pos = int(t_raw.get("position") or pos_idx)
                tracks.append(
                    Track(
                        id=str(rec.get("id") or t_raw.get("id") or f"{album_id}-{disc_no}-{t_pos}"),
                        title=str(t_raw.get("title") or rec.get("title") or "Unknown Track"),
                        artist=artist,
                        album=album.title,
                        album_artist=album.artist,
                        year=album.resolved_year,
                        track_number=t_pos,
                        disc_number=disc_no,
                        duration_s=max(0, int(round(dur_ms / 1000))),
                        isrc=str(isrcs[0]) if isrcs else None,
                        cover_url=album.cover_url,
                        source=SourceType.MUSICBRAINZ,
                        external_url=album.external_url,
                    )
                )

        total = len(tracks) or album.total_tracks
        for t in tracks:
            t.total_tracks = total
        album.tracks = tracks
        album.total_tracks = total
        return album
