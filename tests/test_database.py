"""Tests for SQLiteRepository persistence, caching, duplicate detection, and settings."""

from pathlib import Path

from flacify.db.repository import SQLiteRepository
from flacify.models import Album, DownloadStatus, QueueItem, SearchResult, SourceType, Track


async def test_sqlite_repository_crud_and_dedup(tmp_path: Path):
    repo = SQLiteRepository(tmp_path / "flacify.db")
    await repo.init()
    try:
        # Search cache hit & TTL expiry
        sr = SearchResult(
            query="pink floyd",
            source=SourceType.SPOTIFY,
            albums=[Album(id="1", title="DSOTM", artist="Pink Floyd", total_tracks=10)],
        )
        await repo.set_cached_search("album:20:pink floyd", sr, ttl_seconds=60)
        cached = await repo.get_cached_search("album:20:pink floyd")
        assert cached is not None
        assert cached.albums[0].title == "DSOTM"

        await repo.set_cached_search("expired", sr, ttl_seconds=-1)
        assert await repo.get_cached_search("expired") is None

        # Metadata cache
        alb = Album(id="a1", title="DSOTM", artist="Pink Floyd", total_tracks=10)
        await repo.set_cached_metadata("album:spotify:a1", "album", alb)
        cached_alb = await repo.get_cached_metadata("album:spotify:a1")
        assert cached_alb is not None and cached_alb.id == "a1"

        # Queue persistence
        t = Track(title="Money", artist="Pink Floyd", duration_s=382)
        item = QueueItem(id="q1", track=t, status=DownloadStatus.DOWNLOADING)
        await repo.upsert_queue_item(item)
        unfinished = await repo.load_unfinished_queue()
        assert len(unfinished) == 1
        assert unfinished[0].status == DownloadStatus.PENDING  # reset from DOWNLOADING

        # History & duplicate detection (±3s tolerance)
        await repo.record_download(
            title="Money",
            artist="Pink Floyd",
            album="DSOTM",
            year="1973",
            duration_s=382,
            source="yt-dlp",
            file_path="/tmp/06 - Money.flac",
            sample_rate=44100,
            bit_depth=16,
        )
        assert await repo.find_duplicate("money!", "Pink Floyd", 384) is not None
        assert await repo.find_duplicate("Money", "Pink Floyd", 200) is None

        # Settings overrides
        await repo.save_setting("max_concurrent_downloads", 2)
        await repo.save_setting("preferred_source", "tidal")
        overrides = await repo.get_settings_overrides()
        assert overrides["max_concurrent_downloads"] == 2
        assert overrides["preferred_source"] == "tidal"
    finally:
        await repo.close()
