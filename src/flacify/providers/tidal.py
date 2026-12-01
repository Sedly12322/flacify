"""Tidal OpenAPI v2 provider with strict DRM compliance."""

from __future__ import annotations

import base64
import logging
import time
from typing import Any
from urllib.parse import quote

import httpx

from flacify.core.rate_limit import AsyncRateLimiter, retry_with_backoff
from flacify.exceptions import DRMProtectedError, RateLimitError, SourceUnavailableError
from flacify.models import SourceType, StreamCandidate, Track

logger = logging.getLogger(__name__)

TIDAL_AUTH_URL = "https://auth.tidal.com/v1/oauth2/token"
TIDAL_API_BASE = "https://openapi.tidal.com/v2"


class TidalProvider:
    """Official Tidal OpenAPI v2 client.

    Resolves track metadata / official links and optionally fetches streams from a
    user-configured DRM-free endpoint (`TIDAL_CUSTOM_FLAC_URL`). Commercial encrypted
    Tidal Master/MQA/FLAC streams are blocked via `DRMProtectedError`.
    """

    def __init__(
        self,
        *,
        client_id: str = "",
        client_secret: str = "",
        access_token: str = "",
        custom_flac_url: str = "",
        http_client: httpx.AsyncClient | None = None,
        rate_limiter: AsyncRateLimiter | None = None,
    ) -> None:
        self.client_id = client_id.strip()
        self.client_secret = client_secret.strip()
        self._access_token = access_token.strip() or None
        self._token_expires_at: float = float("inf") if self._access_token else 0.0
        self.custom_flac_url = custom_flac_url.strip()
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(timeout=20.0)
        self._limiter = rate_limiter or AsyncRateLimiter(rate_per_sec=4.0, capacity=5)

    @property
    def is_configured(self) -> bool:
        return bool(
            self._access_token
            or (self.client_id and self.client_secret)
            or self.custom_flac_url
        )

    async def close(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def _ensure_token(self) -> str | None:
        if self._access_token and time.monotonic() < self._token_expires_at - 30:
            return self._access_token
        if not (self.client_id and self.client_secret):
            return None

        auth_b64 = base64.b64encode(
            f"{self.client_id}:{self.client_secret}".encode("utf-8")
        ).decode("ascii")

        async def _req() -> httpx.Response:
            await self._limiter.acquire()
            resp = await self._client.post(
                TIDAL_AUTH_URL,
                headers={"Authorization": f"Basic {auth_b64}"},
                data={"grant_type": "client_credentials"},
            )
            if resp.status_code == 429:
                raise RateLimitError(
                    "Tidal auth rate limited",
                    retry_after=float(resp.headers.get("Retry-After", "2")),
                )
            return resp

        resp = await retry_with_backoff(_req, max_retries=3)
        if resp.status_code >= 400:
            raise SourceUnavailableError(f"Tidal auth failed ({resp.status_code})")
        payload = resp.json()
        self._access_token = payload["access_token"]
        self._token_expires_at = time.monotonic() + int(payload.get("expires_in", 3600))
        return self._access_token

    async def find_track_match(self, track: Track) -> dict[str, Any] | None:
        """Query Tidal OpenAPI v2 for track metadata/link when credentials are configured."""
        token = await self._ensure_token()
        if not token:
            return None

        async def _search() -> dict[str, Any] | None:
            await self._limiter.acquire()
            params: dict[str, Any] = {"countryCode": "US"}
            if track.isrc:
                url = f"{TIDAL_API_BASE}/tracks"
                params["filter[isrc]"] = track.isrc
            else:
                url = f"{TIDAL_API_BASE}/searchResults/{quote(track.display_label)}/relationships/tracks"
            resp = await self._client.get(
                url,
                params=params,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/vnd.api+json",
                },
            )
            if resp.status_code == 429:
                raise RateLimitError(
                    "Tidal API rate limit exceeded",
                    retry_after=float(resp.headers.get("Retry-After", "2")),
                )
            if resp.status_code >= 400:
                return None
            data = resp.json().get("data") or []
            return data[0] if isinstance(data, list) and data else None

        return await retry_with_backoff(_search, max_retries=2)

    async def resolve_stream(
        self, track: Track, *, quality: str = "flac_16_441"
    ) -> StreamCandidate:
        """Resolve an unencrypted stream or raise `DRMProtectedError` for commercial DRM tracks."""
        matched = await self.find_track_match(track)
        external_url = track.tidal_url
        track_tidal_id = track.id
        if matched and matched.get("id"):
            track_tidal_id = str(matched["id"])
            external_url = f"https://tidal.com/browse/track/{track_tidal_id}"
            track.tidal_url = external_url
        elif not external_url:
            external_url = f"https://tidal.com/search?q={quote(track.display_label)}"

        if self.custom_flac_url:
            url = self.custom_flac_url.format(
                id=track_tidal_id,
                isrc=track.isrc or "",
                artist=quote(track.artist),
                title=quote(track.title),
                quality=quote(quality),
            )
            return StreamCandidate(
                provider=SourceType.TIDAL,
                url=url,
                is_drm=False,
                quality_label="Tidal FLAC (custom DRM-free)",
                is_lossless=True,
                external_url=external_url,
                extension="flac",
            )

        if not self.is_configured and matched is None:
            raise SourceUnavailableError(
                f"Tidal API není nakonfigurováno pro '{track.display_label}'."
            )

        raise DRMProtectedError(
            f"Tidal Master/MQA/FLAC stream pro '{track.display_label}' je chráněn DRM a je politikou blokován.",
            provider="tidal",
            track_label=track.display_label,
            external_url=external_url,
        )
