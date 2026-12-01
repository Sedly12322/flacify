"""Tests for upgraded album cover art rendering and metadata inspection."""

import io

from PIL import Image
from rich.panel import Panel
from rich.text import Text

from flacify.tui.cover_art import get_cover_info, render_cover_art


def test_cover_art_info_framed_and_placeholder():
    img = Image.new("RGB", (600, 600), (30, 120, 200))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    raw = buf.getvalue()

    info = get_cover_info(raw)
    assert info == (600, 600, "PNG")
    assert get_cover_info(None) is None

    unframed = render_cover_art(raw, width=24, height=12, framed=False)
    assert isinstance(unframed, Text)
    assert "▀" in unframed.plain

    framed = render_cover_art(raw, width=24, height=12, title="DSOTM", framed=True)
    assert isinstance(framed, Panel)

    placeholder = render_cover_art(None, width=20, height=10, framed=True)
    assert isinstance(placeholder, Panel)
