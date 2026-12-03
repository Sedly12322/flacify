"""Modern Textual TUI for Flacify with destination picker, cover zoom, and FLAC Checker."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

import httpx
from textual import on
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.widgets import (
    Button,
    DataTable,
    Footer,
    Header,
    Input,
    Label,
    Select,
    Static,
    Switch,
    TabbedContent,
    TabPane,
)

from flacify.config import Settings
from flacify.core.audio import (
    QUALITY_COMPACT_OPTIONS,
    QUALITY_SELECT_OPTIONS,
    AudioProcessor,
    get_quality_profile,
)
from flacify.core.checker import SUPPORTED_AUDIO_EXTENSIONS, FlacChecker, FlacCheckReport
from flacify.core.downloader import DownloadManager
from flacify.core.exporter import export_album_m3u, export_links_no_download
from flacify.core.logging_config import setup_logging
from flacify.core.paths import build_album_dir, sanitize_filename
from flacify.core.search_service import SearchService
from flacify.core.tagger import FlacTagger
from flacify.db.repository import SQLiteRepository
from flacify.models import Album, DownloadStatus, QueueItem, SearchResult, Track
from flacify.providers.deezer import DeezerProvider
from flacify.providers.duckduckgo import DuckDuckGoProvider
from flacify.providers.itunes import ITunesProvider
from flacify.providers.musicbrainz import MusicBrainzProvider
from flacify.providers.spotify import SpotifyClient
from flacify.providers.tidal import TidalProvider
from flacify.providers.ytdlp_provider import YtDlpProvider
from flacify.tui.cover_art import get_cover_info
from flacify.tui.image_widget import (
    AlbumCoverWidget,
    compute_square_cell_width,
    get_graphics_protocol_label,
)
from flacify.tui.modals import CoverZoomModal, FolderPickerModal
from flacify.tui.spectrogram import render_spectrogram

logger = logging.getLogger(__name__)


def _progress_bar_str(progress: float, width: int = 12) -> str:
    pct = max(0.0, min(100.0, progress))
    filled = int(round((pct / 100.0) * width))
    return f"[{'█' * filled}{'░' * (width - filled)}] {pct:5.1f}%"


def _status_label(status: DownloadStatus) -> str:
    mapping = {
        DownloadStatus.PENDING: "Čeká",
        DownloadStatus.DOWNLOADING: "Stahuji",
        DownloadStatus.CONVERTING: "Konverze",
        DownloadStatus.TAGGING: "Tagování",
        DownloadStatus.PAUSED: "Pozastaveno",
        DownloadStatus.COMPLETED: "Hotovo",
        DownloadStatus.SKIPPED_DUPLICATE: "Duplicita",
        DownloadStatus.BLOCKED_DRM: "DRM blokace",
        DownloadStatus.FAILED: "Chyba",
        DownloadStatus.CANCELLED: "Zrušeno",
    }
    return mapping.get(status, status.value)


class FlacifyApp(App[None]):
    """Flacify Textual TUI with Search, Queue, FLAC Checker, and Settings tabs."""

    TITLE = "Flacify — Hudební Manager"
    SUB_TITLE = "FLAC Hi-Res / CD • ALAC • WAV • MP3 • Opus • AAC"
    CSS_PATH = "styles.tcss"

    BINDINGS = [
        Binding("q", "quit", "Ukončit"),
        Binding("v", "zoom_cover", "Zvětšit obal"),
        Binding("p", "pause_selected", "Pozastavit"),
        Binding("r", "resume_selected", "Obnovit"),
        Binding("c", "cancel_selected", "Zrušit"),
        Binding("t", "retry_selected", "Opakovat"),
        Binding("y", "fallback_ytdlp", "yt-dlp fallback"),
        Binding("e", "export_links", "Export odkazů"),
        Binding("x", "clear_finished", "Vyčistit"),
    ]

    def __init__(
        self,
        *,
        settings: Settings | None = None,
        repo: SQLiteRepository | None = None,
        search_service: SearchService | None = None,
        download_manager: DownloadManager | None = None,
    ) -> None:
        super().__init__()
        self.settings = settings or Settings()
        self._injected_repo = repo
        self._injected_search = search_service
        self._injected_downloader = download_manager

        self.repo: SQLiteRepository | None = repo
        self.search_service: SearchService | None = search_service
        self.downloader: DownloadManager | None = download_manager
        self.checker = FlacChecker()

        self._owned_clients: list[object] = []
        self._last_result: SearchResult | None = None
        self._albums_by_row: list[Album] = []
        self._tracks_by_row: list[Track] = []
        self._selected_album: Album | None = None
        self._selected_track: Track | None = None
        self._last_batch_id: str | None = None
        self._queue_row_ids: list[str] = []

        self._cover_http = httpx.AsyncClient(timeout=10.0, follow_redirects=True)
        self._cover_bytes_cache: dict[str, bytes] = {}
        self._current_cover_bytes: bytes | None = None

        self._checker_files: list[Path] = []
        self._current_check_report: FlacCheckReport | None = None

    def compose(self) -> ComposeResult:
        yield Header()
        with TabbedContent(initial="search-tab"):
            with TabPane("Vyhledávání", id="search-tab"):
                with Horizontal(classes="search-bar"):
                    yield Input(
                        placeholder="Hledat album, umělce nebo skladbu (např. Pink Floyd The Dark Side of the Moon)...",
                        id="search-input",
                    )
                    yield Select(
                        [("Album", "album"), ("Skladba", "track"), ("Umělec", "artist")],
                        value="album",
                        id="search-type",
                        allow_blank=False,
                    )
                    yield Select(
                        [
                            ("Multi (Vše)", "multi"),
                            ("iTunes / Apple", "itunes"),
                            ("MusicBrainz", "musicbrainz"),
                            ("Deezer", "deezer"),
                            ("Spotify", "spotify"),
                            ("YouTube", "yt-dlp"),
                            ("DuckDuckGo", "duckduckgo"),
                        ],
                        value=self.settings.search_provider,
                        id="search-provider",
                        allow_blank=False,
                    )
                    yield Button("Hledat", id="search-btn", variant="primary")
                yield Static(
                    "Zadejte hledaný výraz a stiskněte Enter nebo klikněte na Hledat.",
                    id="search-status",
                )
                with Horizontal(classes="dest-bar"):
                    yield Label("Kam stáhnout:", classes="dest-label")
                    yield Input(
                        value=str(self.settings.output_dir),
                        id="dest-dir-input",
                        placeholder="Cesta k cílové složce (např. ~/Hudba)",
                    )
                    yield Select(
                        QUALITY_COMPACT_OPTIONS,
                        value=self.settings.audio_quality,
                        id="dest-quality",
                        allow_blank=False,
                    )
                    yield Button("Vybrat složku…", id="browse-dest-btn")
                    yield Button("~/Hudba", id="preset-hudba-btn")
                yield Static(
                    f"Cíl uložení: {self._resolved_dest_preview()}",
                    id="dest-preview",
                )

                with Horizontal(classes="search-workspace"):
                    with Vertical(id="results-pane"):
                        yield Label("Výsledky vyhledávání", classes="pane-title")
                        yield DataTable(id="results-table", cursor_type="row")
                    with Vertical(id="detail-pane"):
                        yield Label("Detail alba & Tracklist", classes="pane-title")
                        with Horizontal(id="album-header"):
                            yield AlbumCoverWidget(
                                width=compute_square_cell_width(14),
                                height=14,
                                framed=True,
                                id="cover-art",
                            )
                            yield Static(
                                "Vyberte album nebo skladbu ze seznamu vlevo.",
                                id="album-meta",
                            )
                        yield DataTable(id="tracklist-table", cursor_type="row")
                        with Horizontal(classes="action-row"):
                            yield Button(
                                "Stáhnout album",
                                id="download-album-btn",
                                variant="success",
                            )
                            yield Button(
                                "Stáhnout skladbu",
                                id="download-track-btn",
                                variant="primary",
                            )
                            yield Button(
                                "Zvětšit obal [v]",
                                id="zoom-cover-btn",
                            )
                            yield Button(
                                "Exportovat odkazy",
                                id="export-links-btn",
                            )

            with TabPane("Fronta", id="queue-tab"):
                yield Static(
                    f"Fronta stahování je prázdná. • Cíl: {self.settings.output_dir}",
                    id="queue-summary",
                )
                yield DataTable(id="queue-table", cursor_type="row")
                with Horizontal(classes="action-row"):
                    yield Button("Pozastavit [p]", id="pause-btn")
                    yield Button("Obnovit [r]", id="resume-btn", variant="primary")
                    yield Button("Zrušit [c]", id="cancel-btn", variant="error")
                    yield Button("Opakovat [t]", id="retry-btn")
                    yield Button("Povolit yt-dlp [y]", id="ytdlp-btn", variant="warning")
                    yield Button("FLAC Checker", id="check-selected-btn")
                    yield Button("Export .m3u [e]", id="export-m3u-btn")
                    yield Button("Vyčistit [x]", id="clear-btn")

            with TabPane("FLAC Checker", id="checker-tab"):
                with Horizontal(classes="checker-bar"):
                    yield Input(
                        value=str(self.settings.output_dir),
                        placeholder="Cesta ke složce nebo .flac souboru...",
                        id="checker-path-input",
                    )
                    yield Button("Načíst složku", id="checker-load-dir-btn")
                    yield Button("Vybrat složku…", id="checker-browse-btn")
                    yield Button("Analyzovat", id="checker-analyze-btn", variant="primary")
                    yield Button("Uložit PNG", id="checker-export-png-btn")
                with Horizontal(classes="checker-workspace"):
                    with Vertical(id="checker-files-pane"):
                        yield Label("Audio soubory", classes="pane-title")
                        yield DataTable(id="checker-files-table", cursor_type="row")
                    with Vertical(id="checker-report-pane"):
                        yield Label("Spektrální analýza & ověření", classes="pane-title")
                        yield Static(
                            "Vyberte soubor vlevo nebo zadejte cestu pro spuštění analýzy spektra.",
                            id="checker-verdict",
                        )
                        yield Static("", id="checker-specs")
                        yield Static("", id="checker-spectrogram")

            with TabPane("Nastavení", id="settings-tab"):
                with Vertical(classes="settings-grid"):
                    with Horizontal(classes="setting-row"):
                        yield Label("Výstupní složka:", classes="setting-label")
                        yield Input(
                            value=str(self.settings.output_dir),
                            id="setting-output-dir",
                            classes="setting-input",
                        )
                        yield Button("Vybrat…", id="settings-browse-btn")
                    with Horizontal(classes="setting-row"):
                        yield Label("Paralelní stahování (1–5):", classes="setting-label")
                        yield Input(
                            value=str(self.settings.max_concurrent_downloads),
                            id="setting-max-concurrent",
                            classes="setting-input",
                        )
                    with Horizontal(classes="setting-row"):
                        yield Label("Vyhledávač metadat:", classes="setting-label")
                        yield Select(
                            [
                                ("Multi (iTunes + Deezer + MusicBrainz)", "multi"),
                                ("iTunes / Apple Music (HD obaly, roky)", "itunes"),
                                ("MusicBrainz (přesné edice & ISRC)", "musicbrainz"),
                                ("Deezer (katalog bez klíčů)", "deezer"),
                                ("Spotify Web API", "spotify"),
                                ("YouTube / yt-dlp", "yt-dlp"),
                                ("DuckDuckGo", "duckduckgo"),
                            ],
                            value=self.settings.search_provider,
                            id="setting-search-provider",
                            allow_blank=False,
                            classes="setting-input",
                        )
                    with Horizontal(classes="setting-row"):
                        yield Label("Preferovaný zdroj:", classes="setting-label")
                        yield Select(
                            [("Deezer", "deezer"), ("Tidal", "tidal"), ("yt-dlp", "yt-dlp")],
                            value=self.settings.preferred_source,
                            id="setting-source",
                            allow_blank=False,
                            classes="setting-input",
                        )
                    with Horizontal(classes="setting-row"):
                        yield Label("Kvalita zvuku:", classes="setting-label")
                        yield Select(
                            QUALITY_SELECT_OPTIONS,
                            value=self.settings.audio_quality,
                            id="setting-audio-quality",
                            allow_blank=False,
                            classes="setting-input",
                        )
                    with Horizontal(classes="setting-row"):
                        yield Label("Auto yt-dlp fallback:", classes="setting-label")
                        yield Switch(
                            value=self.settings.auto_ytdlp_fallback,
                            id="setting-auto-ytdlp",
                        )
                        yield Label("Auto export .m3u:", classes="setting-label-inline")
                        yield Switch(
                            value=self.settings.auto_export_m3u,
                            id="setting-auto-m3u",
                        )
                    with Horizontal(classes="action-row"):
                        yield Button("Uložit nastavení", id="save-settings-btn", variant="success")
                        yield Button("Vyčistit cache", id="clear-cache-btn")

                yield Static(
                    "Právní upozornění: Aplikace je určena výhradně pro osobní použití. "
                    "Komerční streamy chráněné DRM (Deezer/Tidal/YouTube DRM) jsou automaticky blokovány "
                    "bez obcházení ochrany. Pro legální správu lze kdykoliv exportovat seznam odkazů bez stahování.",
                    id="legal-notice",
                )
                yield Label("Historie stažených skladeb", classes="pane-title")
                yield DataTable(id="history-table", cursor_type="row")

        yield Static(
            "⚠ Pouze pro osobní použití • Obsah chráněný DRM je automaticky blokován (export odkazů dostupný)",
            id="legal-banner",
        )
        yield Footer()

    def _resolved_dest_preview(self) -> str:
        base = self.settings.output_dir.expanduser()
        q_label = get_quality_profile(self.settings.audio_quality).short_label
        if self._selected_album:
            dest_dir = build_album_dir(
                base,
                self._selected_album.artist,
                self._selected_album.title,
                self._selected_album.resolved_year,
            )
            return f"{dest_dir}  •  Kvalita: {q_label}"
        return f"{base}/{{Umělec}}/{{Album}} ({{Rok}})  •  Kvalita: {q_label}"

    def _refresh_dest_preview(self) -> None:
        self.query_one("#dest-preview", Static).update(
            f"Cíl uložení: {self._resolved_dest_preview()}"
        )

    async def _apply_output_dir(self, new_dir: Path, *, persist: bool = True) -> None:
        resolved = new_dir.expanduser()
        self.settings.output_dir = resolved
        self.query_one("#dest-dir-input", Input).value = str(resolved)
        self.query_one("#setting-output-dir", Input).value = str(resolved)
        checker_in = self.query_one("#checker-path-input", Input)
        if not checker_in.value.strip():
            checker_in.value = str(resolved)
        self._refresh_dest_preview()
        self._refresh_queue_table()
        if persist and self.repo is not None:
            await self.repo.save_setting("output_dir", str(resolved))

    async def on_mount(self) -> None:
        setup_logging(self.settings.log_file, self.settings.log_level)

        if self.repo is None:
            self.repo = SQLiteRepository(self.settings.db_path)
            await self.repo.init()

        overrides = await self.repo.get_settings_overrides()
        if "output_dir" in overrides:
            self.settings.output_dir = Path(str(overrides["output_dir"])).expanduser()
        if "max_concurrent_downloads" in overrides:
            self.settings.max_concurrent_downloads = int(overrides["max_concurrent_downloads"])
        if "preferred_source" in overrides:
            self.settings.preferred_source = str(overrides["preferred_source"])
        if "search_provider" in overrides:
            self.settings.search_provider = str(overrides["search_provider"])
        if "audio_quality" in overrides:
            self.settings.audio_quality = str(overrides["audio_quality"])  # type: ignore[assignment]
        if "auto_ytdlp_fallback" in overrides:
            self.settings.auto_ytdlp_fallback = bool(overrides["auto_ytdlp_fallback"])
        if "auto_export_m3u" in overrides:
            self.settings.auto_export_m3u = bool(overrides["auto_export_m3u"])

        if self.search_service is None or self.downloader is None:
            spotify = SpotifyClient(
                self.settings.spotify_client_id,
                self.settings.spotify_client_secret,
            )
            deezer = DeezerProvider(
                arl=self.settings.deezer_arl,
                custom_flac_url=self.settings.deezer_custom_flac_url,
            )
            tidal = TidalProvider(
                client_id=self.settings.tidal_client_id,
                client_secret=self.settings.tidal_client_secret,
                access_token=self.settings.tidal_access_token,
                custom_flac_url=self.settings.tidal_custom_flac_url,
            )
            itunes = ITunesProvider()
            musicbrainz = MusicBrainzProvider()
            ytdlp = YtDlpProvider()
            ddg = DuckDuckGoProvider()
            self._owned_clients.extend([spotify, deezer, tidal, itunes, musicbrainz, ddg])

            if self.search_service is None:
                self.search_service = SearchService(
                    spotify=spotify,
                    deezer=deezer,
                    ytdlp=ytdlp,
                    duckduckgo=ddg,
                    itunes=itunes,
                    musicbrainz=musicbrainz,
                    repo=self.repo,
                    default_provider=self.settings.search_provider,
                )
            if self.downloader is None:
                self.downloader = DownloadManager(
                    settings=self.settings,
                    repo=self.repo,
                    deezer=deezer,
                    tidal=tidal,
                    ytdlp=ytdlp,
                    audio=AudioProcessor(),
                    tagger=FlacTagger(),
                )

        self.downloader.on_update = self._on_download_update
        self.downloader.on_batch_complete = self._on_batch_complete
        await self.downloader.restore_queue(auto_start=False)

        self._setup_tables()
        self._sync_settings_widgets()
        self._refresh_dest_preview()
        self._refresh_queue_table()
        await self._refresh_history_table()
        self._load_checker_directory(self.settings.output_dir)

    async def on_unmount(self) -> None:
        if self._injected_downloader is None and self.downloader is not None:
            await self.downloader.close()
        for client in self._owned_clients:
            close_fn = getattr(client, "close", None)
            if close_fn:
                await close_fn()
        await self._cover_http.aclose()
        if self._injected_repo is None and self.repo is not None:
            await self.repo.close()

    def _setup_tables(self) -> None:
        results_table = self.query_one("#results-table", DataTable)
        results_table.add_columns("Název", "Umělec", "Rok", "Skladeb", "Zdroj")

        tracklist_table = self.query_one("#tracklist-table", DataTable)
        tracklist_table.add_columns("#", "Skladba", "Umělec", "Délka", "ISRC")

        queue_table = self.query_one("#queue-table", DataTable)
        queue_table.add_columns("Skladba", "Umělec", "Zdroj", "Stav", "Průběh", "Poznámka")

        checker_table = self.query_one("#checker-files-table", DataTable)
        checker_table.add_columns("Soubor", "Velikost")

        history_table = self.query_one("#history-table", DataTable)
        history_table.add_columns("Skladba", "Umělec", "Album", "Zdroj", "Kvalita", "Cesta")

    def _sync_settings_widgets(self) -> None:
        self.query_one("#dest-dir-input", Input).value = str(self.settings.output_dir)
        self.query_one("#setting-output-dir", Input).value = str(self.settings.output_dir)
        self.query_one("#checker-path-input", Input).value = str(self.settings.output_dir)
        self.query_one("#setting-max-concurrent", Input).value = str(
            self.settings.max_concurrent_downloads
        )
        self.query_one("#search-provider", Select).value = self.settings.search_provider
        self.query_one("#setting-search-provider", Select).value = self.settings.search_provider
        self.query_one("#dest-quality", Select).value = self.settings.audio_quality
        self.query_one("#setting-audio-quality", Select).value = self.settings.audio_quality
        self.query_one("#setting-source", Select).value = self.settings.preferred_source
        self.query_one("#setting-auto-ytdlp", Switch).value = self.settings.auto_ytdlp_fallback
        self.query_one("#setting-auto-m3u", Switch).value = self.settings.auto_export_m3u

    # ------------------------------------------------------------------
    # Destination Picker & Sync
    # ------------------------------------------------------------------

    @on(Input.Changed, "#dest-dir-input")
    def _on_dest_input_changed(self, event: Input.Changed) -> None:
        val = event.value.strip()
        if val:
            self.settings.output_dir = Path(val).expanduser()
            self._refresh_dest_preview()

    @on(Input.Submitted, "#dest-dir-input")
    async def _on_dest_input_submitted(self, event: Input.Submitted) -> None:
        val = event.value.strip() or "Hudba"
        await self._apply_output_dir(Path(val))
        self.notify(f"Cílová složka nastavena na: {self.settings.output_dir}", severity="information")

    @on(Select.Changed, "#dest-quality")
    async def _on_dest_quality_changed(self, event: Select.Changed) -> None:
        if event.value is None:
            return
        quality = str(event.value)
        if quality == self.settings.audio_quality:
            return
        self.settings.audio_quality = quality  # type: ignore[assignment]
        setting_q = self.query_one("#setting-audio-quality", Select)
        if setting_q.value != quality:
            setting_q.value = quality
        self._refresh_dest_preview()
        if self.repo is not None:
            await self.repo.save_setting("audio_quality", quality)

    @on(Button.Pressed, "#preset-hudba-btn")
    async def _on_preset_hudba(self) -> None:
        await self._apply_output_dir(Path.home() / "Hudba")
        self.notify(f"Cílová složka: {self.settings.output_dir}", severity="information")

    @on(Button.Pressed, "#browse-dest-btn")
    def _on_browse_dest(self) -> None:
        def _handle(chosen: Path | None) -> None:
            if chosen is not None:
                asyncio.create_task(self._apply_output_dir(chosen))
                self.notify(f"Cílová složka: {chosen}", severity="information")

        self.push_screen(
            FolderPickerModal(self.settings.output_dir, title="Vybrat složku pro staženou hudbu"),
            callback=_handle,
        )

    @on(Button.Pressed, "#settings-browse-btn")
    def _on_settings_browse_dest(self) -> None:
        self._on_browse_dest()

    # ------------------------------------------------------------------
    # Queue Callbacks & Table
    # ------------------------------------------------------------------

    def _on_download_update(self, _item: QueueItem, message: str | None) -> None:
        self._refresh_queue_table()
        if message and ("Varování" in message or "DRM" in message):
            self.notify(message, severity="warning")

    def _on_batch_complete(self, summary: str) -> None:
        self.query_one("#queue-summary", Static).update(
            f"{summary} • Cíl: {self.settings.output_dir}"
        )
        self.notify(summary, severity="information")
        asyncio.create_task(self._refresh_history_table())
        self._load_checker_directory(self.settings.output_dir)

    def _refresh_queue_table(self) -> None:
        if self.downloader is None:
            return
        table = self.query_one("#queue-table", DataTable)
        saved_cursor = table.cursor_row
        table.clear()
        self._queue_row_ids = []

        items = self.downloader.ordered_items()
        for item in items:
            self._queue_row_ids.append(item.id)
            table.add_row(
                item.track.title[:34],
                item.track.artist[:22],
                str(item.source_used or "-"),
                _status_label(item.status),
                _progress_bar_str(item.progress),
                (item.error_message or "")[:45],
                key=item.id,
            )

        if items and 0 <= saved_cursor < len(items):
            table.move_cursor(row=saved_cursor)

        if self._last_batch_id:
            summary = self.downloader.get_batch_summary(self._last_batch_id)
            if summary:
                self.query_one("#queue-summary", Static).update(
                    f"{summary} • Cíl: {self.settings.output_dir}"
                )
                return

        if not items:
            self.query_one("#queue-summary", Static).update(
                f"Fronta stahování je prázdná. • Cíl: {self.settings.output_dir}"
            )
        else:
            done_cnt = sum(1 for i in items if i.status == DownloadStatus.COMPLETED)
            self.query_one("#queue-summary", Static).update(
                f"Ve frontě: {len(items)} položek • Dokončeno: {done_cnt} • Cíl: {self.settings.output_dir}"
            )

    async def _refresh_history_table(self) -> None:
        if self.repo is None:
            return
        rows = await self.repo.get_recent_history(limit=30)
        table = self.query_one("#history-table", DataTable)
        table.clear()
        for r in rows:
            sr = r.get("sample_rate") or 44100
            bd = r.get("bit_depth")
            fpath = str(r.get("file_path", ""))
            ext = Path(fpath).suffix.lstrip(".").upper() or "FLAC"
            q_txt = f"{ext} {bd}b/{sr/1000:.1f}k" if bd else f"{ext} {sr/1000:.1f}k"
            table.add_row(
                str(r.get("title", ""))[:28],
                str(r.get("artist", ""))[:20],
                str(r.get("album", ""))[:24],
                str(r.get("source", "")),
                q_txt,
                fpath[:45],
            )

    # ------------------------------------------------------------------
    # Search & Album Detail + Enhanced Cover Art
    # ------------------------------------------------------------------

    @on(Input.Submitted, "#search-input")
    async def _handle_search_submit(self) -> None:
        await self._perform_search()

    @on(Button.Pressed, "#search-btn")
    async def _handle_search_click(self) -> None:
        await self._perform_search()

    @on(Select.Changed, "#search-provider")
    def _on_search_provider_changed(self, event: Select.Changed) -> None:
        if event.value is None:
            return
        prov = str(event.value)
        self.settings.search_provider = prov  # type: ignore[assignment]
        if self.search_service is not None:
            self.search_service.default_provider = prov
        setting_sel = self.query_one("#setting-search-provider", Select)
        if setting_sel.value != prov:
            setting_sel.value = prov

    async def _perform_search(self) -> None:
        if self.search_service is None:
            return
        query = self.query_one("#search-input", Input).value.strip()
        if not query:
            self.query_one("#search-status", Static).update("Zadejte prosím hledaný výraz.")
            return
        search_type = str(self.query_one("#search-type", Select).value or "album")
        search_provider = str(
            self.query_one("#search-provider", Select).value or self.settings.search_provider
        )
        self.query_one("#search-status", Static).update(
            f"Hledám '{query}' ({search_provider})..."
        )

        result = await self.search_service.search(
            query, search_type=search_type, limit=50, provider=search_provider
        )
        self._last_result = result
        self._populate_search_results(result)

    def _populate_search_results(self, result: SearchResult) -> None:
        table = self.query_one("#results-table", DataTable)
        table.clear()
        self._albums_by_row = []

        if result.albums:
            for alb in result.albums:
                self._albums_by_row.append(alb)
                table.add_row(
                    alb.title[:30],
                    alb.artist[:20],
                    alb.resolved_year or "-",
                    str(alb.total_tracks or len(alb.tracks) or "?"),
                    alb.source.value,
                )
        elif result.tracks:
            virtual = Album(
                id="tracks-search",
                title=f"Výsledky: {result.query}",
                artist=result.tracks[0].artist,
                total_tracks=len(result.tracks),
                cover_url=result.tracks[0].cover_url,
                source=result.source,
                tracks=result.tracks,
            )
            self._albums_by_row.append(virtual)
            table.add_row(
                virtual.title[:30],
                virtual.artist[:20],
                "-",
                str(len(result.tracks)),
                result.source.value,
            )

        status_msg = f"Zdroj: {result.source.value} • Nalezeno {len(self._albums_by_row)} výsledků"
        if result.warning:
            status_msg += f" • ⚠ {result.warning}"
        self.query_one("#search-status", Static).update(status_msg)

        if self._albums_by_row:
            table.move_cursor(row=0)
            asyncio.create_task(self._select_album_at(0))

    @on(DataTable.RowSelected, "#results-table")
    async def _on_result_selected(self, event: DataTable.RowSelected) -> None:
        await self._select_album_at(event.cursor_row)

    async def _select_album_at(self, row_index: int) -> None:
        if not (0 <= row_index < len(self._albums_by_row)) or self.search_service is None:
            return
        summary = self._albums_by_row[row_index]
        album = await self.search_service.get_album_details(summary)
        self._selected_album = album
        self._tracks_by_row = list(album.tracks)
        self._selected_track = album.tracks[0] if album.tracks else None
        self._refresh_dest_preview()

        track_table = self.query_one("#tracklist-table", DataTable)
        track_table.clear()
        for t in album.tracks:
            mins, secs = divmod(max(0, t.duration_s), 60)
            pos_str = (
                f"D{t.disc_number}-{t.track_number:02d}"
                if album.total_discs > 1
                else f"{t.track_number:02d}"
            )
            track_table.add_row(
                pos_str,
                t.title[:34],
                t.artist[:20],
                f"{mins}:{secs:02d}",
                t.isrc or "-",
            )

        cover_bytes: bytes | None = None
        for candidate_url in (album.cover_url, album.cover_fallback_url):
            if not candidate_url or candidate_url.startswith("mock://"):
                continue
            if candidate_url in self._cover_bytes_cache:
                cover_bytes = self._cover_bytes_cache[candidate_url]
                break
            try:
                resp = await self._cover_http.get(candidate_url)
                if resp.status_code == 200 and resp.content:
                    cover_bytes = resp.content
                    self._cover_bytes_cache[candidate_url] = cover_bytes
                    break
            except Exception:
                continue
        self._current_cover_bytes = cover_bytes

        cover_info = get_cover_info(cover_bytes)
        res_line = f"{cover_info[0]}×{cover_info[1]} {cover_info[2]}" if cover_info else "Bez obrázku"
        gfx_label = get_graphics_protocol_label()

        year_str = album.release_date or album.resolved_year or "Neznámý"
        if album.original_year and album.original_year != album.resolved_year:
            year_str = f"{year_str} (původně {album.original_date or album.original_year})"
        disc_str = f" • {album.total_discs} disků" if album.total_discs > 1 else ""
        type_parts = [p for p in (album.release_type, album.status) if p]
        type_str = f" • {' / '.join(type_parts)}" if type_parts else ""
        title_line = f"[bold cyan]{album.title}[/bold cyan]"
        if album.disambiguation:
            title_line += f" [dim]({album.disambiguation})[/dim]"

        meta_lines = [
            title_line,
            f"Umělec: [bold]{album.artist}[/bold]",
            f"Vydáno: {year_str}  •  Skladeb: {album.total_tracks or len(album.tracks)}{disc_str}{type_str}",
        ]
        if album.genres:
            meta_lines.append(f"Žánry: {', '.join(album.genres[:6])}")
        pub_parts = [p for p in (album.label, album.catalog_number, album.country, album.media_format) if p]
        if album.barcode:
            pub_parts.append(f"EAN: {album.barcode}")
        if pub_parts:
            meta_lines.append(f"Vydání: {' • '.join(pub_parts)}")
        mb_part = f" • MBID: {album.mb_release_id[:8]}…" if album.mb_release_id else ""
        meta_lines.append(
            f"Zdroj: {album.source.value}{mb_part}  •  Obal: [green]{res_line}[/green] ([dim]{gfx_label}[/dim])"
        )
        self.query_one("#album-meta", Static).update("\n".join(meta_lines))
        self.query_one("#cover-art", AlbumCoverWidget).set_cover(
            cover_bytes,
            subtitle=res_line,
        )

    @on(Button.Pressed, "#zoom-cover-btn")
    def action_zoom_cover(self) -> None:
        if not self._selected_album:
            self.notify("Nejprve vyberte album.", severity="warning")
            return
        self.push_screen(
            CoverZoomModal(
                self._current_cover_bytes,
                artist=self._selected_album.artist,
                album=self._selected_album.title,
                year=self._selected_album.resolved_year,
            )
        )

    @on(DataTable.RowSelected, "#tracklist-table")
    def _on_track_selected(self, event: DataTable.RowSelected) -> None:
        if 0 <= event.cursor_row < len(self._tracks_by_row):
            self._selected_track = self._tracks_by_row[event.cursor_row]

    async def _sync_dest_before_enqueue(self) -> None:
        raw = self.query_one("#dest-dir-input", Input).value.strip()
        if raw:
            await self._apply_output_dir(Path(raw), persist=False)

    @on(Button.Pressed, "#download-album-btn")
    async def _on_download_album(self) -> None:
        if not self._selected_album or self.downloader is None:
            self.notify("Nejprve vyberte album.", severity="warning")
            return
        await self._sync_dest_before_enqueue()
        batch_id, items = await self.downloader.enqueue_album(
            self._selected_album, quality=self.settings.audio_quality
        )
        self._last_batch_id = batch_id
        self._refresh_queue_table()
        self.query_one(TabbedContent).active = "queue-tab"
        self.notify(
            f"Přidáno {len(items)} skladeb z '{self._selected_album.title}' -> {self.settings.output_dir}",
            severity="information",
        )

    @on(Button.Pressed, "#download-track-btn")
    async def _on_download_track(self) -> None:
        if self.downloader is None:
            return
        await self._sync_dest_before_enqueue()
        track_table = self.query_one("#tracklist-table", DataTable)
        idx = track_table.cursor_row
        if 0 <= idx < len(self._tracks_by_row):
            self._selected_track = self._tracks_by_row[idx]
        if not self._selected_track:
            self.notify("Vyberte skladbu z tracklistu.", severity="warning")
            return
        track = self._selected_track.model_copy(deep=True)
        if self._selected_album:
            if not track.album or track.album == "Unknown Album":
                track.album = self._selected_album.title
            if not track.album_artist:
                track.album_artist = self._selected_album.artist
            if not track.year:
                track.year = self._selected_album.resolved_year
            if not track.cover_url:
                track.cover_url = self._selected_album.cover_url
            if not track.total_tracks:
                track.total_tracks = (
                    self._selected_album.total_tracks
                    or len(self._selected_album.tracks)
                    or None
                )
        await self.downloader.enqueue_track(
            track, quality=self.settings.audio_quality
        )
        self._refresh_queue_table()
        self.query_one(TabbedContent).active = "queue-tab"

    @on(Button.Pressed, "#export-links-btn")
    async def _on_export_links_btn(self) -> None:
        await self.action_export_links()

    # ------------------------------------------------------------------
    # Queue Controls
    # ------------------------------------------------------------------

    def _selected_queue_item(self) -> QueueItem | None:
        if self.downloader is None:
            return None
        table = self.query_one("#queue-table", DataTable)
        row = table.cursor_row
        if 0 <= row < len(self._queue_row_ids):
            return self.downloader.items.get(self._queue_row_ids[row])
        return None

    @on(Button.Pressed, "#pause-btn")
    async def action_pause_selected(self) -> None:
        item = self._selected_queue_item()
        if item and self.downloader:
            await self.downloader.pause(item.id)
            self._refresh_queue_table()

    @on(Button.Pressed, "#resume-btn")
    async def action_resume_selected(self) -> None:
        item = self._selected_queue_item()
        if item and self.downloader:
            await self.downloader.resume(item.id)
            self._refresh_queue_table()

    @on(Button.Pressed, "#cancel-btn")
    async def action_cancel_selected(self) -> None:
        item = self._selected_queue_item()
        if item and self.downloader:
            await self.downloader.cancel(item.id)
            self._refresh_queue_table()

    @on(Button.Pressed, "#retry-btn")
    async def action_retry_selected(self) -> None:
        item = self._selected_queue_item()
        if item and self.downloader:
            await self.downloader.retry(item.id, force_ytdlp=False)
            self._refresh_queue_table()

    @on(Button.Pressed, "#ytdlp-btn")
    async def action_fallback_ytdlp(self) -> None:
        item = self._selected_queue_item()
        if item and self.downloader:
            await self.downloader.retry(item.id, force_ytdlp=True)
            self._refresh_queue_table()

    @on(Button.Pressed, "#clear-btn")
    async def action_clear_finished(self) -> None:
        if self.downloader:
            await self.downloader.clear_finished()
            self._refresh_queue_table()

    @on(Button.Pressed, "#check-selected-btn")
    async def _on_check_selected_queue_item(self) -> None:
        item = self._selected_queue_item()
        if not item or not item.output_path:
            self.notify("Vyberte dokončenou skladbu s existujícím FLAC souborem.", severity="warning")
            return
        p = Path(item.output_path)
        self.query_one("#checker-path-input", Input).value = str(p)
        self._load_checker_directory(p.parent)
        self.query_one(TabbedContent).active = "checker-tab"
        await self._analyze_audio_file(p)

    @on(Button.Pressed, "#export-m3u-btn")
    async def action_export_links(self) -> None:
        if self._selected_album:
            album_dir = build_album_dir(
                self.settings.output_dir,
                self._selected_album.artist,
                self._selected_album.title,
                self._selected_album.resolved_year,
            )
            completed = [
                (t, Path(it.output_path))
                for it in (self.downloader.ordered_items() if self.downloader else [])
                for t in [it.track]
                if it.status == DownloadStatus.COMPLETED and it.output_path
            ]
            if completed:
                out = export_album_m3u(album_dir, completed, self._selected_album.title)
            else:
                safe_name = sanitize_filename(self._selected_album.title)
                out = export_links_no_download(
                    self._selected_album,
                    self._selected_album.tracks,
                    self.settings.output_dir / f"{safe_name}_links.m3u",
                    fmt="m3u",
                )
            self.notify(f"Playlist uložen: {out}", severity="information")
        else:
            self.notify("Není vybráno žádné album pro export.", severity="warning")

    # ------------------------------------------------------------------
    # FLAC Checker + Spectrogram Tab
    # ------------------------------------------------------------------

    def _load_checker_directory(self, target: Path) -> None:
        table = self.query_one("#checker-files-table", DataTable)
        table.clear()
        self._checker_files = []
        resolved = target.expanduser()
        if not resolved.exists():
            return

        if resolved.is_file():
            if resolved.suffix.lower() in SUPPORTED_AUDIO_EXTENSIONS:
                self._checker_files = [resolved]
        else:
            self._checker_files = sorted(
                p
                for p in resolved.rglob("*")
                if p.is_file()
                and p.suffix.lower() in SUPPORTED_AUDIO_EXTENSIONS
                and ".flacify_tmp" not in p.parts
            )

        for fpath in self._checker_files:
            size_mb = fpath.stat().st_size / (1024 * 1024)
            table.add_row(fpath.name[:32], f"{size_mb:.2f} MB")

    @on(Button.Pressed, "#checker-load-dir-btn")
    async def _on_checker_load_dir(self) -> None:
        raw = self.query_one("#checker-path-input", Input).value.strip()
        if not raw:
            return
        p = Path(raw).expanduser()
        self._load_checker_directory(p)
        if p.is_file():
            await self._analyze_audio_file(p)
        elif self._checker_files:
            self.notify(f"Načteno {len(self._checker_files)} audio souborů.", severity="information")
        else:
            self.notify(f"Ve složce '{p}' nebyly nalezeny žádné audio soubory.", severity="warning")

    @on(Button.Pressed, "#checker-browse-btn")
    def _on_checker_browse(self) -> None:
        raw = self.query_one("#checker-path-input", Input).value.strip()
        start = Path(raw).expanduser() if raw else self.settings.output_dir

        def _handle(chosen: Path | None) -> None:
            if chosen is not None:
                self.query_one("#checker-path-input", Input).value = str(chosen)
                self._load_checker_directory(chosen)

        self.push_screen(
            FolderPickerModal(start, title="Vybrat složku pro FLAC Checker"),
            callback=_handle,
        )

    @on(Input.Submitted, "#checker-path-input")
    async def _on_checker_path_submit(self) -> None:
        await self._on_checker_analyze()

    @on(Button.Pressed, "#checker-analyze-btn")
    async def _on_checker_analyze(self) -> None:
        raw = self.query_one("#checker-path-input", Input).value.strip()
        p = Path(raw).expanduser() if raw else None
        if p and p.is_file():
            await self._analyze_audio_file(p)
            return
        table = self.query_one("#checker-files-table", DataTable)
        row = table.cursor_row
        if 0 <= row < len(self._checker_files):
            await self._analyze_audio_file(self._checker_files[row])
        elif p and p.is_dir():
            self._load_checker_directory(p)
            if self._checker_files:
                await self._analyze_audio_file(self._checker_files[0])
            else:
                self.notify("Nenalezeny žádné audio soubory k analýze.", severity="warning")
        else:
            self.notify("Zadejte cestu k audio souboru nebo vyberte soubor vlevo.", severity="warning")

    @on(DataTable.RowSelected, "#checker-files-table")
    async def _on_checker_file_selected(self, event: DataTable.RowSelected) -> None:
        if 0 <= event.cursor_row < len(self._checker_files):
            chosen = self._checker_files[event.cursor_row]
            self.query_one("#checker-path-input", Input).value = str(chosen)
            await self._analyze_audio_file(chosen)

    async def _analyze_audio_file(self, path: Path) -> None:
        verdict_widget = self.query_one("#checker-verdict", Static)
        verdict_widget.remove_class("verdict-ok", "verdict-warn", "verdict-bad")
        verdict_widget.update(f"Analyzuji spektrum: {path.name}...")

        try:
            report = await self.checker.analyze(path)
        except Exception as exc:
            verdict_widget.add_class("verdict-bad")
            verdict_widget.update(f"Chyba analýzy: {exc}")
            return

        self._current_check_report = report
        if report.verdict_code == "LOSSLESS":
            verdict_widget.add_class("verdict-ok")
            icon = "✓"
        elif report.verdict_code == "SUSPECTED_320":
            verdict_widget.add_class("verdict-warn")
            icon = "⚠"
        else:
            verdict_widget.add_class("verdict-bad")
            icon = "✖"

        verdict_widget.update(
            f"{icon} {report.verdict_label}  |  Cutoff: {report.cutoff_hz / 1000.0:.1f} kHz "
            f"(Nyquist: {report.nyquist_hz / 1000.0:.1f} kHz)"
        )

        bitrate_kbps = f"{report.specs.bitrate // 1000} kbps" if report.specs.bitrate else "-"
        cover_txt = (
            f"ANO ({report.cover_dimensions or 'vložen'})" if report.has_cover_art else "NE"
        )
        title_tag = report.tags.get("TITLE", "-")
        artist_tag = report.tags.get("ARTIST", "-")
        album_tag = report.tags.get("ALBUM", "-")
        date_tag = report.tags.get("DATE", "-")
        specs_text = (
            f"[bold]Soubor:[/bold] {report.file_path.name} ({report.file_size_bytes / 1024:.1f} KB)  •  "
            f"[bold]Kodek:[/bold] {report.specs.codec.upper()} "
            f"{report.specs.bit_depth or '?'}bit / {report.specs.sample_rate}Hz ({bitrate_kbps})\n"
            f"[bold]Dynamika:[/bold] Peak {report.peak_db:.1f} dB  |  RMS {report.rms_db:.1f} dB  |  "
            f"Clipping {report.clipping_ratio * 100:.3f}%\n"
            f"[bold]Tagy:[/bold] {artist_tag} — {title_tag} [{album_tag}, {date_tag}]  |  "
            f"[bold]Obal:[/bold] {cover_txt}"
        )
        self.query_one("#checker-specs", Static).update(specs_text)
        self.query_one("#checker-spectrogram", Static).update(render_spectrogram(report))

    @on(Button.Pressed, "#checker-export-png-btn")
    async def _on_checker_export_png(self) -> None:
        if not self._current_check_report:
            self.notify("Nejprve analyzujte audio soubor.", severity="warning")
            return
        src = self._current_check_report.file_path
        out_png = src.with_suffix(".spectrogram.png")
        try:
            saved = await self.checker.export_spectrogram_png(src, out_png)
            self.notify(f"PNG spektrogram uložen: {saved}", severity="information")
        except Exception as exc:
            self.notify(f"Export PNG selhal: {exc}", severity="error")

    # ------------------------------------------------------------------
    # Settings Tab
    # ------------------------------------------------------------------

    @on(Button.Pressed, "#clear-cache-btn")
    async def _on_clear_cache(self) -> None:
        if self.repo is not None:
            await self.repo.clear_caches()
        self._cover_bytes_cache.clear()
        self.notify("Cache vyhledávání a metadat byla vyčištěna.", severity="information")

    @on(Button.Pressed, "#save-settings-btn")
    async def _on_save_settings(self) -> None:
        out_dir_str = self.query_one("#setting-output-dir", Input).value.strip() or "Hudba"
        try:
            max_conc = int(self.query_one("#setting-max-concurrent", Input).value.strip())
            max_conc = max(1, min(5, max_conc))
        except ValueError:
            max_conc = 3
        source = str(self.query_one("#setting-source", Select).value or "deezer")
        search_provider = str(
            self.query_one("#setting-search-provider", Select).value or "multi"
        )
        audio_quality = str(
            self.query_one("#setting-audio-quality", Select).value or "flac_16_441"
        )
        auto_yt = bool(self.query_one("#setting-auto-ytdlp", Switch).value)
        auto_m3u = bool(self.query_one("#setting-auto-m3u", Switch).value)

        await self._apply_output_dir(Path(out_dir_str), persist=False)
        self.settings.max_concurrent_downloads = max_conc
        self.settings.preferred_source = source  # type: ignore[assignment]
        self.settings.search_provider = search_provider  # type: ignore[assignment]
        self.settings.audio_quality = audio_quality  # type: ignore[assignment]
        self.settings.auto_ytdlp_fallback = auto_yt
        self.settings.auto_export_m3u = auto_m3u
        if self.search_service is not None:
            self.search_service.default_provider = search_provider
        search_sel = self.query_one("#search-provider", Select)
        if search_sel.value != search_provider:
            search_sel.value = search_provider
        dest_q_sel = self.query_one("#dest-quality", Select)
        if dest_q_sel.value != audio_quality:
            dest_q_sel.value = audio_quality
        self._refresh_dest_preview()
        if self.downloader:
            self.downloader.set_max_concurrent(max_conc)

        if self.repo is not None:
            await self.repo.save_setting("output_dir", str(self.settings.output_dir))
            await self.repo.save_setting("max_concurrent_downloads", max_conc)
            await self.repo.save_setting("preferred_source", source)
            await self.repo.save_setting("search_provider", search_provider)
            await self.repo.save_setting("audio_quality", audio_quality)
            await self.repo.save_setting("auto_ytdlp_fallback", auto_yt)
            await self.repo.save_setting("auto_export_m3u", auto_m3u)

        self.notify("Nastavení uloženo.", severity="information")
