"""Textual TUI pilot tests for search, destination picker, cover zoom, queue, FLAC Checker, and settings."""

import asyncio
import io
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from PIL import Image, ImageDraw

from flacify.config import Settings
from flacify.core.audio import AudioProcessor
from flacify.core.downloader import DownloadManager
from flacify.core.search_service import SearchService
from flacify.core.tagger import FlacTagger
from flacify.db.repository import SQLiteRepository
from flacify.models import Album, SearchResult, SourceType, StreamCandidate, Track
from flacify.providers.deezer import DeezerProvider
from flacify.providers.tidal import TidalProvider
from flacify.providers.ytdlp_provider import YtDlpProvider
from flacify.tui.app import FlacifyApp
from flacify.tui.modals import CoverZoomModal


async def _make_test_flac(path: Path, sample_rate: int = 44100) -> bytes:
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg",
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "lavfi",
        "-i",
        f"anoisesrc=color=white:sample_rate={sample_rate}:duration=0.4:amplitude=0.3",
        "-c:a",
        "flac",
        "-sample_fmt",
        "s16",
        str(path),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    _, err = await proc.communicate()
    assert proc.returncode == 0, err.decode()
    return path.read_bytes()


def _make_cover_jpeg() -> bytes:
    """Create a stylized prism-like Dark Side of the Moon style test cover JPEG."""
    img = Image.new("RGB", (400, 400), (10, 12, 18))
    draw = ImageDraw.Draw(img)
    draw.polygon([(200, 90), (110, 290), (290, 290)], outline=(230, 240, 255), fill=(25, 30, 45))
    draw.line([(0, 210), (155, 190)], fill=(255, 255, 255), width=6)
    rainbow = [(255, 60, 60), (255, 165, 0), (255, 235, 59), (76, 175, 80), (33, 150, 243), (156, 39, 176)]
    for idx, col in enumerate(rainbow):
        y = 185 + idx * 8
        draw.line([(245, 195 + idx * 2), (400, y + 30)], fill=col, width=7)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=95)
    return buf.getvalue()


class _SimpleMediaServer:
    def __init__(self, flac_bytes: bytes, cover_bytes: bytes) -> None:
        self.flac_bytes = flac_bytes
        self.cover_bytes = cover_bytes
        self.server: ThreadingHTTPServer | None = None
        self.thread: threading.Thread | None = None
        self.base_url = ""

    def __enter__(self):
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):  # noqa: A002
                return

            def do_GET(self):  # noqa: N802
                body = parent.cover_bytes if self.path == "/cover.jpg" else parent.flac_bytes
                ctype = "image/jpeg" if self.path == "/cover.jpg" else "audio/flac"
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base_url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        return self

    def __exit__(self, *args):
        if self.server:
            self.server.shutdown()
            self.server.server_close()


def _dsotm_album(cover_url: str) -> Album:
    titles = [
        ("Speak to Me", 90),
        ("Breathe (In the Air)", 163),
        ("On the Run", 216),
        ("Time", 413),
        ("The Great Gig in the Sky", 284),
        ("Money", 382),
        ("Us and Them", 469),
        ("Any Colour You Like", 206),
        ("Brain Damage", 228),
        ("Eclipse", 123),
    ]
    tracks = [
        Track(
            id=f"dsotm-{i}",
            title=name,
            artist="Pink Floyd",
            album="The Dark Side of the Moon",
            album_artist="Pink Floyd",
            year="1973",
            track_number=i,
            total_tracks=10,
            duration_s=dur,
            cover_url=cover_url,
            source=SourceType.SPOTIFY,
            spotify_url=f"https://open.spotify.com/track/dsotm-{i}",
        )
        for i, (name, dur) in enumerate(titles, start=1)
    ]
    return Album(
        id="4LH4d3cOWNNsVw41Gqt2kv",
        title="The Dark Side of the Moon",
        artist="Pink Floyd",
        release_date="1973-03-01",
        year="1973",
        total_tracks=10,
        cover_url=cover_url,
        source=SourceType.SPOTIFY,
        tracks=tracks,
    )


async def test_tui_search_destination_zoom_download_checker_and_settings(tmp_path: Path):
    flac_bytes = await _make_test_flac(tmp_path / "dsotm.flac", sample_rate=44100)
    cover_bytes = _make_cover_jpeg()

    with _SimpleMediaServer(flac_bytes, cover_bytes) as srv:
        album = _dsotm_album(f"{srv.base_url}/cover.jpg")

        class MockSearchService(SearchService):
            def __init__(self):
                self.default_provider = "multi"

            async def search(
                self,
                query: str,
                search_type: str = "album",
                limit: int = 20,
                provider: str | None = None,
            ):
                return SearchResult(
                    query=query,
                    search_type=search_type,
                    source=SourceType.SPOTIFY,
                    albums=[album],
                )

            async def get_album_details(self, alb: Album) -> Album:
                return album

        class DirectDeezer(DeezerProvider):
            async def resolve_stream(self, track: Track) -> StreamCandidate:
                return StreamCandidate(
                    provider=SourceType.DEEZER,
                    url=f"{srv.base_url}/track.flac",
                    is_drm=False,
                    external_url=f"https://www.deezer.com/track/{track.id}",
                )

        initial_dir = tmp_path / "Hudba"
        custom_dest = tmp_path / "MojeFlacKolekce"

        settings = Settings(
            output_dir=initial_dir,
            db_path=tmp_path / "db.sqlite",
            log_file=tmp_path / "logs" / "flacify.log",
            max_concurrent_downloads=3,
        )
        repo = SQLiteRepository(settings.db_path)
        await repo.init()

        deezer = DirectDeezer()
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

        app = FlacifyApp(
            settings=settings,
            repo=repo,
            search_service=MockSearchService(),
            download_manager=dm,
        )

        screenshot_dir = Path("/home/sedly/projects/flacify/docs/screenshots")
        screenshot_dir.mkdir(parents=True, exist_ok=True)

        try:
            async with app.run_test(size=(124, 40)) as pilot:
                await pilot.pause(0.1)

                # 1. Search album
                app.query_one("#search-input").value = "Pink Floyd The Dark Side of the Moon"
                await pilot.click("#search-btn")
                await pilot.pause(0.25)

                assert app.query_one("#tracklist-table").row_count == 10

                # 2. Change destination folder directly in Search tab and check live preview
                dest_input = app.query_one("#dest-dir-input")
                dest_input.value = str(custom_dest)
                await pilot.pause(0.1)
                preview_text = str(app.query_one("#dest-preview").render())
                assert str(custom_dest) in preview_text
                assert "Pink Floyd/The Dark Side of the Moon (1973)" in preview_text

                # Save updated Search tab SVG screenshot (with prism cover + destination bar)
                app.save_screenshot(str(screenshot_dir / "tui_preview.svg"))

                # 3. Open & close CoverZoomModal
                await pilot.click("#zoom-cover-btn")
                await pilot.pause(0.15)
                assert isinstance(app.screen, CoverZoomModal)
                await pilot.click("#cover-zoom-close-btn")
                await pilot.pause(0.15)
                assert not isinstance(app.screen, CoverZoomModal)

                # 4. Download album -> lands in custom_dest!
                await pilot.click("#download-album-btn")
                await dm.wait_all()
                await pilot.pause(0.25)

                queue_summary = str(app.query_one("#queue-summary").render())
                assert "Staženo 10/10 skladeb ve FLAC kvalitě" in queue_summary
                downloaded_track = (
                    custom_dest
                    / "Pink Floyd"
                    / "The Dark Side of the Moon (1973)"
                    / "01 - Speak to Me.flac"
                )
                assert downloaded_track.exists()

                app.save_screenshot(str(screenshot_dir / "tui_queue.svg"))

                # 5. Switch to FLAC Checker tab, load custom_dest, and analyze a downloaded FLAC
                await pilot.click("#--content-tab-checker-tab")
                await pilot.pause(0.2)
                app.query_one("#checker-path-input").value = str(downloaded_track)
                await pilot.click("#checker-analyze-btn")
                await pilot.pause(0.4)

                verdict_text = str(app.query_one("#checker-verdict").render())
                assert "Pravý Lossless" in verdict_text
                spec_text = str(app.query_one("#checker-spectrogram").render())
                assert "kHz" in spec_text and "▀" in spec_text

                app.save_screenshot(str(screenshot_dir / "tui_checker.svg"))

                # 6. Switch to Settings tab and save max_concurrent_downloads + search_provider + audio_quality
                await pilot.click("#--content-tab-settings-tab")
                await pilot.pause(0.3)
                app.query_one("#setting-max-concurrent").value = "2"
                app.query_one("#setting-search-provider").value = "itunes"
                app.query_one("#setting-audio-quality").value = "flac_best"
                await pilot.click("#save-settings-btn")
                await pilot.pause(0.2)
                assert settings.max_concurrent_downloads == 2
                assert settings.search_provider == "itunes"
                assert settings.audio_quality == "flac_best"
                assert app.query_one("#search-provider").value == "itunes"
                assert app.query_one("#dest-quality").value == "flac_best"

                # 7. Switch back to Search tab and change quick quality selector -> persists & syncs
                await pilot.click("#--content-tab-search-tab")
                await pilot.pause(0.2)
                app.query_one("#dest-quality").value = "mp3_320"
                await pilot.pause(0.2)
                assert settings.audio_quality == "mp3_320"
                assert app.query_one("#setting-audio-quality").value == "mp3_320"
                assert "MP3 320 kbps" in str(app.query_one("#dest-preview").render())
        finally:
            await dm.close()
            await deezer.close()
            await tidal.close()
            await repo.close()
