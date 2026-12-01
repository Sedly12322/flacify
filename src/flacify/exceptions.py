"""Custom exception hierarchy for Flacify."""

from __future__ import annotations


class FlacifyError(Exception):
    """Base exception for all Flacify errors."""


class DRMProtectedError(FlacifyError):
    """Raised when a requested audio stream is protected by DRM and blocked by policy."""

    def __init__(
        self,
        message: str,
        *,
        provider: str = "",
        track_label: str = "",
        external_url: str | None = None,
    ) -> None:
        super().__init__(message)
        self.provider = provider
        self.track_label = track_label
        self.external_url = external_url


class RateLimitError(FlacifyError):
    """Raised when an upstream API rejects a request due to rate limiting (HTTP 429)."""

    def __init__(self, message: str, *, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class SourceUnavailableError(FlacifyError):
    """Raised when a track or stream cannot be found or accessed on a given source."""


class AudioProcessingError(FlacifyError):
    """Raised when FFmpeg probing, conversion, or resampling fails."""


class ConfigurationError(FlacifyError):
    """Raised when required configuration or credentials are missing/invalid."""
