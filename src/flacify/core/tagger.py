"""FLAC metadata tagging and cover art embedding using mutagen and Pillow."""

from __future__ import annotations

import io
import logging
from pathlib import Path

import httpx
from mutagen.flac import FLAC, Picture
from PIL import Image

from flacify.models import Track

logger = logging.getLogger(__name__)


class FlacTagger:
    """Embeds Vorbis comments and front-cover artwork into FLAC files."""

    async def fetch_cover_art(
        self, url: str | None, client: httpx.AsyncClient | None = None
    ) -> bytes | None:
        """Download cover art bytes from URL if available."""
        if not url:
            return None
        owns_client = client is None
        http_client = client or httpx.AsyncClient(timeout=15.0, follow_redirects=True)
        try:
            resp = await http_client.get(url)
            if resp.status_code == 200 and resp.content:
                return resp.content
        except Exception as exc:
            logger.warning("Failed to download cover art from %s: %s", url, exc)
        finally:
            if owns_client:
                await http_client.aclose()
        return None

    @staticmethod
    def _normalize_cover_jpeg(cover_bytes: bytes) -> tuple[bytes, int, int]:
        """Validate cover image with Pillow and return JPEG bytes + dimensions."""
        with Image.open(io.BytesIO(cover_bytes)) as img:
            rgb = img.convert("RGB")
            width, height = rgb.size
            buf = io.BytesIO()
            rgb.save(buf, format="JPEG", quality=92)
            return buf.getvalue(), width, height

    def tag_flac(
        self,
        flac_path: Path,
        track: Track,
        cover_bytes: bytes | None = None,
    ) -> None:
        """Write Vorbis comment tags and Front Cover picture block into `flac_path`."""
        audio = FLAC(flac_path)
        audio.clear()

        audio["TITLE"] = track.title
        audio["ARTIST"] = track.artist
        audio["ALBUM"] = track.album
        audio["ALBUMARTIST"] = track.album_artist or track.artist
        if track.year:
            audio["DATE"] = str(track.year)[:4]
        if track.original_date:
            audio["ORIGINALDATE"] = str(track.original_date)
        audio["TRACKNUMBER"] = str(track.track_number)
        if track.total_tracks:
            audio["TRACKTOTAL"] = str(track.total_tracks)
        audio["DISCNUMBER"] = str(track.disc_number)
        if track.total_discs and track.total_discs > 1:
            audio["DISCTOTAL"] = str(track.total_discs)
        if track.isrc:
            audio["ISRC"] = track.isrc
        if track.genres:
            audio["GENRE"] = [g for g in track.genres if g]
        if track.label:
            audio["LABEL"] = track.label
        if track.catalog_number:
            audio["CATALOGNUMBER"] = track.catalog_number
        if track.barcode:
            audio["BARCODE"] = track.barcode
        if track.country:
            audio["RELEASECOUNTRY"] = track.country
        if track.media_format:
            audio["MEDIA"] = track.media_format
        if track.mb_release_id:
            audio["MUSICBRAINZ_ALBUMID"] = track.mb_release_id
        if track.mb_recording_id:
            audio["MUSICBRAINZ_TRACKID"] = track.mb_recording_id
        if track.mb_release_group_id:
            audio["MUSICBRAINZ_RELEASEGROUPID"] = track.mb_release_group_id

        audio.clear_pictures()
        if cover_bytes:
            try:
                jpeg_bytes, width, height = self._normalize_cover_jpeg(cover_bytes)
                pic = Picture()
                pic.type = 3  # Cover (front)
                pic.mime = "image/jpeg"
                pic.desc = "Front Cover"
                pic.width = width
                pic.height = height
                pic.depth = 24
                pic.data = jpeg_bytes
                audio.add_picture(pic)

                cover_file = flac_path.parent / "cover.jpg"
                if not cover_file.exists():
                    cover_file.write_bytes(jpeg_bytes)
            except Exception as exc:
                logger.warning("Could not embed cover art into %s: %s", flac_path, exc)

        audio.save()
