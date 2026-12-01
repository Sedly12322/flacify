"""Tests for album cover art rendering, Kitty TGP full-res widget, and terminal capability probe."""

import io

from PIL import Image
from rich.panel import Panel
from rich.text import Text
from textual.app import App, ComposeResult

from flacify.tui.cover_art import get_cover_info, render_cover_art
from flacify.tui.image_widget import (
    AlbumCoverWidget,
    get_graphics_protocol_label,
    init_terminal_graphics,
)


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


def test_init_terminal_graphics_is_safe_in_pytest():
    proto = init_terminal_graphics()
    assert proto == "halfblock"
    assert get_graphics_protocol_label("tgp") == "Kitty HD (TGP)"
    assert get_graphics_protocol_label("sixel") == "Sixel HD"
    assert get_graphics_protocol_label("halfblock") == "Unicode (Half-block)"


async def test_album_cover_widget_tgp_full_res_and_halfblock_fallback():
    img = Image.new("RGB", (600, 600), (220, 80, 40))
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    raw = buf.getvalue()

    class _HostApp(App[None]):
        def compose(self) -> ComposeResult:
            yield AlbumCoverWidget(width=30, height=15, protocol_override="tgp", id="hd")
            yield AlbumCoverWidget(width=30, height=15, protocol_override="halfblock", id="hb")

    app = _HostApp()
    async with app.run_test(size=(100, 36)) as pilot:
        await pilot.pause(0.05)
        hd = app.query_one("#hd", AlbumCoverWidget)
        hb = app.query_one("#hb", AlbumCoverWidget)

        hd.set_cover(raw, subtitle="600×600 JPEG")
        hb.set_cover(raw, subtitle="600×600 JPEG")
        await pilot.pause(0.05)

        assert hd.has_hd_image is True
        assert hd.current_pil_image is not None
        assert hd.current_pil_image.size == (600, 600)
        assert hd._gfx_widget is not None
        assert hd._gfx_widget.display is True

        assert hb.has_hd_image is False
        assert hb._fallback_static is not None
        assert hb._fallback_static.display is True

        # Clearing cover reverts to placeholder cleanly
        hd.set_cover(None)
        await pilot.pause(0.05)
        assert hd.has_hd_image is False
        assert hd._gfx_widget.display is False
        assert hd._fallback_static.display is True
