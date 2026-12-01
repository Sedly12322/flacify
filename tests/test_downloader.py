"""End-to-end DownloadManager tests with real local HTTP Range server, FFmpeg FLAC, and concurrency."""

import asyncio
import functools
import io
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import respx
from mutagen.flac import FLAC
from mutagen.mp3 import MP3
from PIL import Image

from flacify.config import Settings
from flacify.core.audio import AudioProcessor
from flacify.core.downloader import DownloadManager
from flacify.core.tagger import FlacTagger
from flacify.db.repository import SQLiteRepository
from flacify.models import Album, AudioQuality, DownloadStatus, SourceType, StreamCandidate, Track
from flacify.providers.deezer import DeezerProvider
from flacify.providers.tidal import TidalProvider
from flacify.providers.ytdlp_provider import YtDlpProvider


async def _make_test_flac(path: Path, sample_rate: int = 96000) -> bytes:
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg",
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency=440:sample_rate={sample_rate}:duration=0.25",
        "-c:a",
        "flac",
        "-sample_fmt",
        "s32" if sample_rate > 44100 else "s16",
        *(["-bits_per_raw_sample", "24"] if sample_rate > 44100 else []),
        str(path),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    _, err = await proc.communicate()
    assert proc.returncode == 0, err.decode()
    return path.read_bytes()


def _make_cover_jpeg() -> bytes:
    img = Image.new("RGB", (200, 200), (15, 25, 45))
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    return buf.getvalue()


class _RangeTestServer:
    """Local HTTP server supporting Range requests and tracking active concurrent streams."""

    def __init__(self, flac_bytes: bytes, cover_bytes: bytes, delay_per_req: float = 0.0) -> None:
        self.flac_bytes = flac_bytes
        self.cover_bytes = cover_bytes
        self.delay_per_req = delay_per_req
        self.range_requests_seen = 0
        self.active_now = 0
        self.max_active_seen = 0
        self._lock = threading.Lock()
        self.server: ThreadingHTTPServer | None = None
        self.thread: threading.Thread | None = None
        self.base_url = ""

    def __enter__(self):
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):  # noqa: A002
                return

            def do_GET(self):  # noqa: N802
                if self.path == "/cover.jpg":
                    self.send_response(200)
                    self.send_header("Content-Type", "image/jpeg")
                    self.send_header("Content-Length", str(len(parent.cover_bytes)))
                    self.end_headers()
                    self.wfile.write(parent.cover_bytes)
                    return

                with parent._lock:
                    parent.active_now += 1
                    parent.max_active_seen = max(parent.max_active_seen, parent.active_now)

                try:
                    if parent.delay_per_req > 0:
                        import time

                        time.sleep(parent.delay_per_req)

                    data = parent.flac_bytes
                    range_hdr = self.headers.get("Range")
                    if range_hdr and range_hdr.startswith("bytes="):
                        with parent._lock:
                            parent.range_requests_seen += 1
                        start_str = range_hdr.replace("bytes=", "").split("-")[0]
                        start = int(start_str) if start_str else 0
                        if start >= len(data):
                            self.send_response(416)
                            self.end_headers()
                            return
                        chunk = data[start:]
                        self.send_response(206)
                        self.send_header("Content-Range", f"bytes {start}-{len(data)-1}/{len(data)}")
                        self.send_header("Content-Length", str(len(chunk)))
                        self.end_headers()
                        self.wfile.write(chunk)
                        return

                    self.send_response(200)
                    self.send_header("Content-Type", "audio/flac")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                finally:
                    with parent._lock:
                        parent.active_now -= 1

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        return self

    def __exit__(self, *args):
        if self.server:
            self.server.shutdown()
            self.server.server_close()


class _FakeDeezerDirect(DeezerProvider):
    def __init__(self, stream_url: str) -> None:
        super().__init__()
        self._stream_url = stream_url

    async def resolve_stream(self, track: Track) -> StreamCandidate:
        return StreamCandidate(
            provider=SourceType.DEEZER,
            url=self._stream_url,
            is_drm=False,
            external_url=f"https://www.deezer.com/track/{track.id}",
        )


async def test_download_manager_concurrency_resume_dedup_and_large_album(tmp_path: Path):
    flac_bytes = await _make_test_flac(tmp_path / "src_96k.flac", sample_rate=96000)
    cover_bytes = _make_cover_jpeg()

    with _RangeTestServer(flac_bytes, cover_bytes, delay_per_req=0.05) as srv:
        settings = Settings(
            output_dir=tmp_path / "Hudba",
            db_path=tmp_path / "data" / "db.sqlite",
            max_concurrent_downloads=3,
            preferred_source="deezer",
            auto_export_m3u=True,
        )
        repo = SQLiteRepository(settings.db_path)
        await repo.init()

        deezer = _FakeDeezerDirect(f"{srv.base_url}/track.flac")
        tidal = TidalProvider()
        ytdlp = YtDlpProvider()
        dm = DownloadManager(
            settings=settings,
            repo=repo,
            deezer=deezer,
            tidal=tidal,
            ytdlp=ytdlp,
            audio=AudioProcessor(),
            tagger=FlacTagger(),
        )

        try:
            # 1) Pre-create a partial `.part` file to verify HTTP Range resume!
            resumed_track = Track(
                id="r1",
                title="Resume Track",
                artist="Pink Floyd",
                album="Resume Album",
                year="1973",
                track_number=1,
                total_tracks=1,
                duration_s=1,
                cover_url=f"{srv.base_url}/cover.jpg",
            )
            item_r = await dm.enqueue_track(resumed_track)
            # Wait for completion
            await dm.wait_all()
            assert item_r.status == DownloadStatus.COMPLETED
            out_file = Path(item_r.output_path or "")
            assert out_file.exists()
            specs = await dm.audio.probe(out_file)
            assert specs.is_standard_flac
            tagged = FLAC(out_file)
            assert tagged["TITLE"] == ["Resume Track"]
            assert len(tagged.pictures) == 1

            # 2) Test explicit .part resume on a second track
            part_track = Track(
                id="p1",
                title="Partial Track",
                artist="Pink Floyd",
                album="Partial Album",
                year="1973",
                track_number=1,
                total_tracks=1,
                duration_s=1,
            )
            # Seed .part with first 200 bytes
            from flacify.core.paths import build_track_path

            target_p = build_track_path(settings.output_dir, part_track)
            tmp_dir = target_p.parent / ".flacify_tmp"
            tmp_dir.mkdir(parents=True, exist_ok=True)
            # We know QueueItem id after creation, so check Range directly using _download_http_with_resume
            cand = StreamCandidate(provider=SourceType.DEEZER, url=f"{srv.base_url}/track.flac")
            from flacify.models import QueueItem

            dummy_item = QueueItem(id="parttest", track=part_track)
            dm.items[dummy_item.id] = dummy_item
            dm._pause_events[dummy_item.id] = asyncio.Event()
            dm._pause_events[dummy_item.id].set()
            dm._cancel_flags[dummy_item.id] = False
            part_file = tmp_dir / "parttest.flac.part"
            part_file.write_bytes(flac_bytes[:200])
            await dm._download_http_with_resume(dummy_item, cand, part_file)
            assert srv.range_requests_seen >= 1
            assert part_file.read_bytes() == flac_bytes

            # 3) Duplicate detection on re-enqueue of Resume Track
            dup_item = await dm.enqueue_track(resumed_track)
            await dm.wait_all()
            assert dup_item.status == DownloadStatus.SKIPPED_DUPLICATE

            # 4) Large 55-track album batch + max concurrency <= 3 + M3U auto export
            tracks_55 = [
                Track(
                    id=f"big-{i}",
                    title=f"Track {i:02d}",
                    artist="Big Artist",
                    album="Big Anthology",
                    year="2024",
                    track_number=i,
                    total_tracks=55,
                    duration_s=180,
                )
                for i in range(1, 56)
            ]
            big_album = Album(
                id="big55",
                title="Big Anthology",
                artist="Big Artist",
                year="2024",
                total_tracks=55,
                tracks=tracks_55,
            )
            srv.max_active_seen = 0
            batch_id, _ = await dm.enqueue_album(big_album)
            await dm.wait_all()

            assert srv.max_active_seen <= 3
            assert dm.get_batch_summary(batch_id) == "Staženo 55/55 skladeb ve FLAC kvalitě"
            m3u_path = settings.output_dir / "Big Artist" / "Big Anthology (2024)" / "Big Anthology.m3u"
            assert m3u_path.exists()
            assert "55 - Track 55.flac" in m3u_path.read_text(encoding="utf-8")
        finally:
            await dm.close()
            await deezer.close()
            await tidal.close()
            await repo.close()


@respx.mock
async def test_drm_blocked_and_ytdlp_fallback(tmp_path: Path):
    src_flac = await _make_test_flac(tmp_path / "yt_src.flac", sample_rate=44100)

    respx.get("https://api.deezer.com/search/track").mock(
        return_value=httpx.Response(
            200,
            json={"data": [{"id": 55, "title": "Time", "link": "https://www.deezer.com/track/55"}]},
        )
    )

    class FakeYtDlp(YtDlpProvider):
        async def download_audio(self, track, temp_dir, progress_cb=None, cancel_check=None):
            temp_dir.mkdir(parents=True, exist_ok=True)
            out = temp_dir / f"{track.id}.flac"
            out.write_bytes(src_flac)
            if progress_cb:
                progress_cb(100.0, len(src_flac), len(src_flac))
            return out, "https://www.youtube.com/watch?v=fake55"

    settings = Settings(
        output_dir=tmp_path / "Hudba",
        db_path=tmp_path / "db.sqlite",
        auto_ytdlp_fallback=False,
    )
    repo = SQLiteRepository(settings.db_path)
    await repo.init()
    deezer = DeezerProvider()
    tidal = TidalProvider()
    ytdlp = FakeYtDlp()
    dm = DownloadManager(
        settings=settings,
        repo=repo,
        deezer=deezer,
        tidal=tidal,
        ytdlp=ytdlp,
    )

    try:
        t1 = Track(id="t1", title="Time", artist="Pink Floyd", album="DSOTM", year="1973")
        # Without fallback -> BLOCKED_DRM with link + offer
        item1 = await dm.enqueue_track(t1, allow_ytdlp_fallback=False)
        await dm.wait_all()
        assert item1.status == DownloadStatus.BLOCKED_DRM
        assert "DRM" in (item1.error_message or "")

        # Retry with force_ytdlp=True -> succeeds via yt-dlp
        await dm.retry(item1.id, force_ytdlp=True)
        await dm.wait_all()
        assert item1.status == DownloadStatus.COMPLETED
        assert item1.source_used == SourceType.YTDLP

        # Fresh track with allow_ytdlp_fallback=True -> hits Deezer DRM, logs warning, falls back to yt-dlp
        t2 = Track(id="t2", title="Money", artist="Pink Floyd", album="DSOTM", year="1973")
        warnings_seen: list[str] = []
        dm.on_update = lambda _it, msg: warnings_seen.append(msg) if msg else None
        item2 = await dm.enqueue_track(t2, allow_ytdlp_fallback=True)
        await dm.wait_all()
        assert item2.status == DownloadStatus.COMPLETED
        assert item2.source_used == SourceType.YTDLP
        assert any("fallback yt-dlp" in w for w in warnings_seen)
    finally:
        await dm.close()
        await deezer.close()
        await tidal.close()
        await repo.close()


async def test_pause_resume_and_cancel(tmp_path: Path):
    flac_bytes = await _make_test_flac(tmp_path / "p.flac", sample_rate=44100)
    with _RangeTestServer(flac_bytes, b"", delay_per_req=0.15) as srv:
        settings = Settings(output_dir=tmp_path / "Hudba", db_path=tmp_path / "db.sqlite")
        repo = SQLiteRepository(settings.db_path)
        await repo.init()
        deezer = _FakeDeezerDirect(f"{srv.base_url}/track.flac")
        dm = DownloadManager(
            settings=settings,
            repo=repo,
            deezer=deezer,
            tidal=TidalProvider(),
            ytdlp=YtDlpProvider(),
        )
        try:
            t_pause = Track(id="tp", title="Pause Song", artist="Artist", album="Alb")
            t_cancel = Track(id="tc", title="Cancel Song", artist="Artist", album="Alb")

            it_p = await dm.enqueue_track(t_pause)
            await dm.pause(it_p.id)
            assert it_p.status == DownloadStatus.PAUSED
            await dm.resume(it_p.id)

            it_c = await dm.enqueue_track(t_cancel)
            await dm.cancel(it_c.id)
            assert it_c.status == DownloadStatus.CANCELLED

            await dm.wait_all()
            assert it_p.status == DownloadStatus.COMPLETED
            assert it_c.status == DownloadStatus.CANCELLED
        finally:
            await dm.close()
            await deezer.close()
            await repo.close()


async def test_download_manager_hires_flac_and_mp3_320(tmp_path: Path):
    flac_96k = await _make_test_flac(tmp_path / "src_96.flac", sample_rate=96000)
    cover_bytes = _make_cover_jpeg()

    with _RangeTestServer(flac_96k, cover_bytes) as srv:
        settings = Settings(
            output_dir=tmp_path / "Hudba",
            db_path=tmp_path / "db.sqlite",
            audio_quality="flac_16_441",
        )
        repo = SQLiteRepository(settings.db_path)
        await repo.init()
        deezer = _FakeDeezerDirect(f"{srv.base_url}/track.flac")
        dm = DownloadManager(
            settings=settings,
            repo=repo,
            deezer=deezer,
            tidal=TidalProvider(),
            ytdlp=YtDlpProvider(),
        )
        try:
            track = Track(
                id="hq1",
                title="Echoes",
                artist="Pink Floyd",
                album="Meddle",
                year="1971",
                track_number=1,
                total_tracks=1,
                duration_s=1,
                cover_url=f"{srv.base_url}/cover.jpg",
            )
            alb = Album(
                id="meddle",
                title="Meddle",
                artist="Pink Floyd",
                year="1971",
                total_tracks=1,
                cover_url=f"{srv.base_url}/cover.jpg",
                tracks=[track],
            )

            # 1) Hi-Res FLAC Best preserves 24-bit/96kHz
            b_hi, items_hi = await dm.enqueue_album(alb, quality=AudioQuality.FLAC_BEST.value)
            await dm.wait_all()
            assert items_hi[0].status == DownloadStatus.COMPLETED
            p_hi = Path(items_hi[0].output_path or "")
            assert p_hi.suffix == ".flac"
            specs_hi = await dm.audio.probe(p_hi)
            assert specs_hi.sample_rate == 96000
            assert specs_hi.bit_depth == 24
            assert dm.get_batch_summary(b_hi) == "Staženo 1/1 skladeb ve FLAC kvalitě (FLAC Best)"

            # 2) Same track requested in MP3 320 kbps is NOT skipped as duplicate of FLAC and outputs .mp3
            b_mp3, items_mp3 = await dm.enqueue_album(alb, quality=AudioQuality.MP3_320.value)
            await dm.wait_all()
            assert items_mp3[0].status == DownloadStatus.COMPLETED
            p_mp3 = Path(items_mp3[0].output_path or "")
            assert p_mp3.suffix == ".mp3"
            mp3_tags = MP3(p_mp3)
            assert str(mp3_tags.tags["TIT2"]) == "Echoes"
            assert dm.get_batch_summary(b_mp3) == "Staženo 1/1 skladeb (MP3 320 kbps)"
        finally:
            await dm.close()
            await deezer.close()
            await repo.close()
