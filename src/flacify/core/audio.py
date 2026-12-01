"""FFmpeg / FFprobe audio inspection and multi-quality conversion."""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
from dataclasses import dataclass
from pathlib import Path

from flacify.exceptions import AudioProcessingError
from flacify.models import AudioQuality, AudioSpecs

logger = logging.getLogger(__name__)

LOSSLESS_SOURCE_CODECS = {"flac", "alac", "wav", "wavpack", "ape", "tta"}


@dataclass(frozen=True)
class QualityProfile:
    """Definition of an output audio quality profile."""

    id: AudioQuality
    label: str
    short_label: str
    extension: str
    codec: str
    is_lossless: bool
    max_sample_rate: int | None = None
    max_bit_depth: int | None = None
    force_sample_rate: int | None = None
    force_bit_depth: int | None = None
    bitrate_kbps: int | None = None


QUALITY_PROFILES: dict[AudioQuality, QualityProfile] = {
    AudioQuality.FLAC_BEST: QualityProfile(
        id=AudioQuality.FLAC_BEST,
        label="FLAC Hi-Res — nejvyšší možná (až 24-bit/192 kHz, bez převzorkování)",
        short_label="FLAC Best",
        extension="flac",
        codec="flac",
        is_lossless=True,
        max_sample_rate=192000,
        max_bit_depth=24,
    ),
    AudioQuality.FLAC_24_96: QualityProfile(
        id=AudioQuality.FLAC_24_96,
        label="FLAC Hi-Res (max 24-bit / 96 kHz)",
        short_label="FLAC 24/96",
        extension="flac",
        codec="flac",
        is_lossless=True,
        max_sample_rate=96000,
        max_bit_depth=24,
    ),
    AudioQuality.FLAC_24_48: QualityProfile(
        id=AudioQuality.FLAC_24_48,
        label="FLAC Studio (max 24-bit / 48 kHz)",
        short_label="FLAC 24/48",
        extension="flac",
        codec="flac",
        is_lossless=True,
        max_sample_rate=48000,
        max_bit_depth=24,
    ),
    AudioQuality.FLAC_16_441: QualityProfile(
        id=AudioQuality.FLAC_16_441,
        label="FLAC CD kvalita (16-bit / 44.1 kHz)",
        short_label="FLAC 16/44.1",
        extension="flac",
        codec="flac",
        is_lossless=True,
        max_sample_rate=44100,
        max_bit_depth=16,
        force_sample_rate=44100,
        force_bit_depth=16,
    ),
    AudioQuality.ALAC: QualityProfile(
        id=AudioQuality.ALAC,
        label="ALAC Apple Lossless (.m4a, až 24-bit/96 kHz)",
        short_label="ALAC (.m4a)",
        extension="m4a",
        codec="alac",
        is_lossless=True,
        max_sample_rate=96000,
        max_bit_depth=24,
    ),
    AudioQuality.WAV: QualityProfile(
        id=AudioQuality.WAV,
        label="WAV nekomprimované PCM (.wav, až 24-bit/96 kHz)",
        short_label="WAV PCM",
        extension="wav",
        codec="pcm_s16le",
        is_lossless=True,
        max_sample_rate=96000,
        max_bit_depth=24,
    ),
    AudioQuality.MP3_320: QualityProfile(
        id=AudioQuality.MP3_320,
        label="MP3 320 kbps CBR (.mp3)",
        short_label="MP3 320 kbps",
        extension="mp3",
        codec="mp3",
        is_lossless=False,
        max_sample_rate=48000,
        bitrate_kbps=320,
    ),
    AudioQuality.MP3_192: QualityProfile(
        id=AudioQuality.MP3_192,
        label="MP3 192 kbps CBR (.mp3)",
        short_label="MP3 192 kbps",
        extension="mp3",
        codec="mp3",
        is_lossless=False,
        max_sample_rate=48000,
        bitrate_kbps=192,
    ),
    AudioQuality.OPUS_256: QualityProfile(
        id=AudioQuality.OPUS_256,
        label="Opus 256 kbps (.opus)",
        short_label="Opus 256 kbps",
        extension="opus",
        codec="opus",
        is_lossless=False,
        max_sample_rate=48000,
        force_sample_rate=48000,
        bitrate_kbps=256,
    ),
    AudioQuality.AAC_256: QualityProfile(
        id=AudioQuality.AAC_256,
        label="AAC 256 kbps (.m4a)",
        short_label="AAC 256 kbps",
        extension="m4a",
        codec="aac",
        is_lossless=False,
        max_sample_rate=48000,
        bitrate_kbps=256,
    ),
}

_PROFILE_ORDER = [
    AudioQuality.FLAC_BEST,
    AudioQuality.FLAC_24_96,
    AudioQuality.FLAC_24_48,
    AudioQuality.FLAC_16_441,
    AudioQuality.ALAC,
    AudioQuality.WAV,
    AudioQuality.MP3_320,
    AudioQuality.MP3_192,
    AudioQuality.OPUS_256,
    AudioQuality.AAC_256,
]

QUALITY_SELECT_OPTIONS: list[tuple[str, str]] = [
    (QUALITY_PROFILES[q].label, q.value) for q in _PROFILE_ORDER
]

QUALITY_COMPACT_OPTIONS: list[tuple[str, str]] = [
    (QUALITY_PROFILES[q].short_label, q.value) for q in _PROFILE_ORDER
]


def get_quality_profile(quality: str | AudioQuality | None) -> QualityProfile:
    """Resolve `AudioQuality` enum or string to a `QualityProfile`, defaulting to FLAC 16/44.1."""
    if quality is None:
        return QUALITY_PROFILES[AudioQuality.FLAC_16_441]
    if isinstance(quality, AudioQuality):
        return QUALITY_PROFILES[quality]
    try:
        enum_val = AudioQuality(str(quality).strip().lower())
        return QUALITY_PROFILES[enum_val]
    except ValueError:
        return QUALITY_PROFILES[AudioQuality.FLAC_16_441]


def _infer_bit_depth(stream: dict) -> int | None:
    for key in ("bits_per_raw_sample", "bits_per_sample"):
        val = stream.get(key)
        if val is not None and str(val).isdigit() and int(val) > 0:
            return int(val)
    sample_fmt = str(stream.get("sample_fmt") or "").lower()
    if "16" in sample_fmt:
        return 16
    if "24" in sample_fmt:
        return 24
    if "32" in sample_fmt or "flt" in sample_fmt:
        return 32
    return None


def _is_lossless_codec(codec: str) -> bool:
    c = (codec or "").lower()
    return c in LOSSLESS_SOURCE_CODECS or c.startswith("pcm_")


def _cap_lossy_sample_rate(src_rate: int, max_rate: int = 48000) -> int:
    rate = src_rate or 44100
    if rate <= max_rate:
        return rate
    if rate % 44100 == 0 and 44100 <= max_rate:
        return 44100
    return max_rate


class AudioProcessor:
    """Wraps `ffprobe` and `ffmpeg` to inspect and transcode audio into the chosen quality profile."""

    def __init__(self, ffmpeg_bin: str = "ffmpeg", ffprobe_bin: str = "ffprobe") -> None:
        self.ffmpeg_bin = ffmpeg_bin
        self.ffprobe_bin = ffprobe_bin

    async def probe(self, path: Path) -> AudioSpecs:
        """Inspect audio stream specifications with ffprobe."""
        if not path.exists():
            raise AudioProcessingError(f"Audio file not found for probing: {path}")

        proc = await asyncio.create_subprocess_exec(
            self.ffprobe_bin,
            "-v",
            "quiet",
            "-print_format",
            "json",
            "-show_streams",
            "-show_format",
            str(path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await proc.communicate()
        if proc.returncode != 0:
            err_msg = stderr.decode("utf-8", errors="replace").strip()
            raise AudioProcessingError(f"ffprobe failed for {path}: {err_msg}")

        try:
            payload = json.loads(stdout.decode("utf-8"))
        except json.JSONDecodeError as exc:
            raise AudioProcessingError(f"Invalid ffprobe JSON output: {exc}") from exc

        audio_streams = [
            s for s in (payload.get("streams") or []) if s.get("codec_type") == "audio"
        ]
        if not audio_streams:
            raise AudioProcessingError(f"No audio stream found in {path}")

        stream = audio_streams[0]
        fmt = payload.get("format") or {}
        duration_raw = stream.get("duration") or fmt.get("duration") or 0.0
        bitrate_raw = stream.get("bit_rate") or fmt.get("bit_rate")

        return AudioSpecs(
            codec=str(stream.get("codec_name") or "unknown").lower(),
            sample_rate=int(stream.get("sample_rate") or 0),
            bit_depth=_infer_bit_depth(stream),
            channels=int(stream.get("channels") or 2),
            duration_s=float(duration_raw),
            bitrate=int(bitrate_raw) if bitrate_raw and str(bitrate_raw).isdigit() else None,
        )

    async def convert_to_quality(
        self,
        input_path: Path,
        output_path: Path,
        quality: str | AudioQuality = AudioQuality.FLAC_16_441,
    ) -> AudioSpecs:
        """Convert or passthrough audio into the requested `QualityProfile`."""
        profile = get_quality_profile(quality)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        specs = await self.probe(input_path)

        src_sr = specs.sample_rate or 44100
        src_bd = specs.bit_depth or 16
        src_lossless = _is_lossless_codec(specs.codec)

        # Standard 16-bit / 44.1 kHz FLAC
        if profile.id == AudioQuality.FLAC_16_441:
            if specs.is_standard_flac:
                if input_path.resolve() != output_path.resolve():
                    shutil.copy2(input_path, output_path)
                return await self.probe(output_path)
            encoder_args = [
                "-c:a",
                "flac",
                "-compression_level",
                "8",
                "-sample_fmt",
                "s16",
                "-ar",
                "44100",
            ]
            verified = await self._run_ffmpeg(input_path, output_path, profile, specs, encoder_args)
            if not verified.is_standard_flac:
                raise AudioProcessingError(
                    f"Output FLAC failed 16-bit/44.1kHz verification: {verified}"
                )
            return verified

        # Hi-Res / Studio FLAC (never fake-upsample!)
        if profile.id in {
            AudioQuality.FLAC_BEST,
            AudioQuality.FLAC_24_96,
            AudioQuality.FLAC_24_48,
        }:
            max_sr = profile.max_sample_rate or 192000
            max_bd = profile.max_bit_depth or 24
            target_sr = (
                min(src_sr, max_sr) if src_lossless else min(src_sr, 48000, max_sr)
            )
            target_bd = 24 if (src_lossless and src_bd >= 24 and max_bd >= 24) else 16

            if specs.codec == "flac" and src_sr == target_sr and src_bd == target_bd:
                if input_path.resolve() != output_path.resolve():
                    shutil.copy2(input_path, output_path)
                return await self.probe(output_path)

            if target_bd == 24:
                bd_args = ["-sample_fmt", "s32", "-bits_per_raw_sample", "24"]
            else:
                bd_args = ["-sample_fmt", "s16"]
            encoder_args = [
                "-c:a",
                "flac",
                "-compression_level",
                "8",
                *bd_args,
                "-ar",
                str(target_sr),
            ]
            return await self._run_ffmpeg(input_path, output_path, profile, specs, encoder_args)

        # Apple Lossless ALAC (.m4a)
        if profile.id == AudioQuality.ALAC:
            max_sr = profile.max_sample_rate or 96000
            max_bd = profile.max_bit_depth or 24
            target_sr = (
                min(src_sr, max_sr) if src_lossless else min(src_sr, 48000, max_sr)
            )
            target_bd = 24 if (src_lossless and src_bd >= 24 and max_bd >= 24) else 16

            if specs.codec == "alac" and src_sr == target_sr and src_bd == target_bd:
                if input_path.resolve() != output_path.resolve():
                    shutil.copy2(input_path, output_path)
                return await self.probe(output_path)

            encoder_args = [
                "-c:a",
                "alac",
                "-sample_fmt",
                "s32p" if target_bd == 24 else "s16p",
                "-ar",
                str(target_sr),
                "-movflags",
                "+faststart",
            ]
            return await self._run_ffmpeg(input_path, output_path, profile, specs, encoder_args)

        # Uncompressed WAV PCM
        if profile.id == AudioQuality.WAV:
            max_sr = profile.max_sample_rate or 96000
            max_bd = profile.max_bit_depth or 24
            target_sr = (
                min(src_sr, max_sr) if src_lossless else min(src_sr, 48000, max_sr)
            )
            target_bd = 24 if (src_lossless and src_bd >= 24 and max_bd >= 24) else 16
            pcm_codec = "pcm_s24le" if target_bd == 24 else "pcm_s16le"
            encoder_args = ["-c:a", pcm_codec, "-ar", str(target_sr)]
            return await self._run_ffmpeg(input_path, output_path, profile, specs, encoder_args)

        # MP3 CBR (320 or 192 kbps)
        if profile.id in {AudioQuality.MP3_320, AudioQuality.MP3_192}:
            target_sr = _cap_lossy_sample_rate(src_sr, 48000)
            encoder_args = [
                "-c:a",
                "libmp3lame",
                "-b:a",
                f"{profile.bitrate_kbps or 320}k",
                "-ar",
                str(target_sr),
            ]
            return await self._run_ffmpeg(input_path, output_path, profile, specs, encoder_args)

        # Opus 256 kbps
        if profile.id == AudioQuality.OPUS_256:
            encoder_args = [
                "-c:a",
                "libopus",
                "-b:a",
                f"{profile.bitrate_kbps or 256}k",
                "-vbr",
                "on",
                "-ar",
                "48000",
            ]
            return await self._run_ffmpeg(input_path, output_path, profile, specs, encoder_args)

        # AAC 256 kbps (.m4a)
        if profile.id == AudioQuality.AAC_256:
            target_sr = _cap_lossy_sample_rate(src_sr, 48000)
            encoder_args = [
                "-c:a",
                "aac",
                "-b:a",
                f"{profile.bitrate_kbps or 256}k",
                "-ar",
                str(target_sr),
                "-movflags",
                "+faststart",
            ]
            return await self._run_ffmpeg(input_path, output_path, profile, specs, encoder_args)

        raise AudioProcessingError(f"Unsupported quality profile: {profile.id}")

    async def _run_ffmpeg(
        self,
        input_path: Path,
        output_path: Path,
        profile: QualityProfile,
        src_specs: AudioSpecs,
        encoder_args: list[str],
    ) -> AudioSpecs:
        # Keep the target extension at the end so FFmpeg picks the right container muxer.
        tmp_out = output_path.with_name(f"{output_path.stem}.converting.{profile.extension}")
        if tmp_out.exists():
            tmp_out.unlink()

        cmd = [
            self.ffmpeg_bin,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(input_path),
            "-vn",
            *encoder_args,
            str(tmp_out),
        ]
        logger.info(
            "Converting %s (%s %sHz/%s-bit) -> %s",
            input_path.name,
            src_specs.codec,
            src_specs.sample_rate,
            src_specs.bit_depth,
            profile.short_label,
        )
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await proc.communicate()
        if proc.returncode != 0 or not tmp_out.exists():
            if tmp_out.exists():
                tmp_out.unlink()
            err_msg = stderr.decode("utf-8", errors="replace").strip()
            raise AudioProcessingError(
                f"FFmpeg {profile.short_label} conversion failed: {err_msg}"
            )

        tmp_out.replace(output_path)
        return await self.probe(output_path)

    async def ensure_flac_16_441(self, input_path: Path, output_path: Path) -> AudioSpecs:
        """Ensure output file is FLAC at 16-bit / 44.1 kHz, resampling/transcoding if needed."""
        return await self.convert_to_quality(input_path, output_path, AudioQuality.FLAC_16_441)
