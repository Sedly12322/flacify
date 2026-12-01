"""Tests for ITunesProvider, MusicBrainzProvider, and Multi-Search aggregation."""

import httpx
import respx

from flacify.core.search_service import SearchService
from flacify.models import Album, SearchResult, SourceType
from flacify.providers.deezer import DeezerProvider
from flacify.providers.duckduckgo import DuckDuckGoProvider
from flacify.providers.itunes import ITunesProvider
from flacify.providers.musicbrainz import MusicBrainzProvider
from flacify.providers.ytdlp_provider import YtDlpProvider


@respx.mock
async def test_itunes_provider_search_and_get_album():
    respx.get("https://itunes.apple.com/search").mock(
        return_value=httpx.Response(
            200,
            json={
                "results": [
                    {
                        "collectionId": 1065973699,
                        "collectionName": "The Dark Side of the Moon",
                        "artistName": "Pink Floyd",
                        "releaseDate": "1973-03-01T08:00:00Z",
                        "trackCount": 10,
                        "artworkUrl100": "https://is1-ssl.mzstatic.com/image/thumb/Music/100x100bb.jpg",
                        "collectionViewUrl": "https://music.apple.com/album/1065973699",
                    }
                ]
            },
        )
    )
    respx.get("https://itunes.apple.com/lookup").mock(
        return_value=httpx.Response(
            200,
            json={
                "results": [
                    {
                        "wrapperType": "collection",
                        "collectionId": 1065973699,
                        "collectionName": "The Dark Side of the Moon",
                        "artistName": "Pink Floyd",
                        "releaseDate": "1973-03-01T08:00:00Z",
                        "trackCount": 2,
                        "artworkUrl100": "https://is1-ssl.mzstatic.com/image/thumb/Music/100x100bb.jpg",
                    },
                    {
                        "wrapperType": "track",
                        "trackId": 1,
                        "trackName": "Speak to Me",
                        "artistName": "Pink Floyd",
                        "collectionName": "The Dark Side of the Moon",
                        "trackNumber": 1,
                        "discNumber": 1,
                        "trackTimeMillis": 90000,
                    },
                    {
                        "wrapperType": "track",
                        "trackId": 2,
                        "trackName": "Breathe",
                        "artistName": "Pink Floyd",
                        "collectionName": "The Dark Side of the Moon",
                        "trackNumber": 2,
                        "discNumber": 1,
                        "trackTimeMillis": 163000,
                    },
                ]
            },
        )
    )

    itunes = ITunesProvider()
    try:
        res = await itunes.search("Pink Floyd The Dark Side of the Moon")
        assert res.source == SourceType.ITUNES
        assert len(res.albums) == 1
        assert res.albums[0].resolved_year == "1973"
        assert res.albums[0].cover_url.endswith("/1000x1000bb.jpg")

        full = await itunes.get_album("1065973699")
        assert len(full.tracks) == 2
        assert full.tracks[1].title == "Breathe"
        assert full.tracks[1].duration_s == 163
    finally:
        await itunes.close()


@respx.mock
async def test_musicbrainz_provider_search_and_get_album():
    respx.get("https://musicbrainz.org/ws/2/release").mock(
        return_value=httpx.Response(
            200,
            json={
                "releases": [
                    {
                        "id": "mb-dsotm-1",
                        "title": "The Dark Side of the Moon",
                        "date": "1986",
                        "country": "JP",
                        "barcode": "4988006000018",
                        "status": "Official",
                        "track-count": 10,
                        "artist-credit": [{"name": "Pink Floyd"}],
                        "release-group": {
                            "id": "rg-dsotm",
                            "first-release-date": "1973-03-24",
                        },
                        "label-info": [
                            {"catalog-number": "CP35-3017", "label": {"name": "EMI"}}
                        ],
                        "media": [{"format": "CD", "track-count": 10}],
                    }
                ]
            },
        )
    )
    respx.get("https://musicbrainz.org/ws/2/release/mb-dsotm-1").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": "mb-dsotm-1",
                "title": "The Dark Side of the Moon",
                "date": "1986",
                "country": "JP",
                "barcode": "4988006000018",
                "status": "Official",
                "artist-credit": [{"name": "Pink Floyd"}],
                "release-group": {
                    "id": "rg-dsotm",
                    "first-release-date": "1973-03-24",
                    "genres": [
                        {"name": "progressive rock", "count": 12},
                        {"name": "psychedelic rock", "count": 8},
                    ],
                },
                "label-info": [
                    {"catalog-number": "CP35-3017", "label": {"name": "EMI"}}
                ],
                "cover-art-archive": {"front": False},
                "media": [
                    {
                        "position": 1,
                        "format": "CD",
                        "tracks": [
                            {
                                "id": "tr1",
                                "position": 1,
                                "title": "Speak to Me",
                                "length": 90000,
                                "recording": {"id": "rec1", "isrcs": ["GBN9Y1100076"]},
                            }
                        ],
                    }
                ],
            },
        )
    )

    mb = MusicBrainzProvider()
    try:
        res = await mb.search("Pink Floyd The Dark Side of the Moon")
        assert res.source == SourceType.MUSICBRAINZ
        assert len(res.albums) == 1
        assert res.albums[0].resolved_year == "1986"
        assert res.albums[0].original_year == "1973"
        assert res.albums[0].label == "EMI"
        assert res.albums[0].catalog_number == "CP35-3017"
        assert res.albums[0].cover_url == "https://coverartarchive.org/release/mb-dsotm-1/front-500"
        assert (
            res.albums[0].cover_fallback_url
            == "https://coverartarchive.org/release-group/rg-dsotm/front-500"
        )

        full = await mb.get_album("mb-dsotm-1")
        assert len(full.tracks) == 1
        assert full.genres == ["Progressive Rock", "Psychedelic Rock"]
        assert full.label == "EMI"
        assert full.catalog_number == "CP35-3017"
        assert full.barcode == "4988006000018"
        assert full.country == "JP"
        assert full.media_format == "CD"
        assert full.mb_release_id == "mb-dsotm-1"
        assert full.mb_release_group_id == "rg-dsotm"
        assert full.cover_url == "https://coverartarchive.org/release-group/rg-dsotm/front-500"
        assert full.tracks[0].isrc == "GBN9Y1100076"
        assert full.tracks[0].genres == ["Progressive Rock", "Psychedelic Rock"]
        assert full.tracks[0].mb_recording_id == "rec1"
        assert full.tracks[0].label == "EMI"
        assert full.tracks[0].duration_s == 90
    finally:
        await mb.close()


async def test_search_service_multi_merges_and_selects_explicit_provider():
    class StubITunes(ITunesProvider):
        async def search(self, query: str, search_type: str = "album", limit: int = 20):
            return SearchResult(
                query=query,
                search_type=search_type,
                source=SourceType.ITUNES,
                albums=[
                    Album(
                        id="it1",
                        title="The Dark Side of the Moon",
                        artist="Pink Floyd",
                        year="1973",
                        total_tracks=10,
                        cover_url="https://itunes.example/1000x1000bb.jpg",
                        source=SourceType.ITUNES,
                    )
                ],
            )

    class StubDeezer(DeezerProvider):
        async def search(self, query: str, search_type: str = "album", limit: int = 20):
            return SearchResult(
                query=query,
                search_type=search_type,
                source=SourceType.DEEZER,
                albums=[
                    Album(
                        id="dz1",
                        title="The Dark Side of the Moon",
                        artist="Pink Floyd",
                        year=None,
                        total_tracks=10,
                        source=SourceType.DEEZER,
                    ),
                    Album(
                        id="dz2",
                        title="Wish You Were Here",
                        artist="Pink Floyd",
                        year="1975",
                        total_tracks=5,
                        source=SourceType.DEEZER,
                    ),
                ],
            )

    class StubMB(MusicBrainzProvider):
        async def search(self, query: str, search_type: str = "album", limit: int = 20):
            return SearchResult(
                query=query,
                search_type=search_type,
                source=SourceType.MUSICBRAINZ,
                albums=[
                    Album(
                        id="mb1",
                        title="The Dark Side of the Moon",
                        artist="Pink Floyd",
                        year="1973",
                        total_tracks=10,
                        source=SourceType.MUSICBRAINZ,
                    )
                ],
            )

    it = StubITunes()
    dz = StubDeezer()
    mb = StubMB()
    ddg = DuckDuckGoProvider()
    svc = SearchService(
        spotify=None,
        deezer=dz,
        ytdlp=YtDlpProvider(),
        duckduckgo=ddg,
        itunes=it,
        musicbrainz=mb,
        default_provider="multi",
    )
    try:
        multi = await svc.search("Pink Floyd")
        assert multi.source == SourceType.MULTI
        assert len(multi.albums) == 2
        # Deduplicated DSOTM keeps higher-priority iTunes record + year + HD cover
        assert multi.albums[0].title == "The Dark Side of the Moon"
        assert multi.albums[0].source == SourceType.ITUNES
        assert multi.albums[0].resolved_year == "1973"

        only_mb = await svc.search("Pink Floyd", provider="musicbrainz")
        assert only_mb.source == SourceType.MUSICBRAINZ
        assert only_mb.albums[0].id == "mb1"
    finally:
        await it.close()
        await dz.close()
        await mb.close()
        await ddg.close()


@respx.mock
async def test_musicbrainz_dedup_indie_and_artist_discography_rg_lookup():
    # Album search returns duplicate releases in same release-group + an indie non-official release
    route = respx.get("https://musicbrainz.org/ws/2/release").mock(
        side_effect=[
            httpx.Response(
                200,
                json={
                    "releases": [
                        {
                            "id": "rel-bootleg",
                            "title": "Draining Love Story",
                            "status": "Bootleg",
                            "track-count": 9,
                            "artist-credit": [{"name": "Sewerslvt"}],
                            "release-group": {"id": "rg-dls", "primary-type": "Album"},
                        },
                        {
                            "id": "rel-official",
                            "title": "Draining Love Story",
                            "date": "2020-01-25",
                            "status": "Official",
                            "track-count": 10,
                            "artist-credit": [{"name": "Sewerslvt"}],
                            "release-group": {"id": "rg-dls", "primary-type": "Album"},
                            "label-info": [{"label": {"name": "Geometric Lullaby"}}],
                        },
                        {
                            "id": "rel-indie",
                            "title": "The World Is Fvcked",
                            "date": "2020-12-04",
                            "track-count": 7,
                            "artist-credit": [{"name": "Sewerslvt"}],
                            "release-group": {"id": "rg-twif", "primary-type": "EP"},
                        },
                    ]
                },
            ),
            # Second call: get_album("rg:rg-dls") browses releases for rg-dls
            httpx.Response(
                200,
                json={
                    "releases": [
                        {
                            "id": "rel-official",
                            "title": "Draining Love Story",
                            "date": "2020-01-25",
                            "status": "Official",
                            "artist-credit": [{"name": "Sewerslvt"}],
                            "release-group": {
                                "id": "rg-dls",
                                "primary-type": "Album",
                                "genres": [{"name": "breakcore", "count": 5}],
                            },
                            "media": [
                                {
                                    "position": 1,
                                    "format": "Digital Media",
                                    "tracks": [
                                        {
                                            "id": "t1",
                                            "position": 1,
                                            "title": "Love is a Mighty Big Word",
                                            "length": 140000,
                                            "recording": {"id": "rec-dls-1", "isrcs": []},
                                        }
                                    ],
                                }
                            ],
                        }
                    ]
                },
            ),
        ]
    )
    respx.get("https://musicbrainz.org/ws/2/artist").mock(
        return_value=httpx.Response(
            200,
            json={"artists": [{"id": "art-sew", "name": "Sewerslvt"}]},
        )
    )
    respx.get("https://musicbrainz.org/ws/2/release-group").mock(
        return_value=httpx.Response(
            200,
            json={
                "release-groups": [
                    {
                        "id": "rg-dls",
                        "title": "Draining Love Story",
                        "primary-type": "Album",
                        "first-release-date": "2020-01-25",
                        "genres": [{"name": "breakcore", "count": 5}],
                    },
                    {
                        "id": "rg-sng",
                        "title": "Lexapro Delirium",
                        "primary-type": "Single",
                        "first-release-date": "2020-05-01",
                    },
                ]
            },
        )
    )

    from flacify.core.rate_limit import AsyncRateLimiter

    mb = MusicBrainzProvider(rate_limiter=AsyncRateLimiter(rate_per_sec=100.0, capacity=10))
    try:
        alb_res = await mb.search("sewerslvt", search_type="album", limit=10)
        # Uses artist:(...) OR release:(...)
        sent_query = route.calls[0].request.url.params["query"]
        assert "artist:(sewerslvt) OR release:(sewerslvt)" == sent_query
        # Deduplicated to 2 release-groups, picking Official rel-official and keeping indie rel-indie
        assert len(alb_res.albums) == 2
        assert alb_res.albums[0].id == "rel-official"
        assert alb_res.albums[1].id == "rel-indie"

        art_res = await mb.search("sewerslvt", search_type="artist", limit=10)
        assert len(art_res.albums) == 2
        assert art_res.albums[0].id == "rg:rg-dls"
        assert art_res.albums[0].release_type == "Album"

        full = await mb.get_album("rg:rg-dls")
        assert full.id == "rel-official"
        assert full.genres == ["Breakcore"]
        assert full.tracks[0].title == "Love is a Mighty Big Word"
    finally:
        await mb.close()


async def test_search_service_does_not_cache_degraded_fallback(tmp_path):
    from flacify.db.repository import SQLiteRepository

    repo = SQLiteRepository(tmp_path / "cache.db")
    await repo.init()

    class FailingMB(MusicBrainzProvider):
        def __init__(self):
            self.calls = 0

        async def search(self, query: str, search_type: str = "album", limit: int = 20):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("transient 503")
            return SearchResult(
                query=query,
                search_type=search_type,
                source=SourceType.MUSICBRAINZ,
                albums=[Album(id="mb-ok", title="Recovered", artist="Band", source=SourceType.MUSICBRAINZ)],
            )

    class StubDZ(DeezerProvider):
        async def search(self, query: str, search_type: str = "album", limit: int = 20):
            return SearchResult(
                query=query,
                search_type=search_type,
                source=SourceType.DEEZER,
                albums=[Album(id="dz-fb", title="Fallback", artist="Band", source=SourceType.DEEZER)],
            )

    mb = FailingMB()
    dz = StubDZ()
    ddg = DuckDuckGoProvider()
    svc = SearchService(
        spotify=None,
        deezer=dz,
        ytdlp=YtDlpProvider(),
        duckduckgo=ddg,
        musicbrainz=mb,
        repo=repo,
        default_provider="musicbrainz",
    )
    try:
        # 1st call: MB fails -> falls back to Deezer (must NOT poison musicbrainz cache!)
        r1 = await svc.search("band", provider="musicbrainz")
        assert r1.source == SourceType.DEEZER
        assert r1.fallback_used is True

        # 2nd call: MB recovers -> gets real MusicBrainz result, not cached Deezer fallback!
        r2 = await svc.search("band", provider="musicbrainz")
        assert r2.source == SourceType.MUSICBRAINZ
        assert r2.albums[0].id == "mb-ok"
    finally:
        await dz.close()
        await ddg.close()
        await repo.close()
