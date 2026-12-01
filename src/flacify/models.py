"""Domain models and enums for Flacify."""

from __future__ import annotations

from enum import StrEnum
from pathlib import Path
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, Field


class SourceType(StrEnum):
    MULTI = "multi"
    SPOTIFY = "spotify"
    ITUNES = "itunes"
    MUSICBRAINZ = "musicbrainz"
    DEEZER = "deezer"
    TIDAL = "tidal"
    YTDLP = "yt-dlp"
    DUCKDUCKGO = "duckduckgo"


class AudioQuality(StrEnum):
    """Supported output audio quality and format profiles."""

    FLAC_BEST = "flac_best"
    FLAC_24_96 = "flac_24_96"
    FLAC_24_48 = "flac_24_48"
    FLAC_16_441 = "flac_16_441"
    ALAC = "alac"
    WAV = "wav"
    MP3_320 = "mp3_320"
    MP3_192 = "mp3_192"
    OPUS_256 = "opus_256"
    AAC_256 = "aac_256"


class DownloadStatus(StrEnum):
    PENDING = "pending"
    DOWNLOADING = "downloading"
    CONVERTING = "converting"
    TAGGING = "tagging"
    PAUSED = "paused"
    COMPLETED = "completed"
    SKIPPED_DUPLICATE = "skipped_duplicate"
    BLOCKED_DRM = "blocked_drm"
    FAILED = "failed"
    CANCELLED = "cancelled"


class Track(BaseModel):
    """Represents a music track across search, queue, and tagging."""

    id: str = Field(default_factory=lambda: uuid4().hex[:12])
    title: str
    artist: str
    album: str = "Unknown Album"
    album_artist: str | None = None
    year: str | None = None
    original_date: str | None = None
    track_number: int = 1
    total_tracks: int | None = None
    disc_number: int = 1
    total_discs: int = 1
    duration_s: int = 0
    isrc: str | None = None
    genres: list[str] = Field(default_factory=list)
    label: str | None = None
    catalog_number: str | None = None
    barcode: str | None = None
    country: str | None = None
    media_format: str | None = None
    mb_recording_id: str | None = None
    mb_release_id: str | None = None
    mb_release_group_id: str | None = None
    cover_url: str | None = None
    source: SourceType = SourceType.SPOTIFY
    spotify_url: str | None = None
    deezer_url: str | None = None
    tidal_url: str | None = None
    youtube_url: str | None = None
    external_url: str | None = None

    @property
    def display_label(self) -> str:
        return f"{self.artist} - {self.title}"


class Album(BaseModel):
    """Represents a music album with optional populated tracklist."""

    id: str
    title: str
    artist: str
    release_date: str | None = None
    original_date: str | None = None
    year: str | None = None
    total_tracks: int = 0
    total_discs: int = 1
    genres: list[str] = Field(default_factory=list)
    label: str | None = None
    catalog_number: str | None = None
    barcode: str | None = None
    country: str | None = None
    media_format: str | None = None
    release_type: str | None = None
    status: str | None = None
    disambiguation: str | None = None
    mb_release_id: str | None = None
    mb_release_group_id: str | None = None
    cover_url: str | None = None
    cover_fallback_url: str | None = None
    source: SourceType = SourceType.SPOTIFY
    external_url: str | None = None
    tracks: list[Track] = Field(default_factory=list)

    @property
    def resolved_year(self) -> str | None:
        if self.year:
            return self.year[:4]
        if self.release_date and len(self.release_date) >= 4:
            return self.release_date[:4]
        if self.original_date and len(self.original_date) >= 4:
            return self.original_date[:4]
        return None

    @property
    def original_year(self) -> str | None:
        if self.original_date and len(self.original_date) >= 4:
            return self.original_date[:4]
        return None


class Artist(BaseModel):
    """Represents a music artist."""

    id: str
    name: str
    genres: list[str] = Field(default_factory=list)
    followers: int | None = None
    image_url: str | None = None
    source: SourceType = SourceType.SPOTIFY
    external_url: str | None = None


class SearchResult(BaseModel):
    """Unified search response returned by SearchService."""

    query: str
    search_type: str = "album"
    source: SourceType = SourceType.SPOTIFY
    fallback_used: bool = False
    warning: str | None = None
    albums: list[Album] = Field(default_factory=list)
    tracks: list[Track] = Field(default_factory=list)
    artists: list[Artist] = Field(default_factory=list)


class AudioSpecs(BaseModel):
    """Technical audio properties probed from ffprobe."""

    codec: str
    sample_rate: int
    bit_depth: int | None = None
    channels: int = 2
    duration_s: float = 0.0
    bitrate: int | None = None

    @property
    def is_standard_flac(self) -> bool:
        return self.codec.lower() == "flac" and self.sample_rate == 44100 and self.bit_depth == 16


class StreamCandidate(BaseModel):
    """Resolved downloadable stream candidate from an audio provider."""

    provider: SourceType
    url: str
    is_drm: bool = False
    quality_label: str = "FLAC 16-bit/44.1kHz"
    is_lossless: bool = True
    external_url: str | None = None
    headers: dict[str, str] = Field(default_factory=dict)
    extension: str = "flac"


class QueueItem(BaseModel):
    """Represents a single item in the download queue."""

    id: str = Field(default_factory=lambda: uuid4().hex[:12])
    batch_id: str | None = None
    track: Track
    status: DownloadStatus = DownloadStatus.PENDING
    progress: float = 0.0
    source_used: SourceType | None = None
    output_path: str | None = None
    error_message: str | None = None
    attempts: int = 0
    bytes_downloaded: int = 0
    total_bytes: int | None = None
    allow_ytdlp_fallback: bool = False
    preferred_source_override: SourceType | None = None
    quality_override: str | None = None
    extra: dict[str, Any] = Field(default_factory=dict)

    @property
    def is_finished(self) -> bool:
        return self.status in {
            DownloadStatus.COMPLETED,
            DownloadStatus.SKIPPED_DUPLICATE,
            DownloadStatus.BLOCKED_DRM,
            DownloadStatus.FAILED,
            DownloadStatus.CANCELLED,
        }


class AppSettingsModel(BaseModel):
    """Runtime editable settings persisted to SQLite."""

    output_dir: Path = Path("Hudba")
    max_concurrent_downloads: int = 3
    preferred_source: str = "deezer"
    search_provider: str = "multi"
    audio_quality: str = "flac_16_441"
    auto_ytdlp_fallback: bool = False
    auto_export_m3u: bool = True
