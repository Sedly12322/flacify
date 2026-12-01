"""Application configuration loaded from environment / .env."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Flacify settings loaded from `.env` and environment variables."""

    model_config = SettingsConfigDict(
        env_file=(Path.home() / ".config" / "flacify" / ".env", ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Spotify API
    spotify_client_id: str = ""
    spotify_client_secret: str = ""

    # Deezer
    deezer_arl: str = ""
    deezer_custom_flac_url: str = ""

    # Tidal
    tidal_client_id: str = ""
    tidal_client_secret: str = ""
    tidal_access_token: str = ""
    tidal_custom_flac_url: str = ""

    # Download & Storage
    output_dir: Path = Field(default_factory=lambda: Path.home() / "Hudba")
    max_concurrent_downloads: int = Field(default=3, ge=1, le=5)
    preferred_source: Literal["deezer", "tidal", "yt-dlp"] = "deezer"
    search_provider: Literal[
        "multi", "itunes", "musicbrainz", "deezer", "spotify", "yt-dlp", "duckduckgo"
    ] = "multi"
    audio_quality: Literal[
        "flac_best",
        "flac_24_96",
        "flac_24_48",
        "flac_16_441",
        "alac",
        "wav",
        "mp3_320",
        "mp3_192",
        "opus_256",
        "aac_256",
    ] = "flac_16_441"
    auto_ytdlp_fallback: bool = False
    auto_export_m3u: bool = True

    # Database & Logging
    db_path: Path = Field(
        default_factory=lambda: Path.home() / ".local" / "share" / "flacify" / "flacify.db"
    )
    log_file: Path = Field(
        default_factory=lambda: Path.home() / ".local" / "share" / "flacify" / "logs" / "flacify.log"
    )
    log_level: str = "INFO"

    @field_validator("output_dir", "db_path", "log_file", mode="before")
    @classmethod
    def _expand_user_paths(cls, value: str | Path) -> Path:
        return Path(value).expanduser()

    @field_validator("preferred_source", mode="before")
    @classmethod
    def _normalize_source(cls, value: str) -> str:
        normalized = str(value).strip().lower()
        if normalized not in {"deezer", "tidal", "yt-dlp"}:
            raise ValueError("preferred_source must be one of: deezer, tidal, yt-dlp")
        return normalized

    @field_validator("search_provider", mode="before")
    @classmethod
    def _normalize_search_provider(cls, value: str) -> str:
        normalized = str(value).strip().lower()
        valid = {"multi", "itunes", "musicbrainz", "deezer", "spotify", "yt-dlp", "duckduckgo"}
        if normalized not in valid:
            raise ValueError(f"search_provider must be one of: {', '.join(sorted(valid))}")
        return normalized

    @field_validator("audio_quality", mode="before")
    @classmethod
    def _normalize_audio_quality(cls, value: str) -> str:
        normalized = str(value).strip().lower()
        valid = {
            "flac_best",
            "flac_24_96",
            "flac_24_48",
            "flac_16_441",
            "alac",
            "wav",
            "mp3_320",
            "mp3_192",
            "opus_256",
            "aac_256",
        }
        if normalized not in valid:
            raise ValueError(f"audio_quality must be one of: {', '.join(sorted(valid))}")
        return normalized

    @property
    def has_spotify_credentials(self) -> bool:
        return bool(self.spotify_client_id.strip() and self.spotify_client_secret.strip())

    @property
    def has_tidal_credentials(self) -> bool:
        return bool(
            self.tidal_access_token.strip()
            or (self.tidal_client_id.strip() and self.tidal_client_secret.strip())
            or self.tidal_custom_flac_url.strip()
        )
