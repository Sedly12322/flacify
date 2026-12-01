"""Playlist (.m3u) and no-download link export utilities."""

from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import quote

from flacify.core.paths import sanitize_filename
from flacify.models import Album, Track


def _best_track_link(track: Track) -> str:
    return (
        track.deezer_url
        or track.spotify_url
        or track.youtube_url
        or track.tidal_url
        or track.external_url
        or f"https://www.deezer.com/search/{quote(track.display_label)}"
    )


def _youtube_search_link(track: Track) -> str:
    return track.youtube_url or f"https://music.youtube.com/search?q={quote(track.display_label)}"


def _deezer_search_link(track: Track) -> str:
    return track.deezer_url or f"https://www.deezer.com/search/{quote(track.display_label)}"


def export_album_m3u(
    album_dir: Path,
    tracks: list[tuple[Track, Path]],
    playlist_name: str | None = None,
) -> Path:
    """Write an `.m3u` playlist inside `album_dir` referencing downloaded FLAC tracks."""
    album_dir.mkdir(parents=True, exist_ok=True)
    name = sanitize_filename(playlist_name or album_dir.name)
    m3u_path = album_dir / f"{name}.m3u"

    lines = ["#EXTM3U", f"#PLAYLIST:{playlist_name or album_dir.name}"]
    for track, file_path in sorted(tracks, key=lambda pair: (pair[0].disc_number, pair[0].track_number)):
        try:
            rel_path = file_path.relative_to(album_dir).as_posix()
        except ValueError:
            rel_path = str(file_path)
        lines.append(f"#EXTINF:{int(track.duration_s)},{track.artist} - {track.title}")
        lines.append(rel_path)

    m3u_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return m3u_path


def export_links_no_download(
    album: Album | None,
    tracks: list[Track],
    output_path: Path,
    fmt: str = "m3u",
) -> Path:
    """Export tracklist links (Deezer / YouTube / Spotify / Tidal) without downloading audio."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    fmt_clean = fmt.lower().lstrip(".")
    resolved_tracks = tracks or (album.tracks if album else [])

    if fmt_clean == "json":
        payload = {
            "album": album.title if album else None,
            "artist": album.artist if album else None,
            "year": album.resolved_year if album else None,
            "notice": "Exported links only (personal use, no audio downloaded).",
            "tracks": [
                {
                    "track_number": t.track_number,
                    "title": t.title,
                    "artist": t.artist,
                    "duration_s": t.duration_s,
                    "spotify_url": t.spotify_url,
                    "deezer_url": _deezer_search_link(t),
                    "youtube_url": _youtube_search_link(t),
                    "tidal_url": t.tidal_url,
                }
                for t in resolved_tracks
            ],
        }
        output_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        return output_path

    if fmt_clean == "txt":
        lines: list[str] = []
        if album:
            lines.append(f"# {album.artist} - {album.title} ({album.resolved_year or ''})")
        for t in resolved_tracks:
            lines.append(
                f"{t.track_number:02d}. {t.artist} - {t.title} | "
                f"Deezer: {_deezer_search_link(t)} | YouTube: {_youtube_search_link(t)}"
            )
        output_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return output_path

    # Default: M3U containing stream/webpage URLs
    lines = ["#EXTM3U"]
    if album:
        lines.append(f"#PLAYLIST:{album.artist} - {album.title}")
    for t in resolved_tracks:
        lines.append(f"#EXTINF:{int(t.duration_s)},{t.artist} - {t.title}")
        lines.append(_best_track_link(t))
    output_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return output_path
