"""Tests for Spotify, Deezer, Tidal, DuckDuckGo, and yt-dlp DRM blocking."""

import httpx
import pytest
import respx

from flacify.exceptions import DRMProtectedError, SourceUnavailableError
from flacify.models import SourceType, Track
from flacify.providers.deezer import DeezerProvider
from flacify.providers.duckduckgo import DuckDuckGoProvider
from flacify.providers.spotify import SpotifyClient
from flacify.providers.tidal import TidalProvider
from flacify.providers.ytdlp_provider import (
    YtDlpProvider,
    _build_search_queries,
    _select_best_candidate,
)


@respx.mock
async def test_spotify_oauth_and_55_track_album_pagination():
    respx.post("https://accounts.spotify.com/api/token").mock(
        return_value=httpx.Response(200, json={"access_token": "tok123", "expires_in": 3600})
    )
    page1_tracks = [
        {"id": f"t{i}", "name": f"Track {i}", "track_number": i, "duration_ms": 180000, "artists": [{"name": "Band"}]}
        for i in range(1, 51)
    ]
    page2_tracks = [
        {"id": f"t{i}", "name": f"Track {i}", "track_number": i, "duration_ms": 180000, "artists": [{"name": "Band"}]}
        for i in range(51, 56)
    ]
    respx.get("https://api.spotify.com/v1/albums/alb55").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": "alb55",
                "name": "Mega Anthology",
                "release_date": "2020-05-01",
                "total_tracks": 55,
                "artists": [{"name": "Band"}],
                "images": [{"url": "https://img.example/cover.jpg"}],
                "tracks": {
                    "items": page1_tracks,
                    "next": "https://api.spotify.com/v1/albums/alb55/tracks?offset=50",
                },
            },
        )
    )
    respx.get("https://api.spotify.com/v1/albums/alb55/tracks?offset=50").mock(
        return_value=httpx.Response(200, json={"items": page2_tracks, "next": None})
    )
    respx.get("https://api.spotify.com/v1/tracks").mock(
        return_value=httpx.Response(200, json={"tracks": []})
    )

    client = SpotifyClient("cid", "csec")
    try:
        album = await client.get_album("alb55")
        assert album.title == "Mega Anthology"
        assert album.resolved_year == "2020"
        assert len(album.tracks) == 55
        assert album.tracks[-1].track_number == 55
    finally:
        await client.close()


@respx.mock
async def test_deezer_blocks_commercial_drm_and_allows_custom_endpoint():
    respx.get("https://api.deezer.com/track/isrc:GB123").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": 999,
                "title": "Money",
                "link": "https://www.deezer.com/track/999",
                "duration": 382,
            },
        )
    )
    track = Track(title="Money", artist="Pink Floyd", isrc="GB123")

    # Commercial Deezer stream -> strictly raises DRMProtectedError
    dz_commercial = DeezerProvider()
    try:
        with pytest.raises(DRMProtectedError) as exc_info:
            await dz_commercial.resolve_stream(track)
        assert exc_info.value.external_url == "https://www.deezer.com/track/999"
    finally:
        await dz_commercial.close()

    # Custom unencrypted endpoint -> resolves StreamCandidate
    dz_custom = DeezerProvider(custom_flac_url="http://127.0.0.1:9000/tracks/{id}.flac")
    try:
        cand = await dz_custom.resolve_stream(track)
        assert cand.provider == SourceType.DEEZER
        assert cand.url == "http://127.0.0.1:9000/tracks/999.flac"
        assert not cand.is_drm
    finally:
        await dz_custom.close()


@respx.mock
async def test_tidal_blocks_commercial_drm():
    respx.get("https://openapi.tidal.com/v2/tracks").mock(
        return_value=httpx.Response(200, json={"data": [{"id": "777"}]})
    )
    tidal = TidalProvider(access_token="tok")
    track = Track(title="Time", artist="Pink Floyd", isrc="GBN9Y1100083")
    try:
        with pytest.raises(DRMProtectedError) as exc_info:
            await tidal.resolve_stream(track)
        assert "777" in (exc_info.value.external_url or "")
    finally:
        await tidal.close()


async def test_ytdlp_blocks_drm_media(tmp_path):
    class FakeDRMDownloader:
        def __init__(self, opts):
            self.opts = opts

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def extract_info(self, query, download=False):
            return {
                "id": "drm1",
                "title": "Protected Song",
                "webpage_url": "https://www.youtube.com/watch?v=drm1",
                "is_drm": True,
                "formats": [{"has_drm": True}],
            }

    provider = YtDlpProvider(ydl_cls=FakeDRMDownloader)  # type: ignore[arg-type]
    track = Track(title="Protected Song", artist="Artist")
    with pytest.raises(DRMProtectedError):
        await provider.download_audio(track, tmp_path)


@respx.mock
async def test_duckduckgo_fallback_parses_results():
    respx.get("https://api.duckduckgo.com/").mock(
        return_value=httpx.Response(
            200,
            json={
                "RelatedTopics": [
                    {
                        "FirstURL": "https://www.youtube.com/watch?v=abc123",
                        "Text": "Pink Floyd - Time",
                    }
                ]
            },
        )
    )
    respx.post("https://html.duckduckgo.com/html/").mock(
        return_value=httpx.Response(
            200,
            text='<a class="result__a" href="https://www.deezer.com/album/123">Pink Floyd - DSOTM</a>',
        )
    )
    ddg = DuckDuckGoProvider()
    try:
        res = await ddg.search("Pink Floyd Time", limit=5)
        assert res.fallback_used
        assert len(res.tracks) == 2
        assert res.tracks[0].youtube_url == "https://www.youtube.com/watch?v=abc123"
        assert res.tracks[1].deezer_url == "https://www.deezer.com/album/123"
    finally:
        await ddg.close()


def test_ytdlp_rejects_full_albums_and_picks_exact_single_track():
    track = Track(
        id="lvst1",
        title="Lvstlove",
        artist="Cynthoni",
        album="Draining Love Story (In the Eyes of Cynthoni)",
        duration_s=366,
    )
    queries = _build_search_queries(track)
    assert queries[0] == "Cynthoni Lvstlove"
    assert not queries[0].endswith(" audio")

    entries = [
        {"id": "alb1", "title": "Cynthoni - THE GRAPHIC REALITY (Full Album)", "duration": 4407, "channel": "Cynthoni"},
        {"id": "ep1", "title": "Sewerslvt Presents: @Cynthoni, Pt. 1 - EP", "duration": 1249, "channel": "Sewerslvt and Cynthoni"},
        {"id": "mix1", "title": "Cynthoni - Lvstlove (Night Drive At 177mph Mix)", "duration": 775, "channel": "Cynthoni"},
        {"id": "rem1", "title": "Cynthoni - Lvstlove [Sereni Remix]", "duration": 217, "channel": "MEKHANE"},
        {"id": "ok1", "title": "Cynthoni - Lvstlove", "duration": 367, "channel": "Cynthoni"},
    ]
    chosen = _select_best_candidate(entries, track)
    assert chosen is not None
    assert chosen["id"] == "ok1"


async def test_ytdlp_download_falls_back_to_secondary_query_or_rejects_all_albums(tmp_path):
    class FakeMultiQueryYdl:
        def __init__(self, opts):
            self.opts = opts

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def prepare_filename(self, info):
            return str(tmp_path / "out.webm")

        def extract_info(self, query, download=False):
            if query.startswith("ytsearch8:Artist Song") and "Topic" not in query:
                return {
                    "entries": [
                        {"id": "full", "title": "Artist - Full Album Stream", "duration": 3600, "channel": "Artist"},
                    ]
                }
            if query.startswith("ytsearch8:Artist Song Topic"):
                return {
                    "entries": [
                        {"id": "topic1", "title": "Song", "duration": 201, "channel": "Artist - Topic", "url": "topic1"},
                    ]
                }
            if "watch?v=topic1" in query:
                out_file = tmp_path / "out.webm"
                if download:
                    out_file.write_bytes(b"audio")
                return {
                    "id": "topic1",
                    "title": "Song",
                    "duration": 201,
                    "webpage_url": "https://www.youtube.com/watch?v=topic1",
                    "formats": [{"has_drm": False}],
                }
            return {"entries": []}

    provider = YtDlpProvider(ydl_cls=FakeMultiQueryYdl)  # type: ignore[arg-type]
    track = Track(id="t1", title="Song", artist="Artist", duration_s=200)
    path, url = await provider.download_audio(track, tmp_path)
    assert path.exists()
    assert url == "https://www.youtube.com/watch?v=topic1"

    class AlwaysAlbumYdl:
        def __init__(self, opts):
            self.opts = opts

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def extract_info(self, query, download=False):
            return {
                "entries": [
                    {"id": "full", "title": "Artist - Full Album Stream", "duration": 4200, "channel": "Artist"},
                    {"id": "mix", "title": "Artist 1 hour DJ Set", "duration": 3600, "channel": "DJ"},
                ]
            }

    bad_provider = YtDlpProvider(ydl_cls=AlwaysAlbumYdl)  # type: ignore[arg-type]
    with pytest.raises(SourceUnavailableError):
        await bad_provider.download_audio(track, tmp_path)
