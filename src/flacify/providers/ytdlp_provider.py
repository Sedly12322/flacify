"""yt-dlp provider for fallback search and non-DRM audio download."""

from __future__ import annotations

import asyncio
import logging
import re
import unicodedata
from collections.abc import Callable
from pathlib import Path
from typing import Any

import yt_dlp

from flacify.exceptions import DRMProtectedError, SourceUnavailableError
from flacify.models import Album, SearchResult, SourceType, Track

logger = logging.getLogger(__name__)

_NON_ALNUM_SPACE_RE = re.compile(r"[^a-z0-9]+")
_WHITESPACE_RE = re.compile(r"\s+")

_FULL_ALBUM_MARKERS = (
    "full album",
    "complete album",
    "album stream",
    "full ep",
    "- ep",
    "dj set",
    "essential mix",
    "megamix",
    "compilation",
    "playlist",
    "1 hour",
    "2 hours",
    "live stream",
    "reversed",
    "slowed",
    "sped up",
    "nightcore",
    "8d audio",
    "bass boosted",
    "in a bathroom",
)

_VARIANT_PENALTY_TOKENS = (
    "remix",
    "bootleg",
    "cover",
    "live",
    "karaoke",
    "instrumental",
    "mashup",
    "reaction",
    "tutorial",
    "mix",
    "teaser",
    "snippet",
)


def _clean_query_text(text: str) -> str:
    """Normalize punctuation such as Unicode ellipses and smart quotes for search."""
    cleaned = (
        (text or "")
        .replace("…", " ")
        .replace("‘", "'")
        .replace("’", "'")
        .replace("“", '"')
        .replace("”", '"')
    )
    return _WHITESPACE_RE.sub(" ", cleaned).strip()


def _normalize_ascii(text: str) -> str:
    """Fold Unicode accents, lowercase, and keep alphanumeric space-separated tokens."""
    nfkd = unicodedata.normalize("NFKD", text or "")
    ascii_text = "".join(ch for ch in nfkd if not unicodedata.combining(ch)).lower()
    return _NON_ALNUM_SPACE_RE.sub(" ", ascii_text).strip()


def _tokenize(text: str) -> set[str]:
    norm = _normalize_ascii(text)
    return set(norm.split()) if norm else set()


def _build_search_queries(track: Track) -> list[str]:
    """Build ordered YouTube search queries favoring individual tracks over albums/mixes."""
    clean_artist = _clean_query_text(track.artist)
    clean_title = _clean_query_text(track.title)
    clean_album = _clean_query_text(track.album)

    candidates: list[str] = []
    primary = f"{clean_artist} {clean_title}".strip()
    if primary:
        candidates.append(primary)
        candidates.append(f"{primary} Topic")
    if clean_album and clean_album.lower() not in {"unknown album", clean_title.lower()}:
        candidates.append(f"{primary} {clean_album}".strip())

    seen: set[str] = set()
    queries: list[str] = []
    for q in candidates:
        key = q.lower()
        if q and key not in seen:
            seen.add(key)
            queries.append(q)
    return queries


def _is_rejected_candidate(entry: dict[str, Any], track: Track) -> bool:
    """Return True when a YouTube candidate is clearly a full album, mix, or wrong duration."""
    raw_title = str(entry.get("title") or "")
    cand_raw_lower = raw_title.lower()
    cand_norm = _normalize_ascii(raw_title)
    track_raw_lower = (track.title or "").lower()
    track_norm = _normalize_ascii(track.title)

    for marker in _FULL_ALBUM_MARKERS:
        in_cand = marker in cand_raw_lower or marker in cand_norm
        in_track = marker in track_raw_lower or marker in track_norm
        if in_cand and not in_track:
            return True

    cand_dur = int(entry.get("duration") or 0)
    if track.duration_s > 0 and cand_dur > 0:
        max_allowed = max(track.duration_s * 1.45, track.duration_s + 45)
        min_allowed = min(track.duration_s * 0.55, max(15, track.duration_s - 45))
        if cand_dur > max_allowed or cand_dur < min_allowed:
            return True
    elif track.duration_s <= 0 and cand_dur > 1080:
        if not any(kw in track_raw_lower for kw in ("mix", "set", "live")):
            return True

    return False


def _score_candidate(entry: dict[str, Any], track: Track) -> float:
    """Score a YouTube search entry for single-track accuracy; `-inf` if rejected."""
    if _is_rejected_candidate(entry, track):
        return float("-inf")

    cand_title = str(entry.get("title") or "")
    cand_norm = _normalize_ascii(cand_title)
    cand_tokens = _tokenize(cand_title)
    track_norm = _normalize_ascii(track.title)
    track_tokens = _tokenize(track.title)
    artist_norm = _normalize_ascii(track.artist)
    artist_tokens = _tokenize(track.artist)

    channel_raw = str(entry.get("channel") or entry.get("uploader") or "")
    channel_norm = _normalize_ascii(channel_raw)
    channel_tokens = _tokenize(channel_raw)

    title_overlap = len(track_tokens & cand_tokens)
    if track_tokens and title_overlap == 0:
        return float("-inf")

    artist_match = bool(
        artist_norm
        and (
            artist_norm in cand_norm
            or artist_norm in channel_norm
            or (artist_tokens and artist_tokens <= (cand_tokens | channel_tokens))
        )
    )

    score = 0.0
    if track_norm and track_norm in cand_norm:
        score += 45.0
    if track_tokens:
        recall = title_overlap / len(track_tokens)
        jaccard = title_overlap / max(1, len(track_tokens | cand_tokens))
        score += 35.0 * (0.7 * recall + 0.3 * jaccard)

    expected_artist_title = f"{artist_norm} {track_norm}".strip()
    if cand_norm and (cand_norm == track_norm or cand_norm == expected_artist_title):
        score += 20.0

    if artist_match:
        score += 25.0
    if channel_raw.lower().endswith("- topic") or (artist_norm and channel_norm == artist_norm):
        score += 15.0

    cand_dur = int(entry.get("duration") or 0)
    if track.duration_s > 0 and cand_dur > 0:
        diff = abs(cand_dur - track.duration_s)
        if diff <= 3:
            score += 50.0
        elif diff <= 10:
            score += 35.0
        elif diff <= 20:
            score += 20.0
        elif diff <= 45:
            score += 5.0
        else:
            score -= float(diff)

    for variant in _VARIANT_PENALTY_TOKENS:
        if variant in cand_tokens and variant not in track_tokens:
            score -= 35.0

    if any(mv in cand_norm for mv in ("music video", "official video")) and not any(
        mv in track_norm for mv in ("music video", "official video")
    ):
        score -= 5.0

    return score


def _select_best_candidate(
    entries: list[dict[str, Any]], track: Track
) -> dict[str, Any] | None:
    """Choose the best matching single-track entry from `ytsearch` results."""
    best_entry: dict[str, Any] | None = None
    best_score = 0.0
    for entry in entries:
        if not entry:
            continue
        score = _score_candidate(entry, track)
        if score > best_score:
            best_score = score
            best_entry = entry
    return best_entry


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
        outtmpl = str(temp_dir / f"{track.id}.%(ext)s")
        fmt_selector = self._format_selector(quality)

        probe_opts = {
            "quiet": True,
            "no_warnings": True,
            "format": fmt_selector,
            "noplaylist": True,
        }

        info: dict[str, Any] | None = None
        if track.youtube_url:
            with self._ydl_cls(probe_opts) as ydl:
                probed = ydl.extract_info(track.youtube_url, download=False)
            if probed:
                if "entries" in probed:
                    entries = [e for e in (probed.get("entries") or []) if e]
                    probed = entries[0] if entries else None
                if probed:
                    _check_info_drm(probed, track.display_label)
                    info = probed
        else:
            flat_opts = {
                "quiet": True,
                "no_warnings": True,
                "extract_flat": True,
                "skip_download": True,
                "ignoreerrors": True,
                "noplaylist": True,
            }
            for q in _build_search_queries(track):
                with self._ydl_cls(flat_opts) as ydl:
                    search_info = ydl.extract_info(f"ytsearch8:{q}", download=False)
                if not search_info:
                    continue

                # Support simple mock extractors that return a single video dict without `entries`
                if "entries" not in search_info:
                    _check_info_drm(search_info, track.display_label)
                    info = search_info
                    break

                entries = [e for e in (search_info.get("entries") or []) if e]
                cand = _select_best_candidate(entries, track)
                if not cand:
                    continue

                vid = str(cand.get("id") or "")
                cand_url = str(cand.get("webpage_url") or cand.get("url") or "")
                if cand_url and not cand_url.startswith("http"):
                    cand_url = f"https://www.youtube.com/watch?v={vid or cand_url}"
                elif not cand_url and vid:
                    cand_url = f"https://www.youtube.com/watch?v={vid}"
                if not cand_url:
                    continue

                with self._ydl_cls(probe_opts) as ydl:
                    full_info = ydl.extract_info(cand_url, download=False)
                if not full_info:
                    continue
                if "entries" in full_info:
                    sub_entries = [e for e in (full_info.get("entries") or []) if e]
                    full_info = sub_entries[0] if sub_entries else None
                if not full_info:
                    continue

                _check_info_drm(full_info, track.display_label)
                if _is_rejected_candidate(full_info, track):
                    logger.warning(
                        "yt-dlp rejected candidate '%s' (%ss) for '%s'",
                        full_info.get("title"),
                        full_info.get("duration"),
                        track.display_label,
                    )
                    continue
                info = full_info
                break

        if not info:
            raise SourceUnavailableError(
                f"yt-dlp nenašel odpovídající jednotlivou skladbu pro '{track.display_label}' "
                "(nalezena pouze celá alba, mixy nebo odlišná délka)."
            )

        webpage_url = str(info.get("webpage_url") or track.youtube_url or "")
        logger.info(
            "yt-dlp selected '%s' (%ss) -> %s for '%s'",
            info.get("title"),
            info.get("duration"),
            webpage_url,
            track.display_label,
        )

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
        target_download_url = webpage_url or f"ytsearch1:{_clean_query_text(track.artist)} {_clean_query_text(track.title)}"
        with self._ydl_cls(dl_opts) as ydl:
            dl_info = ydl.extract_info(target_download_url, download=True)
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
