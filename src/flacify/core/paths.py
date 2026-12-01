"""Filesystem path helpers, sanitization, and deduplication normalization."""

from __future__ import annotations

import re
import unicodedata
from pathlib import Path

from flacify.models import Track

_INVALID_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_WHITESPACE_RE = re.compile(r"\s+")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")


def sanitize_filename(name: str, max_len: int = 120) -> str:
    """Sanitize a string for safe cross-platform directory and file names."""
    cleaned = _INVALID_CHARS_RE.sub("_", name or "")
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip().rstrip(". ")
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip(". ")
    return cleaned or "Unknown"


def build_album_dir(
    output_dir: Path,
    artist: str,
    album: str,
    year: str | int | None = None,
) -> Path:
    """Return `[output_dir / {Umělec} / {Album} ({Rok})]` (or without year if missing)."""
    safe_artist = sanitize_filename(artist)
    safe_album = sanitize_filename(album)
    year_str = str(year).strip()[:4] if year is not None and str(year).strip() else ""
    folder_name = f"{safe_album} ({year_str})" if year_str else safe_album
    return output_dir / safe_artist / folder_name


def build_track_path(output_dir: Path, track: Track, extension: str = "flac") -> Path:
    """Return target audio file path inside the formatted album directory."""
    album_artist = track.album_artist or track.artist
    album_dir = build_album_dir(output_dir, album_artist, track.album, track.year)
    safe_title = sanitize_filename(track.title)
    ext = extension.lstrip(".").lower() or "flac"
    filename = f"{track.track_number:02d} - {safe_title}.{ext}"
    return album_dir / filename


def normalize_for_dedup(text: str) -> str:
    """Normalize text (strip accents, lowercase, alphanumeric only) for deduplication."""
    nfkd = unicodedata.normalize("NFKD", text or "")
    ascii_text = "".join(ch for ch in nfkd if not unicodedata.combining(ch))
    return _NON_ALNUM_RE.sub("", ascii_text.lower())


def make_dedup_key(title: str, artist: str) -> tuple[str, str]:
    """Build normalized `(title, artist)` tuple for duplicate detection."""
    return normalize_for_dedup(title), normalize_for_dedup(artist)
