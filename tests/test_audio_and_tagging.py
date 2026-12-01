"""Real FFmpeg/FFprobe resampling & Mutagen/Pillow FLAC tagging tests."""

import asyncio
import io
from pathlib import Path

from mutagen.flac import FLAC
from mutagen.mp3 import MP3
from mutagen.mp4 import MP4
from mutagen.oggopus import OggOpus
from mutagen.wave import WAVE
from PIL import Image

from flacify.core.audio import AudioProcessor
from flacify.core.checker import _read_flac_metadata
from flacify.core.tagger import FlacTagger
from flacify.models import AudioQuality, Track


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


async def test_multi_quality_conversion_no_fake_upsample_and_formats(tmp_path: Path):
    hi_res = tmp_path / "src_24_96.flac"
    cd_flac = tmp_path / "src_16_441.flac"
    lossy_ogg = tmp_path / "src_48k.ogg"

    await _run_ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440:sample_rate=96000:duration=0.25",
        "-c:a",
        "flac",
        "-sample_fmt",
        "s32",
        "-bits_per_raw_sample",
        "24",
        str(hi_res),
    )
    await _run_ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440:sample_rate=44100:duration=0.25",
        "-c:a",
        "flac",
        "-sample_fmt",
        "s16",
        str(cd_flac),
    )
    await _run_ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440:sample_rate=48000:duration=0.25",
        "-c:a",
        "libvorbis",
        str(lossy_ogg),
    )

    audio = AudioProcessor()

    # flac_best preserves real 24-bit/96kHz FLAC
    out_best_hires = await audio.convert_to_quality(
        hi_res, tmp_path / "best_hires.flac", AudioQuality.FLAC_BEST
    )
    assert out_best_hires.codec == "flac"
    assert out_best_hires.sample_rate == 96000
    assert out_best_hires.bit_depth == 24

    # flac_best does NOT fake-upsample 16/44.1 CD FLAC or lossy OGG
    out_best_cd = await audio.convert_to_quality(
        cd_flac, tmp_path / "best_cd.flac", AudioQuality.FLAC_BEST
    )
    assert out_best_cd.sample_rate == 44100
    assert out_best_cd.bit_depth == 16

    out_best_lossy = await audio.convert_to_quality(
        lossy_ogg, tmp_path / "best_lossy.flac", AudioQuality.FLAC_BEST
    )
    assert out_best_lossy.codec == "flac"
    assert out_best_lossy.sample_rate == 48000
    assert out_best_lossy.bit_depth == 16

    # flac_24_48 caps 96kHz -> 48kHz and leaves 44.1kHz untouched
    out_24_48_hi = await audio.convert_to_quality(
        hi_res, tmp_path / "cap_48.flac", AudioQuality.FLAC_24_48
    )
    assert out_24_48_hi.sample_rate == 48000
    assert out_24_48_hi.bit_depth == 24

    out_24_48_cd = await audio.convert_to_quality(
        cd_flac, tmp_path / "nocap_44.flac", AudioQuality.FLAC_24_48
    )
    assert out_24_48_cd.sample_rate == 44100
    assert out_24_48_cd.bit_depth == 16

    # ALAC, WAV, MP3 320, MP3 192, Opus 256, AAC 256
    out_alac = await audio.convert_to_quality(
        hi_res, tmp_path / "out.m4a", AudioQuality.ALAC
    )
    assert out_alac.codec == "alac"
    assert out_alac.sample_rate == 96000

    out_wav = await audio.convert_to_quality(
        hi_res, tmp_path / "out.wav", AudioQuality.WAV
    )
    assert out_wav.codec == "pcm_s24le"
    assert out_wav.sample_rate == 96000

    out_mp3_320 = await audio.convert_to_quality(
        hi_res, tmp_path / "out320.mp3", AudioQuality.MP3_320
    )
    assert out_mp3_320.codec == "mp3"
    assert out_mp3_320.sample_rate <= 48000
    assert out_mp3_320.bitrate and out_mp3_320.bitrate >= 280000

    out_mp3_192 = await audio.convert_to_quality(
        cd_flac, tmp_path / "out192.mp3", AudioQuality.MP3_192
    )
    assert out_mp3_192.codec == "mp3"
    assert out_mp3_192.bitrate and out_mp3_192.bitrate >= 170000

    out_opus = await audio.convert_to_quality(
        cd_flac, tmp_path / "out.opus", AudioQuality.OPUS_256
    )
    assert out_opus.codec == "opus"
    assert out_opus.sample_rate == 48000

    out_aac = await audio.convert_to_quality(
        cd_flac, tmp_path / "out_aac.m4a", AudioQuality.AAC_256
    )
    assert out_aac.codec == "aac"


async def test_tag_audio_supports_mp3_m4a_opus_wav(tmp_path: Path):
    cd_flac = tmp_path / "src.flac"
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
        str(cd_flac),
    )

    img = Image.new("RGB", (240, 240), (40, 80, 120))
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    cover_bytes = buf.getvalue()

    track = Track(
        title="Breathe",
        artist="Pink Floyd",
        album="The Dark Side of the Moon",
        album_artist="Pink Floyd",
        year="1973",
        track_number=2,
        total_tracks=10,
        isrc="GBN9Y1100077",
        genres=["Progressive Rock"],
        label="Harvest",
    )

    audio = AudioProcessor()
    tagger = FlacTagger()

    mp3_dir = tmp_path / "mp3_alb"
    mp3_path = mp3_dir / "02 - Breathe.mp3"
    await audio.convert_to_quality(cd_flac, mp3_path, AudioQuality.MP3_320)
    tagger.tag_audio(mp3_path, track, cover_bytes)
    mp3_obj = MP3(mp3_path)
    assert str(mp3_obj.tags["TIT2"]) == "Breathe"
    assert len(mp3_obj.tags.getall("APIC")) == 1
    tags_m, cov_m, dims_m = _read_flac_metadata(mp3_path)
    assert tags_m["TITLE"] == "Breathe" and cov_m and dims_m == "240×240"

    m4a_dir = tmp_path / "m4a_alb"
    m4a_path = m4a_dir / "02 - Breathe.m4a"
    await audio.convert_to_quality(cd_flac, m4a_path, AudioQuality.ALAC)
    tagger.tag_audio(m4a_path, track, cover_bytes)
    mp4_obj = MP4(m4a_path)
    assert mp4_obj["\xa9nam"] == ["Breathe"]
    assert len(mp4_obj["covr"]) == 1
    tags_a, cov_a, _ = _read_flac_metadata(m4a_path)
    assert tags_a["TITLE"] == "Breathe" and cov_a

    opus_dir = tmp_path / "opus_alb"
    opus_path = opus_dir / "02 - Breathe.opus"
    await audio.convert_to_quality(cd_flac, opus_path, AudioQuality.OPUS_256)
    tagger.tag_audio(opus_path, track, cover_bytes)
    opus_obj = OggOpus(opus_path)
    assert opus_obj["title"] == ["Breathe"]
    tags_o, cov_o, _ = _read_flac_metadata(opus_path)
    assert tags_o["TITLE"] == "Breathe" and cov_o

    wav_dir = tmp_path / "wav_alb"
    wav_path = wav_dir / "02 - Breathe.wav"
    await audio.convert_to_quality(cd_flac, wav_path, AudioQuality.WAV)
    tagger.tag_audio(wav_path, track, cover_bytes)
    wav_obj = WAVE(wav_path)
    assert str(wav_obj.tags["TIT2"]) == "Breathe"
    tags_w, cov_w, _ = _read_flac_metadata(wav_path)
    assert tags_w["TITLE"] == "Breathe" and cov_w
