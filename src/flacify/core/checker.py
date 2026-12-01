"""FLAC quality & spectral authenticity checker with STFT spectrogram analysis."""

from __future__ import annotations

import asyncio
import base64
import io
from pathlib import Path
from typing import Literal

import numpy as np
from mutagen.flac import FLAC, Picture
from mutagen.mp3 import MP3
from mutagen.mp4 import MP4
from mutagen.oggopus import OggOpus
from mutagen.wave import WAVE
from PIL import Image
from pydantic import BaseModel, Field

from flacify.core.audio import AudioProcessor
from flacify.exceptions import AudioProcessingError
from flacify.models import AudioSpecs

SUPPORTED_AUDIO_EXTENSIONS = {".flac", ".wav", ".mp3", ".ogg", ".opus", ".m4a", ".aac", ".alac"}
LOSSLESS_CODECS = {"flac", "alac", "wav", "pcm_s16le", "pcm_s24le", "pcm_s32le", "pcm_f32le"}


class FlacCheckReport(BaseModel):
    """Complete spectral, technical, and metadata verification report for an audio file."""

    file_path: Path
    file_size_bytes: int
    specs: AudioSpecs
    tags: dict[str, str] = Field(default_factory=dict)
    has_cover_art: bool = False
    cover_dimensions: str | None = None
    nyquist_hz: float
    cutoff_hz: float
    max_freq_hz: float
    peak_db: float
    rms_db: float
    clipping_ratio: float
    verdict_code: Literal["LOSSLESS", "SUSPECTED_320", "LIKELY_LOSSY", "LOW_CUTOFF", "SILENT"]
    verdict_label: str
    is_true_lossless: bool
    is_standard_16_441: bool
    spectrogram_db: list[list[float]] = Field(default_factory=list)


def _cover_dims_from_bytes(data: bytes) -> str | None:
    try:
        with Image.open(io.BytesIO(data)) as img:
            return f"{img.width}×{img.height}"
    except Exception:
        return None


def _read_flac_metadata(path: Path) -> tuple[dict[str, str], bool, str | None]:
    """Read metadata tags and embedded cover art info from FLAC, MP3, M4A, Opus, or WAV."""
    tags: dict[str, str] = {}
    has_cover = False
    cover_dims: str | None = None
    ext = path.suffix.lower()

    vorbis_keys = (
        "TITLE",
        "ARTIST",
        "ALBUM",
        "ALBUMARTIST",
        "DATE",
        "TRACKNUMBER",
        "TRACKTOTAL",
        "ISRC",
        "GENRE",
        "LABEL",
        "CATALOGNUMBER",
        "BARCODE",
        "MUSICBRAINZ_ALBUMID",
    )

    try:
        if ext == ".flac":
            flac = FLAC(path)
            for key in vorbis_keys:
                vals = flac.get(key.lower()) or flac.get(key)
                if vals:
                    tags[key] = str(vals[0])
            if flac.pictures:
                has_cover = True
                pic = flac.pictures[0]
                if pic.width and pic.height:
                    cover_dims = f"{pic.width}×{pic.height}"
        elif ext in {".mp3", ".wav"}:
            audio = MP3(path) if ext == ".mp3" else WAVE(path)
            id3 = audio.tags
            if id3 is not None:
                id3_map = {
                    "TITLE": "TIT2",
                    "ARTIST": "TPE1",
                    "ALBUM": "TALB",
                    "ALBUMARTIST": "TPE2",
                    "DATE": "TDRC",
                    "TRACKNUMBER": "TRCK",
                    "GENRE": "TCON",
                    "ISRC": "TSRC",
                    "LABEL": "TPUB",
                }
                for out_k, frame_id in id3_map.items():
                    frame = id3.get(frame_id)
                    if frame and getattr(frame, "text", None):
                        tags[out_k] = str(frame.text[0])
                apics = id3.getall("APIC")
                if apics:
                    has_cover = True
                    cover_dims = _cover_dims_from_bytes(apics[0].data)
        elif ext == ".m4a":
            mp4 = MP4(path)
            mp4_map = {
                "TITLE": "\xa9nam",
                "ARTIST": "\xa9ART",
                "ALBUM": "\xa9alb",
                "ALBUMARTIST": "aART",
                "DATE": "\xa9day",
                "GENRE": "\xa9gen",
            }
            for out_k, atom in mp4_map.items():
                vals = mp4.get(atom)
                if vals:
                    tags[out_k] = str(vals[0])
            trkn = mp4.get("trkn")
            if trkn and isinstance(trkn[0], tuple):
                tags["TRACKNUMBER"] = str(trkn[0][0])
            isrc_vals = mp4.get("----:com.apple.iTunes:ISRC")
            if isrc_vals:
                raw_isrc = isrc_vals[0]
                tags["ISRC"] = raw_isrc.decode("utf-8", errors="replace") if isinstance(raw_isrc, bytes) else str(raw_isrc)
            covr = mp4.get("covr")
            if covr:
                has_cover = True
                cover_dims = _cover_dims_from_bytes(bytes(covr[0]))
        elif ext == ".opus":
            opus = OggOpus(path)
            for key in vorbis_keys:
                vals = opus.get(key.lower()) or opus.get(key)
                if vals:
                    tags[key] = str(vals[0])
            pic_b64 = opus.get("metadata_block_picture") or opus.get("METADATA_BLOCK_PICTURE")
            if pic_b64:
                has_cover = True
                try:
                    pic = Picture(base64.b64decode(pic_b64[0]))
                    if pic.width and pic.height:
                        cover_dims = f"{pic.width}×{pic.height}"
                except Exception:
                    pass
    except Exception:
        pass
    return tags, has_cover, cover_dims


def _pool_2d_max(matrix: np.ndarray, target_rows: int, target_cols: int) -> np.ndarray:
    """Downsample a 2D `[freq, time]` matrix using block max-pooling to preserve spectral edges."""
    src_rows, src_cols = matrix.shape
    row_edges = np.linspace(0, src_rows, target_rows + 1, dtype=int)
    col_edges = np.linspace(0, src_cols, target_cols + 1, dtype=int)
    out = np.full((target_rows, target_cols), -100.0, dtype=np.float32)

    for r in range(target_rows):
        r0, r1 = int(row_edges[r]), max(int(row_edges[r]) + 1, int(row_edges[r + 1]))
        r1 = min(r1, src_rows)
        for c in range(target_cols):
            c0, c1 = int(col_edges[c]), max(int(col_edges[c]) + 1, int(col_edges[c + 1]))
            c1 = min(c1, src_cols)
            out[r, c] = float(np.max(matrix[r0:r1, c0:c1]))
    return out


class FlacChecker:
    """Inspects audio files for true lossless frequency extension, clipping, tags, and spectrograms."""

    def __init__(self, ffmpeg_bin: str = "ffmpeg", audio: AudioProcessor | None = None) -> None:
        self.ffmpeg_bin = ffmpeg_bin
        self.audio = audio or AudioProcessor(ffmpeg_bin=ffmpeg_bin)

    async def _decode_mono_f32(self, path: Path, max_seconds: int) -> np.ndarray:
        proc = await asyncio.create_subprocess_exec(
            self.ffmpeg_bin,
            "-hide_banner",
            "-loglevel",
            "error",
            "-t",
            str(max_seconds),
            "-i",
            str(path),
            "-ac",
            "1",
            "-f",
            "f32le",
            "pipe:1",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await proc.communicate()
        if proc.returncode != 0:
            err = stderr.decode("utf-8", errors="replace").strip()
            raise AudioProcessingError(f"FFmpeg decode failed for {path}: {err}")
        if not stdout:
            return np.zeros(0, dtype=np.float32)
        return np.frombuffer(stdout, dtype=np.float32).copy()

    async def analyze(
        self,
        path: Path,
        *,
        time_cols: int = 72,
        freq_rows: int = 34,
        max_seconds: int = 180,
    ) -> FlacCheckReport:
        """Analyze audio file spectrum, loudness, clipping, and metadata."""
        if not path.exists():
            raise AudioProcessingError(f"Soubor neexistuje: {path}")

        specs = await self.audio.probe(path)
        tags, has_cover, cover_dims = _read_flac_metadata(path)
        samples = await self._decode_mono_f32(path, max_seconds=max_seconds)

        sample_rate = max(8000, specs.sample_rate or 44100)
        nyquist_hz = sample_rate / 2.0
        n_fft = 2048

        if samples.size == 0:
            empty_spec = [[-100.0 for _ in range(time_cols)] for _ in range(freq_rows)]
            return FlacCheckReport(
                file_path=path,
                file_size_bytes=path.stat().st_size,
                specs=specs,
                tags=tags,
                has_cover_art=has_cover,
                cover_dimensions=cover_dims,
                nyquist_hz=nyquist_hz,
                cutoff_hz=0.0,
                max_freq_hz=nyquist_hz,
                peak_db=-100.0,
                rms_db=-100.0,
                clipping_ratio=0.0,
                verdict_code="SILENT",
                verdict_label="Tichý / prázdný audio stream",
                is_true_lossless=False,
                is_standard_16_441=specs.is_standard_flac,
                spectrogram_db=empty_spec,
            )

        abs_samples = np.abs(samples)
        peak_val = float(np.max(abs_samples))
        rms_val = float(np.sqrt(np.mean(samples.astype(np.float64) ** 2)))
        peak_db = float(20.0 * np.log10(max(peak_val, 1e-10)))
        rms_db = float(20.0 * np.log10(max(rms_val, 1e-10)))
        clipping_ratio = float(np.mean(abs_samples >= 0.999))

        # Build evenly spaced STFT frames capped at 240 for responsive UI & tests
        if samples.size < n_fft:
            padded = np.zeros(n_fft, dtype=np.float32)
            padded[: samples.size] = samples
            samples = padded

        max_frames = 240
        total_possible = samples.size - n_fft + 1
        num_frames = min(max_frames, max(1, (samples.size - n_fft) // 512 + 1))
        starts = np.linspace(0, max(0, total_possible - 1), num_frames, dtype=int)
        window = np.blackman(n_fft).astype(np.float32)

        frames = np.stack([samples[s : s + n_fft] * window for s in starts], axis=0)
        fft_mag = np.abs(np.fft.rfft(frames, axis=1))  # shape (num_frames, n_fft//2 + 1)
        fft_t = fft_mag.T  # shape (freq_bins, num_frames)

        ref_mag = max(float(np.max(fft_t)), 1e-10)
        db_matrix = 20.0 * np.log10(np.maximum(fft_t / ref_mag, 1e-10))
        db_matrix = np.clip(db_matrix, -100.0, 0.0)

        # Estimate upper frequency cutoff from 90th-percentile energy across active frames
        frame_peaks = np.max(db_matrix, axis=0)
        active_mask = frame_peaks > -45.0
        active_cols = db_matrix[:, active_mask] if np.any(active_mask) else db_matrix
        band_profile = np.percentile(active_cols, 90, axis=1)

        freqs = np.fft.rfftfreq(n_fft, d=1.0 / sample_rate)
        passband_ref = float(np.percentile(band_profile[: max(1, len(band_profile) // 2)], 75))
        threshold_db = max(-66.0, passband_ref - 30.0)
        cutoff_hz = 0.0
        # Scan top-down using a 4-bin sustained window to ignore isolated FFT sidelobes
        for idx in range(len(band_profile) - 1, 2, -1):
            window_slice = band_profile[max(0, idx - 3) : idx + 1]
            if float(np.median(window_slice)) >= threshold_db:
                cutoff_hz = float(freqs[idx])
                break
        if cutoff_hz == 0.0 and peak_db > -80.0:
            peak_bin = int(np.argmax(band_profile))
            cutoff_hz = float(freqs[peak_bin])

        codec_lower = specs.codec.lower()
        is_lossless_container = codec_lower in LOSSLESS_CODECS or codec_lower.startswith("pcm_")

        if peak_db < -80.0:
            verdict_code: Literal["LOSSLESS", "SUSPECTED_320", "LIKELY_LOSSY", "LOW_CUTOFF", "SILENT"] = "SILENT"
            verdict_label = "Tichý / prázdný audio stream"
            is_true_lossless = False
        elif not is_lossless_container:
            verdict_code = "LIKELY_LOSSY"
            verdict_label = f"Ztrátový kodek ({specs.codec.upper()}) — není FLAC"
            is_true_lossless = False
        elif cutoff_hz >= 20000.0 or cutoff_hz >= 0.90 * nyquist_hz:
            verdict_code = "LOSSLESS"
            verdict_label = "Pravý Lossless (plné spektrum bez ztrátového ořezu)"
            is_true_lossless = True
        elif cutoff_hz >= 18000.0:
            verdict_code = "SUSPECTED_320"
            verdict_label = "Podezření na transkód (~320 kbps MP3/AAC, ořez ~18–20 kHz)"
            is_true_lossless = False
        elif cutoff_hz >= 15500.0:
            verdict_code = "LIKELY_LOSSY"
            verdict_label = "Pravděpodobný ztrátový transkód (~192 kbps / Opus)"
            is_true_lossless = False
        else:
            verdict_code = "LOW_CUTOFF"
            verdict_label = "Nízká frekvenční hranice (<15.5 kHz — ztrátový nebo úzkopásmový zdroj)"
            is_true_lossless = False

        pooled = _pool_2d_max(db_matrix, freq_rows, time_cols)
        return FlacCheckReport(
            file_path=path,
            file_size_bytes=path.stat().st_size,
            specs=specs,
            tags=tags,
            has_cover_art=has_cover,
            cover_dimensions=cover_dims,
            nyquist_hz=nyquist_hz,
            cutoff_hz=round(cutoff_hz, 1),
            max_freq_hz=nyquist_hz,
            peak_db=round(peak_db, 2),
            rms_db=round(rms_db, 2),
            clipping_ratio=round(clipping_ratio, 6),
            verdict_code=verdict_code,
            verdict_label=verdict_label,
            is_true_lossless=is_true_lossless,
            is_standard_16_441=specs.is_standard_flac,
            spectrogram_db=[[round(float(v), 2) for v in row] for row in pooled],
        )

    async def export_spectrogram_png(
        self,
        audio_path: Path,
        output_png: Path,
        *,
        width: int = 1280,
        height: int = 640,
    ) -> Path:
        """Render a high-resolution PNG spectrogram using FFmpeg `showspectrumpic`."""
        if not audio_path.exists():
            raise AudioProcessingError(f"Audio soubor neexistuje: {audio_path}")
        output_png.parent.mkdir(parents=True, exist_ok=True)
        cmd = [
            self.ffmpeg_bin,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(audio_path),
            "-lavfi",
            f"showspectrumpic=s={width}x{height}:mode=combined:color=magma:scale=log:fscale=lin:legend=1",
            str(output_png),
        ]
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await proc.communicate()
        if proc.returncode != 0 or not output_png.exists():
            err = stderr.decode("utf-8", errors="replace").strip()
            raise AudioProcessingError(f"Export PNG spektrogramu selhal: {err}")
        return output_png
