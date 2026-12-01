"""Enhanced true-color Unicode half-block album cover art renderer for Rich/Textual."""

from __future__ import annotations

import io
import math

from PIL import Image, ImageEnhance, ImageOps
from rich import box
from rich.console import RenderableType
from rich.panel import Panel
from rich.text import Text


def get_cover_info(image_bytes: bytes | None) -> tuple[int, int, str] | None:
    """Return `(width, height, format)` of cover image bytes, or None."""
    if not image_bytes:
        return None
    try:
        with Image.open(io.BytesIO(image_bytes)) as img:
            return img.width, img.height, str(img.format or "IMG").upper()
    except Exception:
        return None


def _render_vinyl_placeholder(width: int, height: int) -> Text:
    """Render a stylized concentric vinyl-disc placeholder in true-color half-blocks."""
    pixel_h = max(4, height * 2)
    cx = (width - 1) / 2.0
    cy = (pixel_h - 1) / 2.0
    radius = min(cx, cy) * 0.92

    def _px_color(x: int, y: int) -> tuple[int, int, int]:
        dist = math.hypot(x - cx, y - cy)
        if dist > radius:
            return (13, 17, 23)
        if dist < radius * 0.14:
            return (230, 237, 243)
        if dist < radius * 0.36:
            return (31, 111, 235)
        # Grooves
        groove = 26 if int(dist * 1.8) % 2 == 0 else 40
        return (groove, groove + 4, groove + 12)

    out = Text()
    for y in range(0, pixel_h - 1, 2):
        for x in range(width):
            r1, g1, b1 = _px_color(x, y)
            r2, g2, b2 = _px_color(x, y + 1)
            out.append("▀", style=f"rgb({r1},{g1},{b1}) on rgb({r2},{g2},{b2})")
        if y + 2 < pixel_h:
            out.append("\n")
    return out


def render_cover_art(
    image_bytes: bytes | None,
    *,
    width: int = 30,
    height: int = 15,
    title: str | None = None,
    subtitle: str | None = None,
    framed: bool = False,
) -> RenderableType:
    """Render album cover bytes as crisp Unicode half-block (`▀`) true-color artwork."""
    art_text: Text | None = None
    detected_subtitle = subtitle

    if image_bytes:
        try:
            with Image.open(io.BytesIO(image_bytes)) as img:
                if detected_subtitle is None:
                    fmt = str(img.format or "IMG").upper()
                    detected_subtitle = f"{img.width}×{img.height} {fmt}"
                rgb = img.convert("RGB")
                pixel_h = max(2, height * 2)
                fitted = ImageOps.fit(
                    rgb,
                    (max(2, width), pixel_h),
                    method=Image.Resampling.LANCZOS,
                )
                fitted = ImageEnhance.Sharpness(fitted).enhance(1.35)
                fitted = ImageEnhance.Contrast(fitted).enhance(1.12)
                pixels = fitted.load()

                out = Text()
                for y in range(0, pixel_h - 1, 2):
                    for x in range(fitted.width):
                        r1, g1, b1 = pixels[x, y]
                        r2, g2, b2 = pixels[x, y + 1]
                        out.append(
                            "▀",
                            style=f"rgb({r1},{g1},{b1}) on rgb({r2},{g2},{b2})",
                        )
                    if y + 2 < pixel_h:
                        out.append("\n")
                art_text = out
        except Exception:
            art_text = None

    if art_text is None:
        art_text = _render_vinyl_placeholder(max(4, width), max(2, height))
        if detected_subtitle is None:
            detected_subtitle = "FLAC 16b/44.1k"

    if not framed:
        return art_text

    return Panel(
        art_text,
        box=box.ROUNDED,
        border_style="#58a6ff",
        padding=(0, 1),
        title=title,
        subtitle=detected_subtitle,
        expand=False,
    )
