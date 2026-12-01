"""Real FFmpeg/FFprobe resampling & Mutagen/Pillow FLAC tagging tests."""

import asyncio
import io
from pathlib import Path

from mutagen.flac import FLAC
from PIL import Image

from flacify.core.audio import AudioProcessor
from flacify.core.tagger import FlacTagger
from flacify.models import Track


async def _run_ffmpeg(*args: str) -> None:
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
    _, stderr = await proc.communicate()
    assert proc.returncode == 0, f"ffmpeg failed: {stderr.decode()}"


async def test_resample_24bit_96khz_and_lossy_to_16bit_441khz_flac(tmp_path: Path):
    hi_res = tmp_path / "hires_24_96.flac"
    lossy = tmp_path / "lossy.ogg"
    out_from_hires = tmp_path / "out_hires.flac"
    out_from_lossy = tmp_path / "out_lossy.flac"

    # Generate 0.3s 24-bit 96kHz FLAC
    await _run_ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440:sample_rate=96000:duration=0.3",
        "-c:a",
        "flac",
        "-sample_fmt",
        "s32",
        "-bits_per_raw_sample",
        "24",
        str(hi_res),
    )
    # Generate 0.3s Vorbis/OGG lossy audio at 48kHz
    await _run_ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=880:sample_rate=48000:duration=0.3",
        "-c:a",
        "libvorbis",
        str(lossy),
    )

    audio = AudioProcessor()
    hi_specs = await audio.probe(hi_res)
    assert hi_specs.sample_rate == 96000
    assert not hi_specs.is_standard_flac

    res_hires = await audio.ensure_flac_16_441(hi_res, out_from_hires)
    assert res_hires.codec == "flac"
    assert res_hires.sample_rate == 44100
    assert res_hires.bit_depth == 16
    assert res_hires.is_standard_flac

    res_lossy = await audio.ensure_flac_16_441(lossy, out_from_lossy)
    assert res_lossy.codec == "flac"
    assert res_lossy.sample_rate == 44100
    assert res_lossy.bit_depth == 16
    assert res_lossy.is_standard_flac


async def test_flac_tagger_embeds_tags_and_cover_art(tmp_path: Path):
    flac_file = tmp_path / "01 - Time.flac"
    await _run_ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=523:sample_rate=44100:duration=0.2",
        "-c:a",
        "flac",
        "-sample_fmt",
        "s16",
        "-ar",
        "44100",
        str(flac_file),
    )

    # Create a PNG cover art image with Pillow
    img = Image.new("RGBA", (300, 300), (20, 40, 80, 255))
    buf = io.BytesIO()
    img.save(buf, format="PNG")

    track = Track(
        title="Time",
        artist="Pink Floyd",
        album="The Dark Side of the Moon",
        album_artist="Pink Floyd",
        year="1986",
        original_date="1973-03-24",
        track_number=4,
        total_tracks=10,
        total_discs=2,
        isrc="GBN9Y1100083",
        genres=["Progressive Rock", "Psychedelic Rock"],
        label="EMI",
        catalog_number="CP35-3017",
        barcode="4988006000018",
        country="JP",
        media_format="CD",
        mb_release_id="mb-rel-1",
        mb_recording_id="mb-rec-4",
        mb_release_group_id="mb-rg-1",
    )
    tagger = FlacTagger()
    tagger.tag_flac(flac_file, track, cover_bytes=buf.getvalue())

    tagged = FLAC(flac_file)
    assert tagged["TITLE"] == ["Time"]
    assert tagged["ARTIST"] == ["Pink Floyd"]
    assert tagged["ALBUM"] == ["The Dark Side of the Moon"]
    assert tagged["ALBUMARTIST"] == ["Pink Floyd"]
    assert tagged["DATE"] == ["1986"]
    assert tagged["ORIGINALDATE"] == ["1973-03-24"]
    assert tagged["TRACKNUMBER"] == ["4"]
    assert tagged["TRACKTOTAL"] == ["10"]
    assert tagged["DISCTOTAL"] == ["2"]
    assert tagged["ISRC"] == ["GBN9Y1100083"]
    assert tagged["GENRE"] == ["Progressive Rock", "Psychedelic Rock"]
    assert tagged["LABEL"] == ["EMI"]
    assert tagged["CATALOGNUMBER"] == ["CP35-3017"]
    assert tagged["BARCODE"] == ["4988006000018"]
    assert tagged["RELEASECOUNTRY"] == ["JP"]
    assert tagged["MEDIA"] == ["CD"]
    assert tagged["MUSICBRAINZ_ALBUMID"] == ["mb-rel-1"]
    assert tagged["MUSICBRAINZ_TRACKID"] == ["mb-rec-4"]
    assert tagged["MUSICBRAINZ_RELEASEGROUPID"] == ["mb-rg-1"]
    assert len(tagged.pictures) == 1
    assert tagged.pictures[0].type == 3
    assert tagged.pictures[0].mime == "image/jpeg"
    assert (tmp_path / "cover.jpg").exists()
