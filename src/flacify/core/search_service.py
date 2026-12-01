"""Unified multi-engine SearchService with iTunes, MusicBrainz, Deezer, Spotify, yt-dlp, and DuckDuckGo."""

from __future__ import annotations

import asyncio
import logging
import re

from flacify.core.paths import normalize_for_dedup
from flacify.db.repository import SQLiteRepository
from flacify.models import Album, Artist, SearchResult, SourceType, Track
from flacify.providers.deezer import DeezerProvider
from flacify.providers.duckduckgo import DuckDuckGoProvider
from flacify.providers.itunes import ITunesProvider
from flacify.providers.musicbrainz import MusicBrainzProvider
from flacify.providers.spotify import SpotifyClient
from flacify.providers.ytdlp_provider import YtDlpProvider

logger = logging.getLogger(__name__)

CACHE_VERSION = "v2"
_EP_SINGLE_SUFFIX_RE = re.compile(r"\s*[-–]\s*(EP|Single)$", re.IGNORECASE)

_PROVIDER_PRIORITY: dict[SourceType, int] = {
    SourceType.SPOTIFY: 4,
    SourceType.ITUNES: 3,
    SourceType.DEEZER: 2,
    SourceType.MUSICBRAINZ: 1,
    SourceType.YTDLP: 0,
    SourceType.DUCKDUCKGO: 0,
}


def _has_results(res: SearchResult) -> bool:
    return bool(res.albums or res.tracks or res.artists)


def _merge_album(primary: Album, secondary: Album) -> Album:
    """Enrich primary album with missing metadata from secondary provider."""
    keep_primary = _PROVIDER_PRIORITY.get(primary.source, 0) >= _PROVIDER_PRIORITY.get(
        secondary.source, 0
    )
    winner = primary.model_copy() if keep_primary else secondary.model_copy()
    donor = secondary if keep_primary else primary

    if not winner.year and donor.year:
        winner.year = donor.year
    if not winner.release_date and donor.release_date:
        winner.release_date = donor.release_date
    if not winner.original_date and donor.original_date:
        winner.original_date = donor.original_date
    if not winner.cover_url and donor.cover_url:
        winner.cover_url = donor.cover_url
    elif (
        winner.source == SourceType.DEEZER
        and donor.source == SourceType.ITUNES
        and donor.cover_url
    ):
        winner.cover_url = donor.cover_url
    if not winner.cover_fallback_url and donor.cover_fallback_url:
        winner.cover_fallback_url = donor.cover_fallback_url
    if donor.total_tracks > winner.total_tracks:
        winner.total_tracks = donor.total_tracks
    if donor.total_discs > winner.total_discs:
        winner.total_discs = donor.total_discs
    if not winner.genres and donor.genres:
        winner.genres = list(donor.genres)
    for attr in (
        "label",
        "catalog_number",
        "barcode",
        "country",
        "media_format",
        "release_type",
        "status",
        "disambiguation",
        "mb_release_id",
        "mb_release_group_id",
    ):
        if not getattr(winner, attr) and getattr(donor, attr):
            setattr(winner, attr, getattr(donor, attr))
    if not winner.tracks and donor.tracks:
        winner.tracks = donor.tracks
    return winner


def _merge_multi_results(
    query: str,
    search_type: str,
    results: list[SearchResult],
    limit: int,
    warnings: list[str],
) -> SearchResult:
    """Merge and deduplicate results from multiple catalog providers."""
    album_map: dict[tuple[str, str], Album] = {}
    album_hits: dict[tuple[str, str], int] = {}
    track_map: dict[tuple[str, str], Track] = {}
    artist_map: dict[str, Artist] = {}
    active_sources: list[str] = []

    for res in results:
        if not _has_results(res):
            continue
        active_sources.append(res.source.value)
        for alb in res.albums:
            clean_title = _EP_SINGLE_SUFFIX_RE.sub("", alb.title)
            key = (normalize_for_dedup(alb.artist), normalize_for_dedup(clean_title))
            if key in album_map:
                album_map[key] = _merge_album(album_map[key], alb)
                album_hits[key] += 1
            else:
                album_map[key] = alb
                album_hits[key] = 1
        for trk in res.tracks:
            tkey = (normalize_for_dedup(trk.artist), normalize_for_dedup(trk.title))
            if tkey not in track_map:
                track_map[tkey] = trk
        for art in res.artists:
            akey = normalize_for_dedup(art.name)
            if akey not in artist_map:
                artist_map[akey] = art

    query_tokens = {
        tok
        for tok in (normalize_for_dedup(w) for w in query.split())
        if len(tok) >= 2
    }

    def _score(key: tuple[str, str]) -> tuple[int, int, int]:
        alb = album_map[key]
        haystack = f"{alb.artist} {alb.title}".lower()
        norm_hay = normalize_for_dedup(haystack)
        token_hits = sum(1 for tok in query_tokens if tok in norm_hay)
        return (token_hits, album_hits[key], _PROVIDER_PRIORITY.get(alb.source, 0))

    # Sort albums by query relevance, cross-provider consensus, and metadata quality
    sorted_keys = sorted(album_map.keys(), key=_score, reverse=True)
    merged_albums = [album_map[k] for k in sorted_keys[:limit]]
    merged_tracks = list(track_map.values())[:limit]
    merged_artists = list(artist_map.values())[:limit]

    note_parts = []
    if active_sources:
        note_parts.append(f"Sloučeno ze zdrojů: {', '.join(dict.fromkeys(active_sources))}")
    note_parts.extend(warnings)

    return SearchResult(
        query=query,
        search_type=search_type,
        source=SourceType.MULTI,
        fallback_used=False,
        warning=" • ".join(note_parts) if note_parts else None,
        albums=merged_albums,
        tracks=merged_tracks,
        artists=merged_artists,
    )


class SearchService:
    """Orchestrates metadata search across Multi, iTunes, MusicBrainz, Deezer, Spotify, yt-dlp, and DuckDuckGo."""

    def __init__(
        self,
        *,
        spotify: SpotifyClient | None,
        deezer: DeezerProvider,
        ytdlp: YtDlpProvider,
        duckduckgo: DuckDuckGoProvider,
        itunes: ITunesProvider | None = None,
        musicbrainz: MusicBrainzProvider | None = None,
        repo: SQLiteRepository | None = None,
        default_provider: str = "spotify",
    ) -> None:
        self.spotify = spotify
        self.deezer = deezer
        self.ytdlp = ytdlp
        self.duckduckgo = duckduckgo
        self.itunes = itunes
        self.musicbrainz = musicbrainz
        self.repo = repo
        self.default_provider = default_provider

    async def _call_provider(
        self,
        name: str,
        query: str,
        search_type: str,
        limit: int,
    ) -> SearchResult | None:
        if name == "spotify":
            if self.spotify is None or not self.spotify.is_configured:
                return None
            return await self.spotify.search(query, search_type=search_type, limit=limit)
        if name == "itunes":
            if self.itunes is None:
                return None
            return await self.itunes.search(query, search_type=search_type, limit=limit)
        if name == "musicbrainz":
            if self.musicbrainz is None:
                return None
            return await self.musicbrainz.search(query, search_type=search_type, limit=limit)
        if name == "deezer":
            return await self.deezer.search(query, search_type=search_type, limit=limit)
        if name == "yt-dlp":
            return await self.ytdlp.search(query, search_type=search_type, limit=min(10, limit))
        if name == "duckduckgo":
            return await self.duckduckgo.search(query, search_type=search_type, limit=min(10, limit))
        return None

    async def search(
        self,
        query: str,
        search_type: str = "album",
        limit: int = 20,
        provider: str | None = None,
    ) -> SearchResult:
        """Search music using the configured provider (`multi` or a specific engine) with fallbacks."""
        clean_query = query.strip()
        if not clean_query:
            return SearchResult(query=clean_query, search_type=search_type)

        resolved_provider = (provider or self.default_provider or "multi").strip().lower()
        cache_key = f"{CACHE_VERSION}:{resolved_provider}:{search_type}:{limit}:{clean_query.lower()}"
        if self.repo is not None:
            cached = await self.repo.get_cached_search(cache_key)
            if cached is not None:
                return cached

        warning_parts: list[str] = []

        if resolved_provider == "multi":
            candidates = ["itunes", "deezer", "musicbrainz"]
            if self.spotify is not None and self.spotify.is_configured:
                candidates.insert(0, "spotify")

            tasks = [
                self._call_provider(name, clean_query, search_type, limit)
                for name in candidates
            ]
            raw_outcomes = await asyncio.gather(*tasks, return_exceptions=True)

            valid_results: list[SearchResult] = []
            for name, outcome in zip(candidates, raw_outcomes):
                if isinstance(outcome, Exception):
                    logger.warning("Multi-search provider %s failed: %s", name, outcome)
                    warning_parts.append(f"{name}: {outcome}")
                elif outcome is not None and _has_results(outcome):
                    valid_results.append(outcome)

            if valid_results:
                merged = _merge_multi_results(
                    clean_query, search_type, valid_results, limit, warning_parts
                )
                if self.repo is not None:
                    await self.repo.set_cached_search(cache_key, merged)
                return merged

            # All primary multi providers empty/failed -> try yt-dlp & DuckDuckGo
            fallback_chain = ["yt-dlp", "duckduckgo"]
        else:
            fallback_order = [
                resolved_provider,
                "spotify",
                "itunes",
                "deezer",
                "musicbrainz",
                "yt-dlp",
                "duckduckgo",
            ]
            # Preserve order without duplicates
            fallback_chain = list(dict.fromkeys(fallback_order))

        for idx, name in enumerate(fallback_chain):
            is_primary = idx == 0 and resolved_provider != "multi"
            if name == "spotify" and (self.spotify is None or not self.spotify.is_configured):
                if is_primary:
                    warning_parts.append("Spotify klíče nejsou nastaveny — použit fallback")
                continue
            if name == "itunes" and self.itunes is None:
                continue
            if name == "musicbrainz" and self.musicbrainz is None:
                continue

            try:
                res = await self._call_provider(name, clean_query, search_type, limit)
                if res is not None and _has_results(res):
                    if not is_primary:
                        res.fallback_used = True
                    if warning_parts:
                        res.warning = "; ".join(warning_parts)
                    # Never poison the primary provider's cache slot with a degraded fallback response
                    if self.repo is not None and not res.fallback_used:
                        await self.repo.set_cached_search(cache_key, res)
                    return res
                if is_primary:
                    warning_parts.append(f"{name} nevrátil žádné výsledky")
            except Exception as exc:
                logger.warning("Search provider %s failed: %s", name, exc)
                warning_parts.append(f"{name} nedostupné ({exc})")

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

        entity_key = f"{CACHE_VERSION}:album:{album.source.value}:{album.id}"
        if self.repo is not None:
            cached = await self.repo.get_cached_metadata(entity_key)
            if cached is not None and cached.tracks:
                return cached

        full_album: Album = album
        if album.source == SourceType.SPOTIFY and self.spotify is not None and self.spotify.is_configured:
            full_album = await self.spotify.get_album(album.id)
        elif album.source == SourceType.ITUNES and self.itunes is not None:
            full_album = await self.itunes.get_album(album.id)
        elif album.source == SourceType.DEEZER:
            full_album = await self.deezer.get_album(album.id)
        elif album.source == SourceType.MUSICBRAINZ and self.musicbrainz is not None:
            full_album = await self.musicbrainz.get_album(album.id)

        # Preserve any cross-provider enriched metadata (e.g. MusicBrainz genres/label merged in multi mode)
        if full_album is not album:
            if not full_album.genres and album.genres:
                full_album.genres = list(album.genres)
            for attr in (
                "original_date",
                "label",
                "catalog_number",
                "barcode",
                "country",
                "media_format",
                "release_type",
                "mb_release_id",
                "mb_release_group_id",
                "cover_fallback_url",
            ):
                if not getattr(full_album, attr) and getattr(album, attr):
                    setattr(full_album, attr, getattr(album, attr))
            for t in full_album.tracks:
                if not t.genres and full_album.genres:
                    t.genres = list(full_album.genres)
                for attr in (
                    "original_date",
                    "label",
                    "catalog_number",
                    "barcode",
                    "country",
                    "media_format",
                    "mb_release_id",
                    "mb_release_group_id",
                ):
                    if not getattr(t, attr) and getattr(full_album, attr):
                        setattr(t, attr, getattr(full_album, attr))

        if self.repo is not None and full_album.tracks:
            await self.repo.set_cached_metadata(entity_key, "album", full_album)
        return full_album
