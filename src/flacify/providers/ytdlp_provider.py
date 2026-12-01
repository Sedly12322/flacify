"""yt-dlp provider for fallback search and non-DRM audio download."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

import yt_dlp

from flacify.exceptions import DRMProtectedError, SourceUnavailableError
from flacify.models import Album, SearchResult, SourceType, Track

logger = logging.getLogger(__name__)


def _check_info_drm(info: dict[str, Any], track_label: str) -> None:
    """Inspect yt-dlp metadata/formats and block DRM-protected media."""
    if info.get("is_drm") or info.get("drm"):
        raise DRMProtectedError(
            f"Obsah '{track_label}' je chráněn DRM a byl zablokován.",
            provider="yt-dlp",
            track_label=track_label,
            external_url=info.get("webpage_url"),
        )
    for fmt in info.get("requested_formats") or []:
        if fmt.get("has_drm") or fmt.get("_has_drm"):
            raise DRMProtectedError(
                f"Vybraný formát pro '{track_label}' obsahuje DRM ochranu.",
                provider="yt-dlp",
                track_label=track_label,
                external_url=info.get("webpage_url"),
            )
    # If every available format has DRM, reject immediately
    formats = info.get("formats") or []
    if formats and all(f.get("has_drm") or f.get("_has_drm") for f in formats):
        raise DRMProtectedError(
            f"Všechny dostupné formáty pro '{track_label}' jsou chráněny DRM.",
            provider="yt-dlp",
            track_label=track_label,
            external_url=info.get("webpage_url"),
        )


class YtDlpProvider:
    """Fallback search and audio stream downloader powered by yt-dlp."""

    def __init__(self, *, ydl_cls: type[yt_dlp.YoutubeDL] = yt_dlp.YoutubeDL) -> None:
        self._ydl_cls = ydl_cls

    def _search_sync(self, query: str, limit: int) -> list[dict[str, Any]]:
        opts = {
            "quiet": True,
            "no_warnings": True,
            "extract_flat": True,
            "skip_download": True,
            "ignoreerrors": True,
        }
        with self._ydl_cls(opts) as ydl:
            info = ydl.extract_info(f"ytsearch{limit}:{query}", download=False)
        if not info:
            return []
        return [e for e in (info.get("entries") or []) if e]

    async def search(
        self, query: str, search_type: str = "track", limit: int = 10
    ) -> SearchResult:
        """Search YouTube via yt-dlp (`ytsearchN:`)."""
        entries = await asyncio.to_thread(self._search_sync, query, max(1, min(25, limit)))
        tracks: list[Track] = []
        albums: list[Album] = []

        for idx, entry in enumerate(entries, start=1):
            vid = str(entry.get("id") or f"yt-{idx}")
            url = entry.get("url") or entry.get("webpage_url")
            if url and not str(url).startswith("http"):
                url = f"https://www.youtube.com/watch?v={vid}"
            title = str(entry.get("title") or "Unknown Title")
            uploader = str(entry.get("uploader") or entry.get("channel") or "YouTube")
            duration = int(entry.get("duration") or 0)
            thumbs = entry.get("thumbnails") or []
            cover = entry.get("thumbnail") or (thumbs[-1].get("url") if thumbs else None)

            track = Track(
                id=vid,
                title=title,
                artist=uploader,
                album=query,
                album_artist=uploader,
                track_number=idx,
                duration_s=duration,
                cover_url=cover,
                source=SourceType.YTDLP,
                youtube_url=url,
                external_url=url,
            )
            tracks.append(track)

        if tracks and search_type == "album":
            albums.append(
                Album(
                    id=f"yt-{tracks[0].id}",
                    title=query,
                    artist=tracks[0].artist,
                    total_tracks=len(tracks),
                    cover_url=tracks[0].cover_url,
                    source=SourceType.YTDLP,
                    external_url=tracks[0].youtube_url,
                    tracks=tracks,
                )
            )

        return SearchResult(
            query=query,
            search_type=search_type,
            source=SourceType.YTDLP,
            fallback_used=True,
            tracks=tracks,
            albums=albums,
        )

    @staticmethod
    def _format_selector(quality: str | None) -> str:
        if quality == "opus_256":
            return "bestaudio[acodec^=opus]/bestaudio/best"
        if quality == "aac_256":
            return "bestaudio[acodec^=mp4a]/bestaudio/best"
        return "bestaudio/best"

    def _download_sync(
        self,
        track: Track,
        temp_dir: Path,
        progress_cb: Callable[[float, int, int | None], None] | None = None,
        cancel_check: Callable[[], bool] | None = None,
        quality: str | None = None,
    ) -> tuple[Path, str]:
        temp_dir.mkdir(parents=True, exist_ok=True)
        target_query = track.youtube_url or f"ytsearch1:{track.artist} - {track.title} audio"
        outtmpl = str(temp_dir / f"{track.id}.%(ext)s")
        fmt_selector = self._format_selector(quality)

        # Step 1: Extract info WITHOUT downloading to strictly verify non-DRM
        probe_opts = {
            "quiet": True,
            "no_warnings": True,
            "format": fmt_selector,
            "noplaylist": True,
        }
        with self._ydl_cls(probe_opts) as ydl:
            info = ydl.extract_info(target_query, download=False)

        if not info:
            raise SourceUnavailableError(f"yt-dlp nenašel žádný zdroj pro '{track.display_label}'.")
        if "entries" in info:
            entries = [e for e in (info.get("entries") or []) if e]
            if not entries:
                raise SourceUnavailableError(
                    f"yt-dlp nenašel žádnou shodu pro '{track.display_label}'."
                )
            info = entries[0]

        _check_info_drm(info, track.display_label)
        webpage_url = str(info.get("webpage_url") or track.youtube_url or "")

        def _hook(status: dict[str, Any]) -> None:
            if cancel_check and cancel_check():
                raise SourceUnavailableError("Stahování zrušeno uživatelem.")
            if status.get("status") == "downloading" and progress_cb:
                downloaded = int(status.get("downloaded_bytes") or 0)
                total = status.get("total_bytes") or status.get("total_bytes_estimate")
                total_int = int(total) if total else None
                pct = (downloaded / total_int * 100.0) if total_int else 0.0
                progress_cb(min(100.0, pct), downloaded, total_int)

        dl_opts = {
            "quiet": True,
            "no_warnings": True,
            "format": fmt_selector,
            "outtmpl": outtmpl,
            "noplaylist": True,
            "continuedl": True,
            "nopart": False,
            "retries": 3,
            "progress_hooks": [_hook],
        }
        with self._ydl_cls(dl_opts) as ydl:
            dl_info = ydl.extract_info(webpage_url or target_query, download=True)
            if "entries" in dl_info:
                dl_info = dl_info["entries"][0]
            prepared = Path(ydl.prepare_filename(dl_info))

        if not prepared.exists():
            # Search temp_dir for downloaded file with matching prefix
            candidates = list(temp_dir.glob(f"{track.id}.*"))
            candidates = [c for c in candidates if not c.name.endswith(".part")]
            if not candidates:
                raise SourceUnavailableError(
                    f"yt-dlp nestáhl výstupní soubor pro '{track.display_label}'."
                )
            prepared = candidates[0]

        return prepared, webpage_url

    async def download_audio(
        self,
        track: Track,
        temp_dir: Path,
        progress_cb: Callable[[float, int, int | None], None] | None = None,
        cancel_check: Callable[[], bool] | None = None,
        quality: str | None = None,
    ) -> tuple[Path, str]:
        """Download best non-DRM audio stream via yt-dlp in a worker thread."""
        return await asyncio.to_thread(
            self._download_sync, track, temp_dir, progress_cb, cancel_check, quality
        )
