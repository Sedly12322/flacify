"""Tests for FlacChecker spectral analysis, lossless/lossy verdict, and PNG spectrogram export."""

import asyncio
from pathlib import Path

from PIL import Image

from flacify.core.checker import FlacChecker
from flacify.core.tagger import FlacTagger
from flacify.models import Track
from flacify.tui.spectrogram import render_spectrogram


async def _ffmpeg(*args: str) -> None:
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg",
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    _, err = await proc.communicate()
    assert proc.returncode == 0, err.decode()


async def test_checker_distinguishes_true_lossless_from_lowpass_transcode(tmp_path: Path):
    lossless_flac = tmp_path / "true_lossless.flac"
    transcoded_flac = tmp_path / "fake_15k.flac"
    png_out = tmp_path / "spec.png"

    # 1. Full-bandwidth 0..22.05 kHz white noise encoded as 16-bit/44.1kHz FLAC
    await _ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "anoisesrc=color=white:sample_rate=44100:duration=1.2:amplitude=0.3",
        "-c:a",
        "flac",
        "-sample_fmt",
        "s16",
        str(lossless_flac),
    )
    FlacTagger().tag_flac(
        lossless_flac,
        Track(title="White Full", artist="Tester", album="Spec Suite", year="2025"),
    )

    # 2. Band-limited 15 kHz brickwall noise encoded as FLAC (simulates lossy transcode)
    await _ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "anoisesrc=color=white:sample_rate=44100:duration=1.2:amplitude=0.3",
        "-af",
        "aresample=30000:filter_size=256,aformat=sample_rates=30000,aresample=44100:filter_size=256",
        "-c:a",
        "flac",
        "-sample_fmt",
        "s16",
        str(transcoded_flac),
    )

    checker = FlacChecker()

    rep_ok = await checker.analyze(lossless_flac)
    assert rep_ok.verdict_code == "LOSSLESS"
    assert rep_ok.is_true_lossless is True
    assert rep_ok.is_standard_16_441 is True
    assert rep_ok.cutoff_hz >= 20000.0
    assert rep_ok.tags.get("TITLE") == "White Full"

    rep_bad = await checker.analyze(transcoded_flac)
    assert rep_bad.is_true_lossless is False
    assert rep_bad.cutoff_hz < 17000.0
    assert rep_bad.verdict_code in {"LIKELY_LOSSY", "LOW_CUTOFF"}

    rendered = render_spectrogram(rep_ok)
    plain = rendered.plain
    assert "kHz" in plain
    assert "0:00" in plain
    assert "▀" in plain
    assert "Cutoff:" in plain

    saved_png = await checker.export_spectrogram_png(lossless_flac, png_out, width=640, height=320)
    assert saved_png.exists()
    with Image.open(saved_png) as im:
        assert im.width >= 640 and im.height >= 320
