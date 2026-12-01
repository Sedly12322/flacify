"""MusicBrainz + Cover Art Archive public metadata provider (no API key required)."""

from __future__ import annotations

import logging
import re
from typing import Any

import httpx

from flacify.core.rate_limit import AsyncRateLimiter, retry_with_backoff
from flacify.exceptions import RateLimitError, SourceUnavailableError
from flacify.models import Album, Artist, SearchResult, SourceType, Track

logger = logging.getLogger(__name__)

MB_API_BASE = "https://musicbrainz.org/ws/2"
CAA_BASE = "https://coverartarchive.org/release"
CAA_RG_BASE = "https://coverartarchive.org/release-group"

_LUCENE_SPECIAL_RE = re.compile(r'([+\-&|!(){}\[\]^"~*?:\\/])')


def _escape_lucene(text: str) -> str:
    """Escape Lucene special characters so punctuation in artist/album names searches cleanly."""
    cleaned = " ".join((text or "").split())
    return _LUCENE_SPECIAL_RE.sub(r"\\\1", cleaned)


def _format_artist_credit(credits: list[Any] | None) -> str:
    if not credits:
        return "Unknown Artist"
    parts: list[str] = []
    for entry in credits:
        if isinstance(entry, dict):
            name = entry.get("name") or (entry.get("artist") or {}).get("name") or ""
            joinphrase = entry.get("joinphrase") or ""
            parts.append(f"{name}{joinphrase}")
        elif isinstance(entry, str):
            parts.append(entry)
    joined = "".join(parts).strip()
    return joined or "Unknown Artist"


def _extract_genres(raw: dict[str, Any], rg: dict[str, Any] | None = None, *, max_items: int = 6) -> list[str]:
    """Collect and rank genres/tags from release and release-group by vote count."""
    candidates: list[tuple[int, str]] = []
    for container in (raw, rg or {}):
        for g in container.get("genres") or []:
            if isinstance(g, dict) and g.get("name"):
                candidates.append((int(g.get("count") or 1), str(g["name"]).strip()))
        for t in container.get("tags") or []:
            if isinstance(t, dict) and t.get("name"):
                candidates.append((int(t.get("count") or 0), str(t["name"]).strip()))

    candidates.sort(key=lambda item: item[0], reverse=True)
    seen: set[str] = set()
    out: list[str] = []
    for _, name in candidates:
        low = name.lower()
        if not name or low in seen:
            continue
        seen.add(low)
        out.append(name.title() if name.islower() else name)
        if len(out) >= max_items:
            break
    return out


def _extract_label_info(label_info: list[Any] | None) -> tuple[str | None, str | None]:
    """Return `(label_name, catalog_number)` from MusicBrainz `label-info` list."""
    if not label_info:
        return None, None
    label_name: str | None = None
    catalog_no: str | None = None
    for entry in label_info:
        if not isinstance(entry, dict):
            continue
        if not label_name:
            lbl = entry.get("label") or {}
            if isinstance(lbl, dict) and lbl.get("name"):
                label_name = str(lbl["name"]).strip()
        if not catalog_no and entry.get("catalog-number"):
            catalog_no = str(entry["catalog-number"]).strip()
        if label_name and catalog_no:
            break
    return label_name, catalog_no


def _extract_media_format(media: list[Any] | None) -> str | None:
    if not media:
        return None
    formats: list[str] = []
    for m in media:
        if isinstance(m, dict) and m.get("format"):
            fmt = str(m["format"]).strip()
            if fmt and fmt not in formats:
                formats.append(fmt)
    return ", ".join(formats) if formats else None


class MusicBrainzProvider:
    """Public MusicBrainz API v2 client with full release metadata, Cover Art Archive covers, and ISRCs."""

    def __init__(
        self,
        *,
        http_client: httpx.AsyncClient | None = None,
        rate_limiter: AsyncRateLimiter | None = None,
    ) -> None:
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(
            timeout=20.0,
            follow_redirects=True,
            headers={
                "User-Agent": "Flacify/1.0.0 (https://github.com/Sedly12322/flacify)",
                "Accept": "application/json",
            },
        )
        # Strict <=1 req/sec pacing (capacity=1 avoids initial burst 503s)
        self._limiter = rate_limiter or AsyncRateLimiter(rate_per_sec=0.85, capacity=1)

    async def close(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def _api_get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        merged = dict(params or {})
        merged["fmt"] = "json"

        async def _do_get() -> dict[str, Any]:
            await self._limiter.acquire()
            resp = await self._client.get(f"{MB_API_BASE}{path}", params=merged)
            if resp.status_code in {429, 503}:
                retry_after = float(resp.headers.get("Retry-After", "2"))
                raise RateLimitError("MusicBrainz rate limited", retry_after=retry_after)
            if resp.status_code >= 400:
                raise SourceUnavailableError(f"MusicBrainz API error {resp.status_code}")
            return resp.json()

        return await retry_with_backoff(_do_get, max_retries=3)

    @staticmethod
    def _parse_release(raw: dict[str, Any]) -> Album:
        mbid = str(raw.get("id") or "")
        rg = raw.get("release-group") if isinstance(raw.get("release-group"), dict) else {}
        rg_id = str(rg.get("id") or "") or None
        release_type = str(rg.get("primary-type") or "").strip() or None

        date_str = str(raw.get("date") or "")
        if not date_str:
            for ev in raw.get("release-events") or []:
                if isinstance(ev, dict) and ev.get("date"):
                    date_str = str(ev["date"])
                    break
        original_date = str(rg.get("first-release-date") or "") or None
        year = (
            date_str[:4]
            if len(date_str) >= 4
            else (original_date[:4] if original_date and len(original_date) >= 4 else None)
        )

        media = raw.get("media") or []
        total_discs = max(1, len(media)) if media else 1
        total_tracks = int(raw.get("track-count") or 0)
        if not total_tracks and media:
            total_tracks = sum(
                int(m.get("track-count") or len(m.get("tracks") or []))
                for m in media
                if isinstance(m, dict)
            )

        genres = _extract_genres(raw, rg)
        label, catalog_no = _extract_label_info(raw.get("label-info"))
        media_fmt = _extract_media_format(media)
        barcode = str(raw.get("barcode") or "").strip() or None
        country = str(raw.get("country") or "").strip() or None
        status = str(raw.get("status") or "").strip() or None
        disambig = str(raw.get("disambiguation") or "").strip() or None

        caa = raw.get("cover-art-archive") if isinstance(raw.get("cover-art-archive"), dict) else {}
        has_release_front = caa.get("front")
        release_cover = f"{CAA_BASE}/{mbid}/front-500" if mbid else None
        rg_cover = f"{CAA_RG_BASE}/{rg_id}/front-500" if rg_id else None

        if has_release_front is False and rg_cover:
            cover_url = rg_cover
            cover_fallback = release_cover
        else:
            cover_url = release_cover or rg_cover
            cover_fallback = rg_cover if cover_url == release_cover else None

        return Album(
            id=mbid,
            title=str(raw.get("title") or "Unknown Album"),
            artist=_format_artist_credit(raw.get("artist-credit")),
            release_date=date_str or None,
            original_date=original_date,
            year=year,
            total_tracks=total_tracks,
            total_discs=total_discs,
            genres=genres,
            label=label,
            catalog_number=catalog_no,
            barcode=barcode,
            country=country,
            media_format=media_fmt,
            release_type=release_type,
            status=status,
            disambiguation=disambig,
            mb_release_id=mbid or None,
            mb_release_group_id=rg_id,
            cover_url=cover_url,
            cover_fallback_url=cover_fallback,
            source=SourceType.MUSICBRAINZ,
            external_url=f"https://musicbrainz.org/release/{mbid}" if mbid else None,
        )

    @staticmethod
    def _parse_release_group(raw: dict[str, Any], default_artist: str = "Unknown Artist") -> Album:
        rg_id = str(raw.get("id") or "")
        first_date = str(raw.get("first-release-date") or "") or None
        year = first_date[:4] if first_date and len(first_date) >= 4 else None
        artist = _format_artist_credit(raw.get("artist-credit"))
        if artist == "Unknown Artist":
            artist = default_artist
        release_type = str(raw.get("primary-type") or "").strip() or None
        genres = _extract_genres(raw)
        disambig = str(raw.get("disambiguation") or "").strip() or None
        cover = f"{CAA_RG_BASE}/{rg_id}/front-500" if rg_id else None
        return Album(
            id=f"rg:{rg_id}",
            title=str(raw.get("title") or "Unknown Album"),
            artist=artist,
            release_date=first_date,
            original_date=first_date,
            year=year,
            total_tracks=0,
            genres=genres,
            release_type=release_type,
            disambiguation=disambig,
            mb_release_group_id=rg_id or None,
            cover_url=cover,
            source=SourceType.MUSICBRAINZ,
            external_url=f"https://musicbrainz.org/release-group/{rg_id}" if rg_id else None,
        )

    @staticmethod
    def _deduplicate_releases(releases: list[dict[str, Any]]) -> list[Album]:
        """Group duplicate reissues by `release-group.id`, picking the best edition."""
        best_by_rg: dict[str, tuple[tuple[int, int, int, int], Album]] = {}
        order: list[str] = []

        for raw in releases:
            if not raw.get("id"):
                continue
            alb = MusicBrainzProvider._parse_release(raw)
            rg_key = alb.mb_release_group_id or alb.id
            is_official = 1 if (alb.status or "").lower() == "official" else 0
            has_date = 1 if alb.release_date else 0
            has_label = 1 if alb.label else 0
            rank = (is_official, has_date, has_label, alb.total_tracks)

            if rg_key not in best_by_rg:
                best_by_rg[rg_key] = (rank, alb)
                order.append(rg_key)
            else:
                prev_rank, prev_alb = best_by_rg[rg_key]
                if rank > prev_rank:
                    # Keep genres if previous had them
                    if not alb.genres and prev_alb.genres:
                        alb.genres = list(prev_alb.genres)
                    best_by_rg[rg_key] = (rank, alb)
                elif not prev_alb.genres and alb.genres:
                    prev_alb.genres = list(alb.genres)

        return [best_by_rg[k][1] for k in order]

    async def search(
        self, query: str, search_type: str = "album", limit: int = 50
    ) -> SearchResult:
        """Search MusicBrainz for releases, recordings, or full artist discographies."""
        clean_limit = min(100, max(1, limit))
        result = SearchResult(
            query=query, search_type=search_type, source=SourceType.MUSICBRAINZ
        )

        if search_type == "album":
            if any(tok in query for tok in (":", " AND ", " OR ")):
                mb_query = query
            else:
                escaped = _escape_lucene(query)
                mb_query = f"artist:({escaped}) OR release:({escaped})"
            data = await self._api_get(
                "/release",
                params={"query": mb_query, "limit": min(100, max(clean_limit * 2, 50))},
            )
            deduped = self._deduplicate_releases(data.get("releases") or [])
            result.albums = deduped[:clean_limit]

        elif search_type == "track":
            escaped = _escape_lucene(query)
            mb_query = query if ":" in query else f"recording:({escaped}) OR artist:({escaped})"
            data = await self._api_get(
                "/recording", params={"query": mb_query, "limit": min(50, clean_limit)}
            )
            tracks: list[Track] = []
            for idx, rec in enumerate(data.get("recordings") or [], start=1):
                rid = str(rec.get("id") or "")
                releases = rec.get("releases") or []
                first_rel = releases[0] if releases else {}
                rel_id = str(first_rel.get("id") or "")
                rel_date = str(first_rel.get("date") or rec.get("first-release-date") or "")
                year = rel_date[:4] if len(rel_date) >= 4 else None
                artist = _format_artist_credit(rec.get("artist-credit"))
                dur_ms = int(rec.get("length") or 0)
                isrcs = rec.get("isrcs") or []
                rec_genres = _extract_genres(rec)
                tracks.append(
                    Track(
                        id=rid or f"mb-{idx}",
                        title=str(rec.get("title") or "Unknown Track"),
                        artist=artist,
                        album=str(first_rel.get("title") or "Unknown Album"),
                        album_artist=artist,
                        year=year,
                        original_date=str(rec.get("first-release-date") or "") or None,
                        track_number=idx,
                        duration_s=max(0, int(round(dur_ms / 1000))),
                        isrc=str(isrcs[0]) if isrcs else None,
                        genres=rec_genres,
                        mb_recording_id=rid or None,
                        mb_release_id=rel_id or None,
                        cover_url=f"{CAA_BASE}/{rel_id}/front-500" if rel_id else None,
                        source=SourceType.MUSICBRAINZ,
                        external_url=f"https://musicbrainz.org/recording/{rid}" if rid else None,
                    )
                )
            result.tracks = tracks

        elif search_type == "artist":
            data = await self._api_get("/artist", params={"query": query, "limit": min(25, clean_limit)})
            result.artists = [
                Artist(
                    id=str(a["id"]),
                    name=str(a.get("name") or "Unknown Artist"),
                    genres=[t["name"] for t in (a.get("tags") or [])[:5] if t.get("name")],
                    source=SourceType.MUSICBRAINZ,
                    external_url=f"https://musicbrainz.org/artist/{a['id']}",
                )
                for a in (data.get("artists") or [])
                if a.get("id")
            ]
            if result.artists:
                top_artist = result.artists[0]
                try:
                    rg_data = await self._api_get(
                        "/release-group",
                        params={
                            "artist": top_artist.id,
                            "limit": 100,
                            "inc": "genres+tags",
                        },
                    )
                    rgs = [
                        self._parse_release_group(rg, default_artist=top_artist.name)
                        for rg in (rg_data.get("release-groups") or [])
                        if rg.get("id")
                    ]
                    type_rank = {"Album": 3, "EP": 2, "Single": 1}
                    rgs.sort(
                        key=lambda a: (
                            type_rank.get(a.release_type or "", 0),
                            a.resolved_year or "",
                        ),
                        reverse=True,
                    )
                    result.albums = rgs[:clean_limit]
                except Exception as exc:
                    logger.debug("MusicBrainz artist release-groups lookup failed: %s", exc)
        return result

    async def get_album(self, album_id: str) -> Album:
        """Fetch full release metadata and tracklist (discs, genres, label, ISRCs) from MusicBrainz."""
        if album_id.startswith("rg:"):
            rg_id = album_id[3:]
            browse_data = await self._api_get(
                "/release",
                params={
                    "release-group": rg_id,
                    "inc": "recordings+artist-credits+isrcs+labels+release-groups+genres+tags+media",
                    "limit": 25,
                },
            )
            candidates = browse_data.get("releases") or []
            if not candidates:
                raise SourceUnavailableError(f"Release-group {rg_id} nemá na MusicBrainz žádná vydání.")

            def _rel_score(r: dict[str, Any]) -> tuple[int, int, int, int]:
                official = 1 if str(r.get("status") or "").lower() == "official" else 0
                has_front = 1 if (r.get("cover-art-archive") or {}).get("front") else 0
                t_cnt = sum(len(m.get("tracks") or []) for m in (r.get("media") or []))
                has_label = 1 if r.get("label-info") else 0
                return (official, t_cnt, has_front, has_label)

            raw = max(candidates, key=_rel_score)
        else:
            raw = await self._api_get(
                f"/release/{album_id}",
                params={
                    "inc": "recordings+artist-credits+isrcs+labels+release-groups+genres+tags+media"
                },
            )

        album = self._parse_release(raw)
        tracks: list[Track] = []
        media_list = raw.get("media") or []
        total_discs = max(1, len(media_list))

        for disc_idx, medium in enumerate(media_list, start=1):
            disc_no = int(medium.get("position") or disc_idx)
            medium_fmt = str(medium.get("format") or "").strip() or album.media_format
            for pos_idx, t_raw in enumerate(medium.get("tracks") or [], start=1):
                rec = t_raw.get("recording") or {}
                artist = _format_artist_credit(
                    t_raw.get("artist-credit") or rec.get("artist-credit")
                )
                if artist == "Unknown Artist":
                    artist = album.artist
                dur_ms = int(t_raw.get("length") or rec.get("length") or 0)
                isrcs = rec.get("isrcs") or []
                t_pos = int(t_raw.get("position") or pos_idx)
                rec_id = str(rec.get("id") or "") or None
                rec_genres = _extract_genres(rec) or list(album.genres)

                tracks.append(
                    Track(
                        id=rec_id or str(t_raw.get("id") or f"{album.id}-{disc_no}-{t_pos}"),
                        title=str(t_raw.get("title") or rec.get("title") or "Unknown Track"),
                        artist=artist,
                        album=album.title,
                        album_artist=album.artist,
                        year=album.resolved_year,
                        original_date=album.original_date,
                        track_number=t_pos,
                        disc_number=disc_no,
                        total_discs=total_discs,
                        duration_s=max(0, int(round(dur_ms / 1000))),
                        isrc=str(isrcs[0]) if isrcs else None,
                        genres=rec_genres,
                        label=album.label,
                        catalog_number=album.catalog_number,
                        barcode=album.barcode,
                        country=album.country,
                        media_format=medium_fmt,
                        mb_recording_id=rec_id,
                        mb_release_id=album.mb_release_id,
                        mb_release_group_id=album.mb_release_group_id,
                        cover_url=album.cover_url,
                        source=SourceType.MUSICBRAINZ,
                        external_url=album.external_url,
                    )
                )

        total = len(tracks) or album.total_tracks
        for t in tracks:
            t.total_tracks = total
        album.tracks = tracks
        album.total_tracks = total
        album.total_discs = total_discs
        return album
