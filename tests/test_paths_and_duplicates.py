"""Tests for path formatting, sanitization, and duplicate normalization."""

from pathlib import Path

from flacify.core.paths import (
    build_album_dir,
    build_track_path,
    make_dedup_key,
    normalize_for_dedup,
    sanitize_filename,
)
from flacify.models import Track


def test_sanitize_filename_removes_illegal_chars():
    assert sanitize_filename('AC/DC: "Back*In?Black" <1980>') == "AC_DC_ _Back_In_Black_ _1980_"
    assert sanitize_filename("   ...  ") == "Unknown"


def test_build_album_dir_with_and_without_year():
    base = Path("Hudba")
    assert build_album_dir(base, "Pink Floyd", "The Dark Side of the Moon", "1973") == (
        Path("Hudba") / "Pink Floyd" / "The Dark Side of the Moon (1973)"
    )
    assert build_album_dir(base, "Pink Floyd", "Live", None) == (
        Path("Hudba") / "Pink Floyd" / "Live"
    )


def test_build_track_path():
    track = Track(
        title="Speak to Me / Breathe",
        artist="Pink Floyd",
        album="The Dark Side of the Moon",
        year="1973",
        track_number=1,
    )
    path = build_track_path(Path("Hudba"), track)
    assert path == (
        Path("Hudba")
        / "Pink Floyd"
        / "The Dark Side of the Moon (1973)"
        / "01 - Speak to Me _ Breathe.flac"
    )


def test_normalize_and_dedup_key_unicode():
    assert normalize_for_dedup("Žluťoučký Kůň!") == "zlutouckykun"
    k1 = make_dedup_key("Breathe (In the Air)", "Pink Floyd")
    k2 = make_dedup_key("breathe in the air", "pink floyd")
    assert k1 == k2
