"""Parallel download manager with queue persistence, resume, dedup, DRM blocking, and M3U export."""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx

from flacify.config import Settings
from flacify.core.audio import AudioProcessor, get_quality_profile
from flacify.core.exporter import export_album_m3u
from flacify.core.paths import build_album_dir, build_track_path, make_dedup_key
from flacify.core.rate_limit import retry_with_backoff
from flacify.core.tagger import FlacTagger
from flacify.db.repository import SQLiteRepository
from flacify.exceptions import DRMProtectedError, FlacifyError, RateLimitError, SourceUnavailableError
from flacify.models import (
    Album,
    AudioQuality,
    DownloadStatus,
    QueueItem,
    SourceType,
    StreamCandidate,
    Track,
)
from flacify.providers.deezer import DeezerProvider
from flacify.providers.tidal import TidalProvider
from flacify.providers.ytdlp_provider import YtDlpProvider

logger = logging.getLogger(__name__)


def _supports_kwarg(fn: Any, kwarg: str) -> bool:
    """Return True if callable `fn` accepts `kwarg` explicitly or via `**kwargs`."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD or param.name == kwarg:
            return True
    return False


@dataclass
class BatchTracker:
    """Tracks album/batch progress for summary reporting."""

    batch_id: str
    album_title: str
    album_artist: str
    album_year: str | None
    total_tracks: int
    quality: AudioQuality = AudioQuality.FLAC_16_441
    item_ids: list[str] = field(default_factory=list)
    completed_files: list[tuple[Track, Path]] = field(default_factory=list)
    m3u_path: Path | None = None


class DownloadManager:
    """Manages concurrent downloads, retries, pause/resume/cancel, resampling, and tagging."""

    def __init__(
        self,
        *,
        settings: Settings,
        repo: SQLiteRepository | None,
        deezer: DeezerProvider,
        tidal: TidalProvider,
        ytdlp: YtDlpProvider,
        audio: AudioProcessor | None = None,
        tagger: FlacTagger | None = None,
        http_client: httpx.AsyncClient | None = None,
        on_update: Callable[[QueueItem, str | None], None] | None = None,
        on_batch_complete: Callable[[str], None] | None = None,
    ) -> None:
        self.settings = settings
        self.repo = repo
        self.deezer = deezer
        self.tidal = tidal
        self.ytdlp = ytdlp
        self.audio = audio or AudioProcessor()
        self.tagger = tagger or FlacTagger()
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(timeout=60.0, follow_redirects=True)
        self.on_update = on_update
        self.on_batch_complete = on_batch_complete

        self.items: dict[str, QueueItem] = {}
        self._order: list[str] = []
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._pause_events: dict[str, asyncio.Event] = {}
        self._cancel_flags: dict[str, bool] = {}
        self._batches: dict[str, BatchTracker] = {}
        self._cover_cache: dict[str, bytes] = {}

        # Dynamic concurrency limiter supporting runtime max_concurrent_downloads updates
        self._max_concurrent = max(1, min(5, settings.max_concurrent_downloads))
        self._active_slots = 0
        self._slot_cond = asyncio.Condition()

    async def close(self) -> None:
        for task in list(self._tasks.values()):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks.values(), return_exceptions=True)
        if self._owns_client:
            await self._client.aclose()

    def set_max_concurrent(self, limit: int) -> None:
        self._max_concurrent = max(1, min(5, limit))
        self.settings.max_concurrent_downloads = self._max_concurrent

    async def _acquire_slot(self) -> None:
        async with self._slot_cond:
            await self._slot_cond.wait_for(lambda: self._active_slots < self._max_concurrent)
            self._active_slots += 1

    async def _release_slot(self) -> None:
        async with self._slot_cond:
            self._active_slots = max(0, self._active_slots - 1)
            self._slot_cond.notify_all()

    def ordered_items(self) -> list[QueueItem]:
        return [self.items[i] for i in self._order if i in self.items]

    async def restore_queue(self, *, auto_start: bool = False) -> list[QueueItem]:
        """Reload unfinished queue items persisted in SQLite."""
        if self.repo is None:
            return []
        restored = await self.repo.load_unfinished_queue()
        for item in restored:
            if item.id not in self.items:
                self.items[item.id] = item
                self._order.append(item.id)
                ev = asyncio.Event()
                if item.status != DownloadStatus.PAUSED:
                    ev.set()
                self._pause_events[item.id] = ev
                self._cancel_flags[item.id] = False
                if auto_start and item.status == DownloadStatus.PENDING:
                    self._start_item_task(item.id)
        return restored

    async def _emit(self, item: QueueItem, message: str | None = None) -> None:
        if self.repo is not None:
            try:
                await self.repo.upsert_queue_item(item)
            except Exception as exc:
                logger.debug("Queue persistence error: %s", exc)
        if self.on_update is not None:
            try:
                self.on_update(item, message)
            except Exception as exc:
                logger.debug("Queue callback error: %s", exc)

    def _is_in_active_queue(
        self,
        track: Track,
        exclude_id: str | None = None,
        quality: str | None = None,
    ) -> bool:
        target_key = make_dedup_key(track.title, track.artist)
        target_profile = get_quality_profile(quality or self.settings.audio_quality)
        for qid, existing in self.items.items():
            if qid == exclude_id or existing.status in {
                DownloadStatus.CANCELLED,
                DownloadStatus.FAILED,
                DownloadStatus.BLOCKED_DRM,
            }:
                continue
            existing_profile = get_quality_profile(
                existing.quality_override or self.settings.audio_quality
            )
            if existing_profile.id != target_profile.id:
                continue
            if make_dedup_key(existing.track.title, existing.track.artist) == target_key:
                if (
                    track.duration_s <= 0
                    or existing.track.duration_s <= 0
                    or abs(track.duration_s - existing.track.duration_s) <= 3
                ):
                    return True
        return False

    async def _check_duplicate(self, item: QueueItem) -> str | None:
        """Return reason string if track is already downloaded or present on disk."""
        profile = get_quality_profile(item.quality_override or self.settings.audio_quality)
        target_path = build_track_path(
            self.settings.output_dir, item.track, extension=profile.extension
        )
        if target_path.exists() and target_path.stat().st_size > 0:
            return f"Soubor již existuje: {target_path}"
        if self.repo is not None:
            dup = await self.repo.find_duplicate(
                item.track.title, item.track.artist, item.track.duration_s
            )
            if dup is not None:
                dup_path = Path(str(dup["file_path"]))
                if dup_path.exists() and dup_path.suffix.lower() == target_path.suffix.lower():
                    return f"Duplicitní skladba v historii: {dup_path}"
        return None

    async def enqueue_track(
        self,
        track: Track,
        *,
        allow_ytdlp_fallback: bool | None = None,
        preferred_source: SourceType | None = None,
        quality: str | None = None,
        batch_id: str | None = None,
    ) -> QueueItem:
        """Add a single track to the download queue and start processing."""
        resolved_quality = quality or self.settings.audio_quality
        item = QueueItem(
            batch_id=batch_id,
            track=track,
            status=DownloadStatus.PENDING,
            allow_ytdlp_fallback=(
                self.settings.auto_ytdlp_fallback
                if allow_ytdlp_fallback is None
                else allow_ytdlp_fallback
            ),
            preferred_source_override=preferred_source,
            quality_override=resolved_quality,
        )
        if self._is_in_active_queue(track, quality=resolved_quality):
            item.status = DownloadStatus.SKIPPED_DUPLICATE
            item.progress = 100.0
            item.error_message = "Duplicitní skladba již je ve frontě."
            self.items[item.id] = item
            self._order.append(item.id)
            await self._emit(item, item.error_message)
            return item

        self.items[item.id] = item
        self._order.append(item.id)
        ev = asyncio.Event()
        ev.set()
        self._pause_events[item.id] = ev
        self._cancel_flags[item.id] = False
        await self._emit(item, f"Přidáno do fronty: {track.display_label}")
        self._start_item_task(item.id)
        return item

    async def enqueue_album(
        self,
        album: Album,
        *,
        allow_ytdlp_fallback: bool | None = None,
        preferred_source: SourceType | None = None,
        quality: str | None = None,
    ) -> tuple[str, list[QueueItem]]:
        """Enqueue all tracks in an album (supports 50+ track albums in batches)."""
        batch_id = uuid4().hex[:10]
        tracks = album.tracks or []
        resolved_profile = get_quality_profile(quality or self.settings.audio_quality)
        tracker = BatchTracker(
            batch_id=batch_id,
            album_title=album.title,
            album_artist=album.artist,
            album_year=album.resolved_year,
            total_tracks=len(tracks),
            quality=resolved_profile.id,
        )
        self._batches[batch_id] = tracker

        enqueued: list[QueueItem] = []
        # Enqueue in batches of 25 to keep UI responsive for 50+ track albums
        for idx, track in enumerate(tracks):
            if not track.album or track.album == "Unknown Album":
                track.album = album.title
            if not track.album_artist:
                track.album_artist = album.artist
            if not track.year:
                track.year = album.resolved_year
            if not track.cover_url:
                track.cover_url = album.cover_url
            if not track.total_tracks:
                track.total_tracks = album.total_tracks or len(tracks)

            item = await self.enqueue_track(
                track,
                allow_ytdlp_fallback=allow_ytdlp_fallback,
                preferred_source=preferred_source,
                quality=resolved_profile.id.value,
                batch_id=batch_id,
            )
            tracker.item_ids.append(item.id)
            if item.status == DownloadStatus.SKIPPED_DUPLICATE:
                target = build_track_path(
                    self.settings.output_dir, track, extension=resolved_profile.extension
                )
                if target.exists():
                    tracker.completed_files.append((track, target))
            enqueued.append(item)
            if (idx + 1) % 25 == 0:
                await asyncio.sleep(0)

        await self._check_batch_completion(batch_id)
        return batch_id, enqueued

    def _start_item_task(self, item_id: str) -> None:
        existing = self._tasks.get(item_id)
        if existing and not existing.done():
            return
        task = asyncio.create_task(self._process_item(item_id), name=f"dl-{item_id}")
        self._tasks[item_id] = task

    async def pause(self, item_id: str) -> None:
        item = self.items.get(item_id)
        if not item or item.is_finished:
            return
        ev = self._pause_events.get(item_id)
        if ev:
            ev.clear()
        item.status = DownloadStatus.PAUSED
        await self._emit(item, f"Pozastaveno: {item.track.display_label}")

    async def resume(self, item_id: str) -> None:
        item = self.items.get(item_id)
        if not item or item.status != DownloadStatus.PAUSED:
            return
        ev = self._pause_events.get(item_id)
        if ev:
            ev.set()
        item.status = DownloadStatus.PENDING
        await self._emit(item, f"Obnoveno: {item.track.display_label}")
        if item_id not in self._tasks or self._tasks[item_id].done():
            self._start_item_task(item_id)

    async def cancel(self, item_id: str) -> None:
        item = self.items.get(item_id)
        if not item or item.is_finished:
            return
        self._cancel_flags[item_id] = True
        ev = self._pause_events.get(item_id)
        if ev:
            ev.set()
        task = self._tasks.get(item_id)
        if task and not task.done():
            task.cancel()
        item.status = DownloadStatus.CANCELLED
        item.error_message = "Zrušeno uživatelem"
        await self._emit(item, f"Zrušeno: {item.track.display_label}")
        if item.batch_id:
            await self._check_batch_completion(item.batch_id)

    async def retry(self, item_id: str, *, force_ytdlp: bool = False) -> None:
        item = self.items.get(item_id)
        if not item:
            return
        if force_ytdlp:
            item.allow_ytdlp_fallback = True
            item.preferred_source_override = SourceType.YTDLP
        item.status = DownloadStatus.PENDING
        item.error_message = None
        item.progress = 0.0
        self._cancel_flags[item_id] = False
        ev = self._pause_events.setdefault(item_id, asyncio.Event())
        ev.set()
        await self._emit(item, f"Opakování stahování: {item.track.display_label}")
        self._start_item_task(item_id)

    async def pause_all(self) -> None:
        for item_id, item in list(self.items.items()):
            if not item.is_finished and item.status != DownloadStatus.PAUSED:
                await self.pause(item_id)

    async def resume_all(self) -> None:
        for item_id, item in list(self.items.items()):
            if item.status == DownloadStatus.PAUSED:
                await self.resume(item_id)

    async def clear_finished(self) -> None:
        to_remove = [qid for qid, item in self.items.items() if item.is_finished]
        for qid in to_remove:
            self.items.pop(qid, None)
            if qid in self._order:
                self._order.remove(qid)
            if self.repo is not None:
                await self.repo.delete_queue_item(qid)

    async def wait_all(self) -> None:
        """Await all currently scheduled download tasks."""
        while True:
            pending = [t for t in self._tasks.values() if not t.done()]
            if not pending:
                break
            await asyncio.gather(*pending, return_exceptions=True)

    def get_batch_summary(self, batch_id: str) -> str | None:
        tracker = self._batches.get(batch_id)
        if not tracker:
            return None
        done_ok = sum(
            1
            for qid in tracker.item_ids
            if qid in self.items
            and self.items[qid].status in {DownloadStatus.COMPLETED, DownloadStatus.SKIPPED_DUPLICATE}
        )
        if tracker.quality == AudioQuality.FLAC_16_441:
            return f"Staženo {done_ok}/{tracker.total_tracks} skladeb ve FLAC kvalitě"
        profile = get_quality_profile(tracker.quality)
        if profile.extension == "flac":
            return f"Staženo {done_ok}/{tracker.total_tracks} skladeb ve FLAC kvalitě ({profile.short_label})"
        return f"Staženo {done_ok}/{tracker.total_tracks} skladeb ({profile.short_label})"

    async def _check_batch_completion(self, batch_id: str) -> None:
        tracker = self._batches.get(batch_id)
        if not tracker or tracker.total_tracks == 0:
            return
        items = [self.items[qid] for qid in tracker.item_ids if qid in self.items]
        if len(items) < tracker.total_tracks:
            return
        if not all(it.is_finished for it in items):
            return

        if self.settings.auto_export_m3u and tracker.completed_files and tracker.m3u_path is None:
            album_dir = build_album_dir(
                self.settings.output_dir,
                tracker.album_artist,
                tracker.album_title,
                tracker.album_year,
            )
            tracker.m3u_path = export_album_m3u(
                album_dir, tracker.completed_files, playlist_name=tracker.album_title
            )

        summary = self.get_batch_summary(batch_id)
        if summary and self.on_batch_complete:
            self.on_batch_complete(summary)

    def _provider_chain(self, item: QueueItem) -> list[SourceType]:
        pref = item.preferred_source_override or SourceType(self.settings.preferred_source)
        if pref == SourceType.YTDLP:
            return [SourceType.YTDLP]
        if pref == SourceType.TIDAL:
            chain = [SourceType.TIDAL, SourceType.DEEZER]
        else:
            chain = [SourceType.DEEZER, SourceType.TIDAL]
        if item.allow_ytdlp_fallback or self.settings.auto_ytdlp_fallback:
            chain.append(SourceType.YTDLP)
        return chain

    async def _wait_if_paused(self, item_id: str) -> None:
        ev = self._pause_events.get(item_id)
        if ev is not None:
            await ev.wait()
        if self._cancel_flags.get(item_id):
            raise asyncio.CancelledError()

    async def _download_http_with_resume(
        self,
        item: QueueItem,
        candidate: StreamCandidate,
        part_path: Path,
    ) -> Path:
        """Download HTTP stream to `.part` with Range resume and exponential backoff."""
        part_path.parent.mkdir(parents=True, exist_ok=True)

        async def _attempt() -> Path:
            await self._wait_if_paused(item.id)
            existing_bytes = part_path.stat().st_size if part_path.exists() else 0
            headers = dict(candidate.headers)
            if existing_bytes > 0:
                headers["Range"] = f"bytes={existing_bytes}-"

            async with self._client.stream("GET", candidate.url, headers=headers) as resp:
                if resp.status_code == 429:
                    raise RateLimitError(
                        "Stream download rate limited",
                        retry_after=float(resp.headers.get("Retry-After", "2")),
                    )
                if resp.status_code == 416 and existing_bytes > 0:
                    # Already complete
                    return part_path
                if resp.status_code >= 400:
                    raise SourceUnavailableError(
                        f"HTTP {resp.status_code} při stahování {candidate.url}"
                    )

                is_resumed = resp.status_code == 206 and existing_bytes > 0
                mode = "ab" if is_resumed else "wb"
                downloaded = existing_bytes if is_resumed else 0

                content_len = resp.headers.get("Content-Length")
                total_bytes: int | None = None
                if content_len and content_len.isdigit():
                    total_bytes = downloaded + int(content_len)
                item.total_bytes = total_bytes

                with part_path.open(mode) as fh:
                    async for chunk in resp.aiter_bytes(chunk_size=65536):
                        await self._wait_if_paused(item.id)
                        if not chunk:
                            continue
                        fh.write(chunk)
                        downloaded += len(chunk)
                        item.bytes_downloaded = downloaded
                        if total_bytes and total_bytes > 0:
                            item.progress = min(85.0, (downloaded / total_bytes) * 85.0)
                        await self._emit(item)
            return part_path

        def _on_retry(attempt: int, exc: BaseException, _delay: float) -> None:
            item.attempts = attempt
            item.error_message = f"Pokus {attempt}/3 po chybě sítě: {exc}"

        return await retry_with_backoff(_attempt, max_retries=3, on_retry=_on_retry)

    async def _fetch_cover_cached(self, url: str | None) -> bytes | None:
        if not url:
            return None
        if url in self._cover_cache:
            return self._cover_cache[url]
        data = await self.tagger.fetch_cover_art(url, client=self._client)
        if data:
            self._cover_cache[url] = data
        return data

    async def _process_item(self, item_id: str) -> None:
        item = self.items[item_id]
        profile = get_quality_profile(item.quality_override or self.settings.audio_quality)
        acquired = False
        temp_files: list[Path] = []
        try:
            await self._wait_if_paused(item_id)
            await self._acquire_slot()
            acquired = True
            await self._wait_if_paused(item_id)

            # Deduplication check
            dup_reason = await self._check_duplicate(item)
            if dup_reason:
                item.status = DownloadStatus.SKIPPED_DUPLICATE
                item.progress = 100.0
                item.error_message = dup_reason
                await self._emit(item, dup_reason)
                return

            target_path = build_track_path(
                self.settings.output_dir, item.track, extension=profile.extension
            )
            temp_dir = target_path.parent / ".flacify_tmp"
            temp_dir.mkdir(parents=True, exist_ok=True)

            item.status = DownloadStatus.DOWNLOADING
            await self._emit(item)

            downloaded_raw: Path | None = None
            drm_errors: list[DRMProtectedError] = []
            last_error: Exception | None = None

            for source in self._provider_chain(item):
                await self._wait_if_paused(item_id)
                try:
                    if source == SourceType.DEEZER:
                        dz_kwargs = (
                            {"quality": profile.id.value}
                            if _supports_kwarg(self.deezer.resolve_stream, "quality")
                            else {}
                        )
                        candidate = await self.deezer.resolve_stream(item.track, **dz_kwargs)
                        part_path = temp_dir / f"{item.id}.{candidate.extension}.part"
                        temp_files.append(part_path)
                        downloaded_raw = await self._download_http_with_resume(
                            item, candidate, part_path
                        )
                        item.source_used = SourceType.DEEZER
                        break
                    elif source == SourceType.TIDAL:
                        td_kwargs = (
                            {"quality": profile.id.value}
                            if _supports_kwarg(self.tidal.resolve_stream, "quality")
                            else {}
                        )
                        candidate = await self.tidal.resolve_stream(item.track, **td_kwargs)
                        part_path = temp_dir / f"{item.id}.{candidate.extension}.part"
                        temp_files.append(part_path)
                        downloaded_raw = await self._download_http_with_resume(
                            item, candidate, part_path
                        )
                        item.source_used = SourceType.TIDAL
                        break
                    elif source == SourceType.YTDLP:
                        if drm_errors:
                            warn = (
                                f"Varování: Deezer/Tidal chráněno DRM, použit fallback yt-dlp "
                                f"pro '{item.track.display_label}'"
                            )
                            logger.warning(warn)
                            item.error_message = warn
                            await self._emit(item, warn)

                        def _yt_progress(pct: float, dl_bytes: int, tot_bytes: int | None) -> None:
                            item.bytes_downloaded = dl_bytes
                            item.total_bytes = tot_bytes
                            item.progress = min(85.0, pct * 0.85)

                        yt_kwargs = (
                            {"quality": profile.id.value}
                            if _supports_kwarg(self.ytdlp.download_audio, "quality")
                            else {}
                        )
                        raw_path, yt_url = await self.ytdlp.download_audio(
                            item.track,
                            temp_dir,
                            progress_cb=_yt_progress,
                            cancel_check=lambda: self._cancel_flags.get(item.id, False),
                            **yt_kwargs,
                        )
                        if yt_url:
                            item.track.youtube_url = yt_url
                        downloaded_raw = raw_path
                        temp_files.append(raw_path)
                        item.source_used = SourceType.YTDLP
                        break
                except DRMProtectedError as drm_exc:
                    drm_errors.append(drm_exc)
                    logger.warning("DRM protection blocked stream: %s", drm_exc)
                    continue
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    last_error = exc
                    logger.warning("Provider %s failed for %s: %s", source, item.track.display_label, exc)
                    continue

            if downloaded_raw is None:
                if drm_errors and not (item.allow_ytdlp_fallback or self.settings.auto_ytdlp_fallback):
                    primary_drm = drm_errors[0]
                    item.status = DownloadStatus.BLOCKED_DRM
                    item.error_message = (
                        f"DRM blokace ({primary_drm.provider}). "
                        "Nabídka: povolte yt-dlp fallback [y] nebo exportujte odkazy [e]. "
                        f"Odkaz: {primary_drm.external_url or ''}"
                    ).strip()
                    await self._emit(item, item.error_message)
                    return
                if drm_errors:
                    item.status = DownloadStatus.BLOCKED_DRM
                    item.error_message = str(drm_errors[-1])
                    await self._emit(item, item.error_message)
                    return
                raise last_error or SourceUnavailableError(
                    f"Žádný dostupný zdroj pro '{item.track.display_label}'."
                )

            # Audio conversion & verification
            await self._wait_if_paused(item_id)
            item.status = DownloadStatus.CONVERTING
            item.progress = 88.0
            await self._emit(item)
            if hasattr(self.audio, "convert_to_quality"):
                specs = await self.audio.convert_to_quality(downloaded_raw, target_path, profile.id)
            else:
                specs = await self.audio.ensure_flac_16_441(downloaded_raw, target_path)

            # Tagging & Cover Art
            await self._wait_if_paused(item_id)
            item.status = DownloadStatus.TAGGING
            item.progress = 95.0
            await self._emit(item)
            cover_bytes = await self._fetch_cover_cached(item.track.cover_url)
            if hasattr(self.tagger, "tag_audio"):
                self.tagger.tag_audio(target_path, item.track, cover_bytes)
            else:
                self.tagger.tag_flac(target_path, item.track, cover_bytes)

            item.output_path = str(target_path)
            item.status = DownloadStatus.COMPLETED
            item.progress = 100.0
            if not item.error_message:
                codec_label = specs.codec.upper()
                if profile.is_lossless:
                    item.error_message = (
                        f"{codec_label} {specs.bit_depth or 16}-bit/{specs.sample_rate}Hz ({item.source_used})"
                    )
                else:
                    kbps = (
                        (specs.bitrate // 1000)
                        if specs.bitrate
                        else (profile.bitrate_kbps or 0)
                    )
                    item.error_message = (
                        f"{codec_label} {kbps}kbps/{specs.sample_rate}Hz ({item.source_used})"
                    )

            if self.repo is not None:
                await self.repo.record_download(
                    title=item.track.title,
                    artist=item.track.artist,
                    album=item.track.album,
                    year=item.track.year,
                    duration_s=item.track.duration_s,
                    source=str(item.source_used or ""),
                    file_path=str(target_path),
                    sample_rate=specs.sample_rate,
                    bit_depth=specs.bit_depth,
                )

            if item.batch_id and item.batch_id in self._batches:
                self._batches[item.batch_id].completed_files.append((item.track, target_path))

            await self._emit(item, f"Dokončeno: {item.track.display_label}")

        except asyncio.CancelledError:
            if item.status != DownloadStatus.PAUSED:
                item.status = DownloadStatus.CANCELLED
                item.error_message = item.error_message or "Zrušeno"
                await self._emit(item)
        except FlacifyError as exc:
            item.status = DownloadStatus.FAILED
            item.error_message = str(exc)
            logger.error("Download failed for %s: %s", item.track.display_label, exc)
            await self._emit(item, item.error_message)
        except Exception as exc:
            item.status = DownloadStatus.FAILED
            item.error_message = f"Neočekávaná chyba: {exc}"
            logger.exception("Unexpected error downloading %s", item.track.display_label)
            await self._emit(item, item.error_message)
        finally:
            if acquired:
                await self._release_slot()
            # Cleanup temporary files on finished states (keep .part when paused for resume!)
            if item.status != DownloadStatus.PAUSED:
                for tmp in temp_files:
                    try:
                        if tmp.exists():
                            tmp.unlink()
                    except OSError:
                        pass
                # Clean empty .flacify_tmp directory if unused
                target_path = build_track_path(
                    self.settings.output_dir, item.track, extension=profile.extension
                )
                tmp_dir = target_path.parent / ".flacify_tmp"
                if tmp_dir.exists() and not any(tmp_dir.iterdir()):
                    try:
                        tmp_dir.rmdir()
                    except OSError:
                        pass
            if item.batch_id:
                await self._check_batch_completion(item.batch_id)
