"""Unified SearchService orchestrating Spotify primary search with fallback chain and caching."""

from __future__ import annotations

import logging

from flacify.db.repository import SQLiteRepository
from flacify.models import Album, SearchResult, SourceType
from flacify.providers.deezer import DeezerProvider
from flacify.providers.duckduckgo import DuckDuckGoProvider
from flacify.providers.spotify import SpotifyClient
from flacify.providers.ytdlp_provider import YtDlpProvider

logger = logging.getLogger(__name__)


def _has_results(res: SearchResult) -> bool:
    return bool(res.albums or res.tracks or res.artists)


class SearchService:
    """Orchestrates Spotify search with Deezer, yt-dlp, and DuckDuckGo fallbacks."""

    def __init__(
        self,
        *,
        spotify: SpotifyClient | None,
        deezer: DeezerProvider,
        ytdlp: YtDlpProvider,
        duckduckgo: DuckDuckGoProvider,
        repo: SQLiteRepository | None = None,
    ) -> None:
        self.spotify = spotify
        self.deezer = deezer
        self.ytdlp = ytdlp
        self.duckduckgo = duckduckgo
        self.repo = repo

    async def search(
        self, query: str, search_type: str = "album", limit: int = 20
    ) -> SearchResult:
        """Search music via Spotify Web API, falling back automatically when needed."""
        clean_query = query.strip()
        if not clean_query:
            return SearchResult(query=clean_query, search_type=search_type)

        cache_key = f"{search_type}:{limit}:{clean_query.lower()}"
        if self.repo is not None:
            cached = await self.repo.get_cached_search(cache_key)
            if cached is not None:
                return cached

        warning_parts: list[str] = []

        # 1. Primary: Spotify Web API
        if self.spotify is not None and self.spotify.is_configured:
            try:
                sp_res = await self.spotify.search(clean_query, search_type=search_type, limit=limit)
                if _has_results(sp_res):
                    if self.repo is not None:
                        await self.repo.set_cached_search(cache_key, sp_res)
                    return sp_res
                warning_parts.append("Spotify nevrátil žádné výsledky")
            except Exception as exc:
                logger.warning("Spotify search failed, activating fallback: %s", exc)
                warning_parts.append(f"Spotify nedostupné ({exc})")
        else:
            warning_parts.append("Spotify klíče nejsou nastaveny — použit fallback")

        # 2. Fallback A: Deezer public API (rich album/track/cover metadata without auth)
        try:
            dz_res = await self.deezer.search(clean_query, search_type=search_type, limit=limit)
            if _has_results(dz_res):
                dz_res.fallback_used = True
                dz_res.warning = "; ".join(warning_parts) if warning_parts else None
                if self.repo is not None:
                    await self.repo.set_cached_search(cache_key, dz_res)
                return dz_res
        except Exception as exc:
            logger.warning("Deezer fallback search failed: %s", exc)
            warning_parts.append(f"Deezer fallback selhal ({exc})")

        # 3. Fallback B: YouTube / yt-dlp search
        try:
            yt_res = await self.ytdlp.search(
                clean_query, search_type=search_type, limit=min(10, limit)
            )
            if _has_results(yt_res):
                yt_res.fallback_used = True
                yt_res.warning = "; ".join(warning_parts) if warning_parts else None
                if self.repo is not None:
                    await self.repo.set_cached_search(cache_key, yt_res)
                return yt_res
        except Exception as exc:
            logger.warning("yt-dlp fallback search failed: %s", exc)
            warning_parts.append(f"YouTube fallback selhal ({exc})")

        # 4. Fallback C: DuckDuckGo Search
        try:
            ddg_res = await self.duckduckgo.search(
                clean_query, search_type=search_type, limit=min(10, limit)
            )
            ddg_res.fallback_used = True
            ddg_res.warning = "; ".join(warning_parts) if warning_parts else None
            if _has_results(ddg_res) and self.repo is not None:
                await self.repo.set_cached_search(cache_key, ddg_res)
            return ddg_res
        except Exception as exc:
            logger.warning("DuckDuckGo fallback search failed: %s", exc)
            warning_parts.append(f"DuckDuckGo selhal ({exc})")

        return SearchResult(
            query=clean_query,
            search_type=search_type,
            source=SourceType.DUCKDUCKGO,
            fallback_used=True,
            warning="; ".join(warning_parts) if warning_parts else "Žádné výsledky nenalezeny.",
        )

    async def get_album_details(self, album: Album) -> Album:
        """Fetch full tracklist for an album, using SQLite metadata cache when possible."""
        if album.tracks and len(album.tracks) >= max(1, album.total_tracks):
            return album

        entity_key = f"album:{album.source.value}:{album.id}"
        if self.repo is not None:
            cached = await self.repo.get_cached_metadata(entity_key)
            if cached is not None and cached.tracks:
                return cached

        full_album: Album = album
        if album.source == SourceType.SPOTIFY and self.spotify is not None and self.spotify.is_configured:
            full_album = await self.spotify.get_album(album.id)
        elif album.source == SourceType.DEEZER:
            full_album = await self.deezer.get_album(album.id)

        if self.repo is not None and full_album.tracks:
            await self.repo.set_cached_metadata(entity_key, "album", full_album)
        return full_album
