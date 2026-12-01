"""FFmpeg / FFprobe audio inspection and 16-bit / 44.1 kHz FLAC conversion."""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
from pathlib import Path

from flacify.exceptions import AudioProcessingError
from flacify.models import AudioSpecs

logger = logging.getLogger(__name__)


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


class AudioProcessor:
    """Wraps `ffprobe` and `ffmpeg` to verify and resample audio to 16-bit / 44.1 kHz FLAC."""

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

    async def ensure_flac_16_441(self, input_path: Path, output_path: Path) -> AudioSpecs:
        """Ensure output file is FLAC at 16-bit / 44.1 kHz, resampling/transcoding if needed."""
        output_path.parent.mkdir(parents=True, exist_ok=True)
        specs = await self.probe(input_path)

        if specs.is_standard_flac:
            if input_path.resolve() != output_path.resolve():
                shutil.copy2(input_path, output_path)
            return await self.probe(output_path)

        tmp_out = output_path.with_suffix(".converting.flac")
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
            "-c:a",
            "flac",
            "-compression_level",
            "8",
            "-sample_fmt",
            "s16",
            "-ar",
            "44100",
            str(tmp_out),
        ]
        logger.info(
            "Resampling/converting %s (%s %sHz/%s-bit) -> 16-bit/44.1kHz FLAC",
            input_path.name,
            specs.codec,
            specs.sample_rate,
            specs.bit_depth,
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
            raise AudioProcessingError(f"FFmpeg FLAC conversion failed: {err_msg}")

        tmp_out.replace(output_path)
        verified = await self.probe(output_path)
        if not verified.is_standard_flac:
            raise AudioProcessingError(
                f"Output FLAC failed 16-bit/44.1kHz verification: {verified}"
            )
        return verified
