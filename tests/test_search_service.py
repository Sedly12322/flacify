"""Tests for SearchService primary + fallback orchestration and SQLite caching."""

from pathlib import Path

from flacify.db.repository import SQLiteRepository
from flacify.models import Album, SearchResult, SourceType, Track
from flacify.core.search_service import SearchService


class _StubSpotify:
    def __init__(self, configured: bool, result: SearchResult | None = None, fail: bool = False):
        self.is_configured = configured
        self._result = result
        self._fail = fail

    async def search(self, query: str, search_type: str = "album", limit: int = 20):
        if self._fail:
            raise RuntimeError("Spotify down")
        return self._result or SearchResult(query=query, source=SourceType.SPOTIFY)

    async def get_album(self, album_id: str):
        raise NotImplementedError


class _StubDeezer:
    def __init__(self, result: SearchResult | None = None):
        self._result = result

    async def search(self, query: str, search_type: str = "album", limit: int = 20):
        return self._result or SearchResult(query=query, source=SourceType.DEEZER)

    async def get_album(self, album_id: str):
        return Album(id=album_id, title="Fallback Album", artist="Artist", tracks=[])


class _StubYtDlp:
    async def search(self, query: str, search_type: str = "album", limit: int = 10):
        return SearchResult(query=query, source=SourceType.YTDLP)


class _StubDDG:
    async def search(self, query: str, search_type: str = "album", limit: int = 10):
        return SearchResult(
            query=query,
            source=SourceType.DUCKDUCKGO,
            fallback_used=True,
            tracks=[Track(title="DDG Track", artist="Artist", source=SourceType.DUCKDUCKGO)],
        )


async def test_search_service_uses_spotify_then_falls_back(tmp_path: Path):
    repo = SQLiteRepository(tmp_path / "db.sqlite")
    await repo.init()
    try:
        # 1. Spotify succeeds and caches
        sp_ok = SearchResult(
            query="dsotm",
            source=SourceType.SPOTIFY,
            albums=[Album(id="sp1", title="The Dark Side of the Moon", artist="Pink Floyd")],
        )
        svc = SearchService(
            spotify=_StubSpotify(True, sp_ok),  # type: ignore[arg-type]
            deezer=_StubDeezer(),  # type: ignore[arg-type]
            ytdlp=_StubYtDlp(),  # type: ignore[arg-type]
            duckduckgo=_StubDDG(),  # type: ignore[arg-type]
            repo=repo,
        )
        r1 = await svc.search("dsotm")
        assert r1.source == SourceType.SPOTIFY
        assert not r1.fallback_used

        # 2. Spotify fails -> falls back to DuckDuckGo when Deezer & yt-dlp empty
        svc_fb = SearchService(
            spotify=_StubSpotify(True, fail=True),  # type: ignore[arg-type]
            deezer=_StubDeezer(),  # type: ignore[arg-type]
            ytdlp=_StubYtDlp(),  # type: ignore[arg-type]
            duckduckgo=_StubDDG(),  # type: ignore[arg-type]
            repo=None,
        )
        r2 = await svc_fb.search("obscure query")
        assert r2.source == SourceType.DUCKDUCKGO
        assert r2.fallback_used
        assert r2.tracks[0].title == "DDG Track"
    finally:
        await repo.close()
