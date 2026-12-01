"""Base protocols for metadata and audio stream providers."""

from __future__ import annotations

from typing import Protocol

from flacify.models import Album, SearchResult, StreamCandidate, Track


class MetadataProvider(Protocol):
    """Protocol for catalog search and album metadata providers."""

    async def search(self, query: str, search_type: str = "album", limit: int = 20) -> SearchResult:
        ...

    async def get_album(self, album_id: str) -> Album:
        ...


class AudioProvider(Protocol):
    """Protocol for providers capable of resolving an unencrypted audio stream."""

    async def resolve_stream(self, track: Track) -> StreamCandidate:
        ...
