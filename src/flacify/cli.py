"""Command-line interface and Rich console output for Flacify."""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

from rich.console import Console
from rich.panel import Panel
from rich.progress import BarColumn, Progress, SpinnerColumn, TextColumn, TimeRemainingColumn
from rich.table import Table

from flacify import __version__
from flacify.config import Settings
from flacify.core.audio import AudioProcessor, get_quality_profile
from flacify.core.checker import SUPPORTED_AUDIO_EXTENSIONS, FlacChecker
from flacify.core.downloader import DownloadManager
from flacify.core.exporter import export_links_no_download
from flacify.core.logging_config import setup_logging
from flacify.core.paths import sanitize_filename
from flacify.core.search_service import SearchService
from flacify.core.tagger import FlacTagger
from flacify.db.repository import SQLiteRepository
from flacify.models import AudioQuality, DownloadStatus, SourceType
from flacify.providers.deezer import DeezerProvider
from flacify.providers.duckduckgo import DuckDuckGoProvider
from flacify.providers.itunes import ITunesProvider
from flacify.providers.musicbrainz import MusicBrainzProvider
from flacify.providers.spotify import SpotifyClient
from flacify.providers.tidal import TidalProvider
from flacify.providers.ytdlp_provider import YtDlpProvider

console = Console()


def _print_legal_banner() -> None:
    console.print(
        Panel(
            "[yellow]Pouze pro osobní použití.[/yellow] "
            "Komerční DRM streamy jsou automaticky blokovány bez obcházení ochrany.",
            title=f"Flacify v{__version__}",
            border_style="cyan",
        )
    )


async def _build_runtime(settings: Settings):
    repo = SQLiteRepository(settings.db_path)
    await repo.init()
    overrides = await repo.get_settings_overrides()
    if "output_dir" in overrides:
        settings.output_dir = Path(str(overrides["output_dir"])).expanduser()
    if "search_provider" in overrides:
        settings.search_provider = str(overrides["search_provider"])  # type: ignore[assignment]
    if "audio_quality" in overrides:
        settings.audio_quality = str(overrides["audio_quality"])  # type: ignore[assignment]

    spotify = SpotifyClient(settings.spotify_client_id, settings.spotify_client_secret)
    deezer = DeezerProvider(
        arl=settings.deezer_arl,
        custom_flac_url=settings.deezer_custom_flac_url,
    )
    tidal = TidalProvider(
        client_id=settings.tidal_client_id,
        client_secret=settings.tidal_client_secret,
        access_token=settings.tidal_access_token,
        custom_flac_url=settings.tidal_custom_flac_url,
    )
    itunes = ITunesProvider()
    musicbrainz = MusicBrainzProvider()
    ytdlp = YtDlpProvider()
    ddg = DuckDuckGoProvider()
    search_service = SearchService(
        spotify=spotify,
        deezer=deezer,
        ytdlp=ytdlp,
        duckduckgo=ddg,
        itunes=itunes,
        musicbrainz=musicbrainz,
        repo=repo,
        default_provider=settings.search_provider,
    )
    downloader = DownloadManager(
        settings=settings,
        repo=repo,
        deezer=deezer,
        tidal=tidal,
        ytdlp=ytdlp,
        audio=AudioProcessor(),
        tagger=FlacTagger(),
    )
    return repo, spotify, deezer, tidal, itunes, musicbrainz, ddg, search_service, downloader


async def _cleanup_runtime(
    repo, spotify, deezer, tidal, itunes, musicbrainz, ddg, downloader
) -> None:
    await downloader.close()
    await spotify.close()
    await deezer.close()
    await tidal.close()
    await itunes.close()
    await musicbrainz.close()
    await ddg.close()
    await repo.close()


async def _cmd_search(args: argparse.Namespace, settings: Settings) -> int:
    _print_legal_banner()
    repo, spotify, deezer, tidal, itunes, musicbrainz, ddg, search_service, downloader = (
        await _build_runtime(settings)
    )
    try:
        res = await search_service.search(
            args.query,
            search_type=args.type,
            limit=args.limit,
            provider=getattr(args, "provider", None),
        )
        if res.warning:
            console.print(f"[yellow]Poznámka:[/yellow] {res.warning}")

        table = Table(title=f"Výsledky vyhledávání ({res.source.value}): {args.query}")
        if res.albums:
            table.add_column("#", justify="right", style="cyan")
            table.add_column("Album", style="bold")
            table.add_column("Umělec")
            table.add_column("Rok", justify="center")
            table.add_column("Skladeb", justify="right")
            table.add_column("Zdroj", justify="center")
            for idx, alb in enumerate(res.albums, start=1):
                table.add_row(
                    str(idx),
                    alb.title,
                    alb.artist,
                    alb.resolved_year or "-",
                    str(alb.total_tracks or len(alb.tracks) or "?"),
                    alb.source.value,
                )
        else:
            table.add_column("#", justify="right", style="cyan")
            table.add_column("Skladba", style="bold")
            table.add_column("Umělec")
            table.add_column("Délka", justify="right")
            table.add_column("Odkaz")
            for idx, t in enumerate(res.tracks, start=1):
                m, s = divmod(max(0, t.duration_s), 60)
                table.add_row(
                    str(idx),
                    t.title,
                    t.artist,
                    f"{m}:{s:02d}",
                    t.external_url or "-",
                )
        console.print(table)
        return 0
    finally:
        await _cleanup_runtime(repo, spotify, deezer, tidal, itunes, musicbrainz, ddg, downloader)


async def _cmd_download(args: argparse.Namespace, settings: Settings) -> int:
    _print_legal_banner()
    if args.output:
        settings.output_dir = Path(args.output).expanduser()
    if args.source:
        settings.preferred_source = args.source
    if args.allow_ytdlp_fallback:
        settings.auto_ytdlp_fallback = True
    cli_quality = getattr(args, "quality", None)
    if cli_quality:
        settings.audio_quality = cli_quality

    repo, spotify, deezer, tidal, itunes, musicbrainz, ddg, search_service, downloader = (
        await _build_runtime(settings)
    )
    if cli_quality:
        settings.audio_quality = cli_quality
    try:
        res = await search_service.search(
            args.query,
            search_type="album",
            limit=5,
            provider=getattr(args, "provider", None),
        )
        if not res.albums and not res.tracks:
            console.print("[red]Nebylo nalezeno žádné album ani skladba.[/red]")
            return 1

        if res.albums:
            album = await search_service.get_album_details(res.albums[0])
        else:
            from flacify.models import Album

            album = Album(
                id="cli-tracks",
                title=args.query,
                artist=res.tracks[0].artist,
                total_tracks=len(res.tracks),
                source=res.source,
                tracks=res.tracks,
            )

        q_profile = get_quality_profile(settings.audio_quality)
        console.print(
            f"[bold cyan]{album.artist} — {album.title}[/bold cyan] "
            f"({album.resolved_year or '?'}, {len(album.tracks)} skladeb, "
            f"kvalita: {q_profile.short_label})"
        )

        with Progress(
            SpinnerColumn(),
            TextColumn("[progress.description]{task.description}"),
            BarColumn(),
            TextColumn("{task.percentage:>5.1f}%"),
            TimeRemainingColumn(),
            console=console,
        ) as progress:
            task_ids: dict[str, object] = {}

            def _on_update(item, _msg):
                tid = task_ids.get(item.id)
                if tid is not None:
                    progress.update(
                        tid,
                        completed=item.progress,
                        description=f"{item.track.track_number:02d}. {item.track.title[:30]} [{item.status.value}]",
                    )

            downloader.on_update = _on_update
            batch_id, items = await downloader.enqueue_album(
                album,
                allow_ytdlp_fallback=args.allow_ytdlp_fallback,
                preferred_source=SourceType(args.source) if args.source else None,
                quality=settings.audio_quality,
            )
            for item in items:
                task_ids[item.id] = progress.add_task(
                    f"{item.track.track_number:02d}. {item.track.title[:30]}",
                    total=100.0,
                    completed=item.progress,
                )
            await downloader.wait_all()

        summary = downloader.get_batch_summary(batch_id) or ""
        console.print(f"\n[bold green]{summary}[/bold green]")
        for item in items:
            if item.status in {DownloadStatus.BLOCKED_DRM, DownloadStatus.FAILED}:
                console.print(
                    f"[yellow]- {item.track.display_label}: {item.error_message}[/yellow]"
                )
        return 0
    finally:
        await _cleanup_runtime(repo, spotify, deezer, tidal, itunes, musicbrainz, ddg, downloader)


async def _cmd_export(args: argparse.Namespace, settings: Settings) -> int:
    _print_legal_banner()
    repo, spotify, deezer, tidal, itunes, musicbrainz, ddg, search_service, downloader = (
        await _build_runtime(settings)
    )
    try:
        res = await search_service.search(
            args.query,
            search_type="album",
            limit=5,
            provider=getattr(args, "provider", None),
        )
        album = await search_service.get_album_details(res.albums[0]) if res.albums else None
        tracks = album.tracks if album else res.tracks
        if not tracks:
            console.print("[red]Žádné skladby k exportu.[/red]")
            return 1

        default_name = sanitize_filename(album.title if album else args.query)
        out_path = Path(args.output or f"{default_name}.{args.format}")
        written = export_links_no_download(album, tracks, out_path, fmt=args.format)
        console.print(f"[green]Exportováno {len(tracks)} odkazů bez stahování -> {written}[/green]")
        return 0
    finally:
        await _cleanup_runtime(repo, spotify, deezer, tidal, itunes, musicbrainz, ddg, downloader)


async def _cmd_verify(args: argparse.Namespace) -> int:
    target = Path(args.path)
    if not target.exists():
        console.print(f"[red]Cesta neexistuje: {target}[/red]")
        return 1

    if target.is_dir():
        files = sorted(
            p
            for p in target.rglob("*")
            if p.is_file() and p.suffix.lower() in SUPPORTED_AUDIO_EXTENSIONS
        )
    else:
        files = [target]

    if not files:
        console.print(f"[yellow]Nenalezeny žádné audio soubory v {target}[/yellow]")
        return 1

    checker = FlacChecker()
    table = Table(title=f"FLAC Checker & Ověření kvality ({len(files)} souborů)")
    table.add_column("Soubor", style="cyan")
    table.add_column("Kodek")
    table.add_column("Kvalita")
    table.add_column("Cutoff", justify="right")
    table.add_column("Tagy (Title / Artist / Album)")
    table.add_column("Cover", justify="center")
    table.add_column("Verdikt")

    all_ok = True
    reports = []
    for fpath in files:
        report = await checker.analyze(fpath)
        reports.append(report)
        title = report.tags.get("TITLE", "?")
        artist = report.tags.get("ARTIST", "?")
        album = report.tags.get("ALBUM", "?")
        ok = report.is_true_lossless
        if not ok:
            all_ok = False
        verdict_style = (
            "green"
            if report.is_true_lossless
            else ("yellow" if report.verdict_code == "SUSPECTED_320" else "red")
        )
        quality_str = (
            f"{report.specs.bit_depth}bit / {report.specs.sample_rate}Hz"
            if report.specs.bit_depth
            else (
                f"{report.specs.bitrate // 1000}kbps / {report.specs.sample_rate}Hz"
                if report.specs.bitrate
                else f"{report.specs.sample_rate}Hz"
            )
        )
        table.add_row(
            fpath.name,
            report.specs.codec.upper(),
            quality_str,
            f"{report.cutoff_hz / 1000.0:.1f} kHz",
            f"{title} / {artist} / {album}",
            "ANO" if report.has_cover_art else "NE",
            f"[{verdict_style}]{report.verdict_code}[/{verdict_style}]",
        )
    console.print(table)

    if getattr(args, "spectrogram", False) and reports:
        from flacify.tui.spectrogram import render_spectrogram

        for rep in reports:
            console.print(f"\n[bold cyan]Spektrogram: {rep.file_path.name}[/bold cyan] — {rep.verdict_label}")
            console.print(render_spectrogram(rep))

    save_png = getattr(args, "save_png", None)
    if save_png and reports:
        out_png = await checker.export_spectrogram_png(reports[0].file_path, Path(save_png))
        console.print(f"[green]PNG spektrogram uložen -> {out_png}[/green]")

    return 0 if all_ok else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="flacify",
        description="Flacify — vyhledávání hudby, správa fronty a stahování ve FLAC 16-bit/44.1kHz kvalitě.",
    )
    parser.add_argument("--version", action="version", version=f"flacify {__version__}")
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("tui", help="Spustit interaktivní Textual TUI rozhraní (výchozí)")

    provider_choices = ["multi", "itunes", "musicbrainz", "deezer", "spotify", "yt-dlp", "duckduckgo"]

    p_search = sub.add_parser("search", help="Vyhledat alba, skladby nebo umělce")
    p_search.add_argument("query", help="Hledaný text")
    p_search.add_argument("--type", choices=["album", "track", "artist"], default="album")
    p_search.add_argument("--provider", choices=provider_choices, default=None, help="Vyhledávač metadat")
    p_search.add_argument("--limit", type=int, default=10)

    p_dl = sub.add_parser("download", help="Stáhnout album do složky Hudba/{Umělec}/{Album (Rok)}")
    p_dl.add_argument("query", help="Název alba nebo skladby")
    p_dl.add_argument("--provider", choices=provider_choices, default=None, help="Vyhledávač metadat")
    p_dl.add_argument("--source", choices=["deezer", "tidal", "yt-dlp"], default=None)
    p_dl.add_argument(
        "--quality",
        choices=[q.value for q in AudioQuality],
        default=None,
        help="Cílová kvalita/formát (výchozí: flac_16_441)",
    )
    p_dl.add_argument("--allow-ytdlp-fallback", action="store_true")
    p_dl.add_argument("--output", default=None, help="Výstupní složka (výchozí: Hudba)")

    p_exp = sub.add_parser("export", help="Exportovat seznam skladeb s odkazy bez stahování")
    p_exp.add_argument("query", help="Název alba")
    p_exp.add_argument("--provider", choices=provider_choices, default=None, help="Vyhledávač metadat")
    p_exp.add_argument("--format", choices=["m3u", "json", "txt"], default="m3u")
    p_exp.add_argument("--output", default=None)

    p_ver = sub.add_parser("verify", help="Ověřit FLAC kvalitu (16-bit/44.1kHz), tagy a spektrum")
    p_ver.add_argument("path", help="Cesta k audio souboru nebo složce alba")
    p_ver.add_argument("--spectrogram", action="store_true", help="Vykreslit spektrogram v terminálu")
    p_ver.add_argument("--save-png", default=None, help="Uložit vysokorozlišovací PNG spektrogram")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    settings = Settings()
    setup_logging(settings.log_file, settings.log_level)

    cmd = args.command or "tui"
    if cmd == "tui":
        from flacify.tui.image_widget import init_terminal_graphics

        init_terminal_graphics()
        from flacify.tui.app import FlacifyApp

        FlacifyApp(settings=settings).run()
        return 0
    if cmd == "search":
        return asyncio.run(_cmd_search(args, settings))
    if cmd == "download":
        return asyncio.run(_cmd_download(args, settings))
    if cmd == "export":
        return asyncio.run(_cmd_export(args, settings))
    if cmd == "verify":
        return asyncio.run(_cmd_verify(args))

    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
