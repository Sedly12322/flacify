"""Multi-format metadata tagging and cover art embedding using mutagen and Pillow."""

from __future__ import annotations

import base64
import io
import logging
from pathlib import Path

import httpx
from mutagen.flac import FLAC, Picture
from mutagen.id3 import APIC, TALB, TCON, TDOR, TDRC, TIT2, TPE1, TPE2, TPOS, TPUB, TRCK, TSRC, TXXX
from mutagen.mp3 import MP3
from mutagen.mp4 import MP4, MP4Cover, MP4FreeForm
from mutagen.oggopus import OggOpus
from mutagen.wave import WAVE
from PIL import Image

from flacify.models import Track

logger = logging.getLogger(__name__)


class FlacTagger:
    """Embeds metadata tags and front-cover artwork into FLAC, MP3, M4A (ALAC/AAC), Opus, and WAV."""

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

    @staticmethod
    def _save_folder_cover(audio_path: Path, jpeg_bytes: bytes) -> None:
        cover_file = audio_path.parent / "cover.jpg"
        if not cover_file.exists():
            cover_file.write_bytes(jpeg_bytes)

    @staticmethod
    def _populate_vorbis_tags(audio: FLAC | OggOpus, track: Track) -> None:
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

    @staticmethod
    def _build_flac_picture(jpeg_bytes: bytes, width: int, height: int) -> Picture:
        pic = Picture()
        pic.type = 3  # Cover (front)
        pic.mime = "image/jpeg"
        pic.desc = "Front Cover"
        pic.width = width
        pic.height = height
        pic.depth = 24
        pic.data = jpeg_bytes
        return pic

    def tag_flac(
        self,
        flac_path: Path,
        track: Track,
        cover_bytes: bytes | None = None,
    ) -> None:
        """Write Vorbis comment tags and Front Cover picture block into `flac_path`."""
        audio = FLAC(flac_path)
        audio.clear()
        self._populate_vorbis_tags(audio, track)

        audio.clear_pictures()
        if cover_bytes:
            try:
                jpeg_bytes, width, height = self._normalize_cover_jpeg(cover_bytes)
                audio.add_picture(self._build_flac_picture(jpeg_bytes, width, height))
                self._save_folder_cover(flac_path, jpeg_bytes)
            except Exception as exc:
                logger.warning("Could not embed cover art into %s: %s", flac_path, exc)

        audio.save()

    def _write_id3_tags(
        self,
        audio: MP3 | WAVE,
        audio_path: Path,
        track: Track,
        cover_bytes: bytes | None = None,
    ) -> None:
        if audio.tags is None:
            audio.add_tags()
        else:
            audio.tags.clear()

        tags = audio.tags
        assert tags is not None
        tags.add(TIT2(encoding=3, text=track.title))
        tags.add(TPE1(encoding=3, text=track.artist))
        tags.add(TALB(encoding=3, text=track.album))
        tags.add(TPE2(encoding=3, text=track.album_artist or track.artist))
        if track.year:
            tags.add(TDRC(encoding=3, text=str(track.year)[:4]))
        if track.original_date:
            tags.add(TDOR(encoding=3, text=str(track.original_date)))

        trck_str = (
            f"{track.track_number}/{track.total_tracks}"
            if track.total_tracks
            else str(track.track_number)
        )
        tags.add(TRCK(encoding=3, text=trck_str))
        tpos_str = (
            f"{track.disc_number}/{track.total_discs}"
            if track.total_discs and track.total_discs > 1
            else str(track.disc_number)
        )
        tags.add(TPOS(encoding=3, text=tpos_str))

        if track.genres:
            tags.add(TCON(encoding=3, text=[g for g in track.genres if g]))
        if track.isrc:
            tags.add(TSRC(encoding=3, text=track.isrc))
        if track.label:
            tags.add(TPUB(encoding=3, text=track.label))

        txxx_fields = [
            ("CATALOGNUMBER", track.catalog_number),
            ("BARCODE", track.barcode),
            ("MusicBrainz Album Release Country", track.country),
            ("TMED", track.media_format),
            ("MusicBrainz Album Id", track.mb_release_id),
            ("MusicBrainz Track Id", track.mb_recording_id),
            ("MusicBrainz Release Group Id", track.mb_release_group_id),
        ]
        for desc, val in txxx_fields:
            if val:
                tags.add(TXXX(encoding=3, desc=desc, text=str(val)))

        if cover_bytes:
            try:
                jpeg_bytes, _, _ = self._normalize_cover_jpeg(cover_bytes)
                tags.add(
                    APIC(
                        encoding=3,
                        mime="image/jpeg",
                        type=3,
                        desc="Front Cover",
                        data=jpeg_bytes,
                    )
                )
                self._save_folder_cover(audio_path, jpeg_bytes)
            except Exception as exc:
                logger.warning("Could not embed cover art into %s: %s", audio_path, exc)

        audio.save()

    def _tag_mp3(
        self, mp3_path: Path, track: Track, cover_bytes: bytes | None = None
    ) -> None:
        self._write_id3_tags(MP3(mp3_path), mp3_path, track, cover_bytes)

    def _tag_wav(
        self, wav_path: Path, track: Track, cover_bytes: bytes | None = None
    ) -> None:
        self._write_id3_tags(WAVE(wav_path), wav_path, track, cover_bytes)

    def _tag_mp4(
        self, m4a_path: Path, track: Track, cover_bytes: bytes | None = None
    ) -> None:
        audio = MP4(m4a_path)
        audio.clear()

        audio["\xa9nam"] = [track.title]
        audio["\xa9ART"] = [track.artist]
        audio["\xa9alb"] = [track.album]
        audio["aART"] = [track.album_artist or track.artist]
        if track.year:
            audio["\xa9day"] = [str(track.year)[:4]]
        audio["trkn"] = [(track.track_number, track.total_tracks or 0)]
        audio["disk"] = [(track.disc_number, track.total_discs or 1)]
        if track.genres:
            audio["\xa9gen"] = [", ".join(g for g in track.genres if g)]

        freeform_fields = [
            ("ISRC", track.isrc),
            ("LABEL", track.label),
            ("CATALOGNUMBER", track.catalog_number),
            ("BARCODE", track.barcode),
            ("ORIGINALDATE", track.original_date),
            ("RELEASECOUNTRY", track.country),
            ("MEDIA", track.media_format),
            ("MusicBrainz Album Id", track.mb_release_id),
            ("MusicBrainz Track Id", track.mb_recording_id),
            ("MusicBrainz Release Group Id", track.mb_release_group_id),
        ]
        for key, val in freeform_fields:
            if val:
                audio[f"----:com.apple.iTunes:{key}"] = [
                    MP4FreeForm(str(val).encode("utf-8"))
                ]

        if cover_bytes:
            try:
                jpeg_bytes, _, _ = self._normalize_cover_jpeg(cover_bytes)
                audio["covr"] = [MP4Cover(jpeg_bytes, imageformat=MP4Cover.FORMAT_JPEG)]
                self._save_folder_cover(m4a_path, jpeg_bytes)
            except Exception as exc:
                logger.warning("Could not embed cover art into %s: %s", m4a_path, exc)

        audio.save()

    def _tag_opus(
        self, opus_path: Path, track: Track, cover_bytes: bytes | None = None
    ) -> None:
        audio = OggOpus(opus_path)
        audio.clear()
        self._populate_vorbis_tags(audio, track)

        if cover_bytes:
            try:
                jpeg_bytes, width, height = self._normalize_cover_jpeg(cover_bytes)
                pic = self._build_flac_picture(jpeg_bytes, width, height)
                b64 = base64.b64encode(pic.write()).decode("ascii")
                audio["METADATA_BLOCK_PICTURE"] = [b64]
                self._save_folder_cover(opus_path, jpeg_bytes)
            except Exception as exc:
                logger.warning("Could not embed cover art into %s: %s", opus_path, exc)

        audio.save()

    def tag_audio(
        self,
        audio_path: Path,
        track: Track,
        cover_bytes: bytes | None = None,
    ) -> None:
        """Tag any supported output format (`flac`, `mp3`, `m4a`, `opus`, `wav`)."""
        ext = audio_path.suffix.lower()
        if ext == ".flac":
            self.tag_flac(audio_path, track, cover_bytes)
        elif ext == ".mp3":
            self._tag_mp3(audio_path, track, cover_bytes)
        elif ext == ".m4a":
            self._tag_mp4(audio_path, track, cover_bytes)
        elif ext == ".opus":
            self._tag_opus(audio_path, track, cover_bytes)
        elif ext == ".wav":
            self._tag_wav(audio_path, track, cover_bytes)
        else:
            logger.warning("Skipping metadata tagging for unsupported extension: %s", audio_path)
