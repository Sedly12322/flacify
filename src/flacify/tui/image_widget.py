"""Full-resolution Kitty TGP / Sixel album cover widget with safe half-block fallback."""

from __future__ import annotations

import io
import logging
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from PIL import Image as PILImage
from PIL import ImageOps
from textual.app import ComposeResult
from textual.containers import Container
from textual.widgets import Static

from flacify.core.paths import sanitize_filename
from flacify.tui.cover_art import get_cover_info, render_cover_art

logger = logging.getLogger(__name__)

_DETECTED_PROTOCOL: str | None = None


def _is_headless_or_non_interactive() -> bool:
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return True
    if not sys.__stdout__ or not sys.__stdout__.isatty():
        return True
    term = os.environ.get("TERM", "")
    if term in {"", "dumb"}:
        return True
    return False


def init_terminal_graphics() -> str:
    """Probe terminal image capabilities safely BEFORE Textual takes over stdin/stdout.

    Returns one of: ``"tgp"`` (Kitty Graphics Protocol), ``"sixel"``, or ``"halfblock"``.
    In headless, non-TTY, or pytest runs, pre-populates textual-image's probe cache
    without writing escape sequences so startup never stalls.
    """
    global _DETECTED_PROTOCOL
    if _DETECTED_PROTOCOL is not None:
        return _DETECTED_PROTOCOL

    import textual_image._terminal as ti_term

    if _is_headless_or_non_interactive():
        if not hasattr(ti_term.probe_terminal, "_result"):
            ti_term.probe_terminal._result = ti_term.TerminalCapabilities(
                cell_size=ti_term.CellSize(10, 20),
                sixel=False,
                tgp=False,
            )
        _DETECTED_PROTOCOL = "halfblock"
        return _DETECTED_PROTOCOL

    try:
        caps = ti_term.probe_terminal()
        if caps.tgp:
            _DETECTED_PROTOCOL = "tgp"
        elif caps.sixel:
            _DETECTED_PROTOCOL = "sixel"
        else:
            _DETECTED_PROTOCOL = "halfblock"
    except Exception as exc:
        logger.debug("Terminal graphics probe failed, using halfblock: %s", exc)
        if not hasattr(ti_term.probe_terminal, "_result"):
            ti_term.probe_terminal._result = ti_term.TerminalCapabilities(
                cell_size=ti_term.CellSize(10, 20),
                sixel=False,
                tgp=False,
            )
        _DETECTED_PROTOCOL = "halfblock"
    return _DETECTED_PROTOCOL


def get_graphics_protocol() -> str:
    """Return active graphics protocol (`tgp`, `sixel`, or `halfblock`)."""
    return init_terminal_graphics()


def get_graphics_protocol_label(protocol: str | None = None) -> str:
    """Return human-readable label for the active cover rendering backend."""
    proto = protocol or get_graphics_protocol()
    if proto == "tgp":
        return "Kitty HD (TGP)"
    if proto == "sixel":
        return "Sixel HD"
    return "Unicode (Half-block)"


def _square_crop(img: PILImage.Image) -> PILImage.Image:
    """Center-crop non-square images to a true 1:1 square without downscaling."""
    if img.width == img.height:
        return img
    side = min(img.width, img.height)
    return ImageOps.fit(img, (side, side), method=PILImage.Resampling.LANCZOS)


def compute_square_cell_width(height_cells: int) -> int:
    """Compute terminal column count matching `height_cells` in physical pixel height."""
    try:
        from textual_image._terminal import get_cell_size

        cell = get_cell_size()
        if cell.width > 0 and cell.height > 0:
            return max(4, round(height_cells * (cell.height / cell.width)))
    except Exception:
        pass
    return max(4, height_cells * 2)


def open_cover_externally(image_bytes: bytes, title: str = "cover") -> Path:
    """Save cover art to cache and open it in the native OS image viewer."""
    info = get_cover_info(image_bytes)
    ext = (info[2].lower() if info else "jpg")
    if ext == "jpeg":
        ext = "jpg"
    cache_dir = Path.home() / ".cache" / "flacify" / "covers"
    cache_dir.mkdir(parents=True, exist_ok=True)
    out_path = cache_dir / f"{sanitize_filename(title, max_len=64)}.{ext}"
    out_path.write_bytes(image_bytes)

    if sys.platform == "darwin":
        subprocess.Popen(["open", str(out_path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    elif sys.platform.startswith("win"):
        os.startfile(str(out_path))  # type: ignore[attr-defined]
    else:
        subprocess.Popen(
            ["xdg-open", str(out_path)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    return out_path


class AlbumCoverWidget(Container):
    """Displays full-resolution album artwork via Kitty TGP / Sixel, or half-block fallback."""

    def __init__(
        self,
        *,
        width: int = 30,
        height: int = 15,
        framed: bool = True,
        protocol_override: str | None = None,
        id: str | None = None,
        classes: str | None = None,
    ) -> None:
        super().__init__(id=id, classes=classes)
        self.art_width = width
        self.art_height = height
        self.framed = framed
        self.protocol = protocol_override or init_terminal_graphics()
        self._gfx_widget: Any | None = None
        self._fallback_static: Static | None = None
        self.current_pil_image: PILImage.Image | None = None
        self.has_hd_image: bool = False
        self._pending_bytes: bytes | None = None
        self._pending_title: str | None = None
        self._pending_subtitle: str | None = None

    def compose(self) -> ComposeResult:
        # Ensure probe cache is safe before importing textual_image.widget
        init_terminal_graphics()

        if self.protocol in {"tgp", "sixel"}:
            from textual_image.widget import SixelImage, TGPImage

            cls = TGPImage if self.protocol == "tgp" else SixelImage
            self._gfx_widget = cls(classes="cover-hd-image")
            self._gfx_widget.display = False
            yield self._gfx_widget

        self._fallback_static = Static(
            render_cover_art(
                None,
                width=self.art_width,
                height=self.art_height,
                framed=self.framed,
            ),
            classes="cover-fallback-static",
        )
        yield self._fallback_static

    def on_mount(self) -> None:
        if self._pending_bytes is not None or self._pending_subtitle is not None:
            self.set_cover(
                self._pending_bytes,
                title=self._pending_title,
                subtitle=self._pending_subtitle,
            )

    def set_cover(
        self,
        image_bytes: bytes | None,
        *,
        title: str | None = None,
        subtitle: str | None = None,
    ) -> None:
        """Update displayed album artwork (full native resolution in TGP/Sixel mode)."""
        self._pending_bytes = image_bytes
        self._pending_title = title
        self._pending_subtitle = subtitle

        if not self.is_mounted:
            return

        if image_bytes and self._gfx_widget is not None and self.protocol in {"tgp", "sixel"}:
            try:
                with PILImage.open(io.BytesIO(image_bytes)) as opened:
                    pil_img = _square_crop(opened.convert("RGB"))
                sq_w = compute_square_cell_width(self.art_height)
                self.styles.width = sq_w
                self.styles.height = self.art_height
                self._gfx_widget.styles.width = sq_w
                self._gfx_widget.styles.height = self.art_height
                self.current_pil_image = pil_img
                self._gfx_widget.image = pil_img
                self._gfx_widget.display = True
                if self._fallback_static is not None:
                    self._fallback_static.display = False
                self.has_hd_image = True
                return
            except Exception as exc:
                logger.debug("HD cover rendering failed, falling back to half-block: %s", exc)

        # Fallback or placeholder
        self.styles.width = "auto"
        self.styles.height = "auto"
        self.current_pil_image = None
        self.has_hd_image = False
        if self._gfx_widget is not None:
            self._gfx_widget.image = None
            self._gfx_widget.display = False
        if self._fallback_static is not None:
            self._fallback_static.display = True
            self._fallback_static.update(
                render_cover_art(
                    image_bytes,
                    width=self.art_width,
                    height=self.art_height,
                    title=title,
                    subtitle=subtitle,
                    framed=self.framed,
                )
            )
