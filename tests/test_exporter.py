"""Tests for .m3u playlist generation and no-download link export."""

import json
from pathlib import Path

from flacify.core.exporter import export_album_m3u, export_links_no_download
from flacify.models import Album, Track


def test_export_album_m3u(tmp_path: Path):
    album_dir = tmp_path / "Pink Floyd" / "The Dark Side of the Moon (1973)"
    t1 = Track(title="Speak to Me", artist="Pink Floyd", duration_s=90, track_number=1)
    t2 = Track(title="Breathe", artist="Pink Floyd", duration_s=163, track_number=2)
    f1 = album_dir / "01 - Speak to Me.flac"
    f2 = album_dir / "02 - Breathe.flac"

    m3u = export_album_m3u(album_dir, [(t2, f2), (t1, f1)], playlist_name="DSOTM")
    content = m3u.read_text(encoding="utf-8")
    assert content.startswith("#EXTM3U")
    assert "#EXTINF:90,Pink Floyd - Speak to Me\n01 - Speak to Me.flac" in content
    assert "#EXTINF:163,Pink Floyd - Breathe\n02 - Breathe.flac" in content


def test_export_links_no_download_formats(tmp_path: Path):
    tracks = [
        Track(
            title="Time",
            artist="Pink Floyd",
            track_number=4,
            duration_s=413,
            deezer_url="https://www.deezer.com/track/10",
            youtube_url="https://www.youtube.com/watch?v=xyz",
        )
    ]
    album = Album(
        id="dsotm",
        title="The Dark Side of the Moon",
        artist="Pink Floyd",
        year="1973",
        total_tracks=1,
        tracks=tracks,
    )

    m3u_out = export_links_no_download(album, tracks, tmp_path / "links.m3u", fmt="m3u")
    assert "https://www.deezer.com/track/10" in m3u_out.read_text(encoding="utf-8")

    json_out = export_links_no_download(album, tracks, tmp_path / "links.json", fmt="json")
    data = json.loads(json_out.read_text(encoding="utf-8"))
    assert data["album"] == "The Dark Side of the Moon"
    assert data["tracks"][0]["youtube_url"] == "https://www.youtube.com/watch?v=xyz"

    txt_out = export_links_no_download(album, tracks, tmp_path / "links.txt", fmt="txt")
    assert "Deezer: https://www.deezer.com/track/10" in txt_out.read_text(encoding="utf-8")
