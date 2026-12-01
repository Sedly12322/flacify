"""True-color Unicode half-block spectrogram renderer for Rich and Textual."""

from __future__ import annotations

from rich.text import Text

from flacify.core.checker import FlacCheckReport

# Magma-inspired perceptual colormap stops from -100 dB (0.0) to 0 dB (1.0)
_MAGMA_STOPS: list[tuple[float, tuple[int, int, int]]] = [
    (0.00, (5, 5, 16)),
    (0.22, (36, 12, 79)),
    (0.45, (120, 28, 109)),
    (0.68, (207, 68, 70)),
    (0.86, (248, 148, 65)),
    (1.00, (252, 253, 191)),
]


def _db_to_rgb(db_val: float) -> tuple[int, int, int]:
    t = max(0.0, min(1.0, (db_val + 100.0) / 100.0))
    for i in range(len(_MAGMA_STOPS) - 1):
        t0, c0 = _MAGMA_STOPS[i]
        t1, c1 = _MAGMA_STOPS[i + 1]
        if t <= t1:
            alpha = (t - t0) / max(1e-6, t1 - t0)
            return (
                int(c0[0] + alpha * (c1[0] - c0[0])),
                int(c0[1] + alpha * (c1[1] - c0[1])),
                int(c0[2] + alpha * (c1[2] - c0[2])),
            )
    return _MAGMA_STOPS[-1][1]


def _fmt_duration(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    m, s = divmod(total, 60)
    return f"{m}:{s:02d}"


def render_spectrogram(
    report: FlacCheckReport,
    *,
    width: int | None = None,
    height: int | None = None,
) -> Text:
    """Render `FlacCheckReport.spectrogram_db` as a labeled true-color half-block spectrogram."""
    grid = report.spectrogram_db
    if not grid or not grid[0]:
        return Text("Spektrogram není k dispozici.", style="dim yellow")

    freq_rows = len(grid)
    cols = len(grid[0])
    if width is not None and width < cols:
        cols = width
    if height is not None and height * 2 < freq_rows:
        freq_rows = height * 2

    # Ensure even number of frequency rows for half-block pairs
    if freq_rows % 2 != 0:
        freq_rows -= 1
    char_rows = max(1, freq_rows // 2)

    cutoff_ratio = max(0.0, min(1.0, report.cutoff_hz / max(1.0, report.max_freq_hz)))
    cutoff_char_row = int(round((1.0 - cutoff_ratio) * max(0, char_rows - 1)))

    out = Text()
    for cr in range(char_rows):
        # Top of chart = highest frequency (index freq_rows - 1)
        top_idx = freq_rows - 1 - (cr * 2)
        bot_idx = max(0, top_idx - 1)
        freq_top_khz = (top_idx / max(1, freq_rows - 1)) * (report.max_freq_hz / 1000.0)

        if cr == 0 or cr == char_rows - 1 or cr in {char_rows // 4, char_rows // 2, (3 * char_rows) // 4}:
            tick = f"{freq_top_khz:4.1f}k │"
        else:
            tick = "      │"
        out.append(tick, style="bold #8b949e")

        for c in range(cols):
            r1, g1, b1 = _db_to_rgb(grid[top_idx][c])
            r2, g2, b2 = _db_to_rgb(grid[bot_idx][c])
            out.append("▀", style=f"rgb({r1},{g1},{b1}) on rgb({r2},{g2},{b2})")

        if cr == cutoff_char_row:
            out.append(f" ◄ {report.cutoff_hz / 1000.0:.1f} kHz", style="bold cyan")
        out.append("\n")

    # Bottom time axis
    dur = report.specs.duration_s
    out.append("      └" + "─" * cols + "\n", style="#8b949e")
    t_start = "0:00"
    t_mid = _fmt_duration(dur / 2.0)
    t_end = _fmt_duration(dur)
    pad_left = max(1, cols // 2 - len(t_start) - len(t_mid) // 2)
    pad_right = max(1, cols - len(t_start) - pad_left - len(t_mid) - len(t_end))
    out.append(
        "       " + t_start + (" " * pad_left) + t_mid + (" " * pad_right) + t_end + "\n",
        style="#8b949e",
    )

    # Color scale legend
    out.append("       -100 dB ", style="dim")
    for step in range(20):
        db = -100.0 + (step / 19.0) * 100.0
        r, g, b = _db_to_rgb(db)
        out.append("▄", style=f"rgb({r},{g},{b})")
    out.append(
        f" 0 dB   |  Nyquist: {report.nyquist_hz / 1000.0:.1f} kHz  |  Cutoff: {report.cutoff_hz / 1000.0:.1f} kHz",
        style="bold #c9d1d9",
    )
    return out
