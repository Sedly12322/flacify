"""Modal dialogs for folder selection and enlarged album cover preview."""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

from textual import on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, DirectoryTree, Input, Label, Static

from flacify.tui.cover_art import get_cover_info
from flacify.tui.image_widget import (
    AlbumCoverWidget,
    compute_square_cell_width,
    get_graphics_protocol_label,
    open_cover_externally,
)


class DirOnlyTree(DirectoryTree):
    """DirectoryTree showing only folders (hides files and hidden dotfiles)."""

    def filter_paths(self, paths: Iterable[Path]) -> Iterable[Path]:
        return [p for p in paths if p.is_dir() and not p.name.startswith(".")]


class FolderPickerModal(ModalScreen[Path | None]):
    """Interactive modal for choosing a target folder on disk."""

    BINDINGS = [
        Binding("escape", "cancel", "Zrušit"),
    ]

    def __init__(self, initial_path: Path, title: str = "Vybrat cílovou složku") -> None:
        super().__init__()
        resolved = initial_path.expanduser()
        if not resolved.is_absolute():
            resolved = Path.cwd() / resolved
        self.initial_path = resolved
        self.modal_title = title

    def compose(self) -> ComposeResult:
        start_root = self.initial_path if self.initial_path.exists() else Path.home()
        if not start_root.exists():
            start_root = Path("/")
        with Vertical(id="folder-modal-box"):
            yield Label(self.modal_title, classes="modal-title")
            yield Input(value=str(self.initial_path), id="folder-picker-input")
            with Horizontal(classes="preset-row"):
                yield Button("~/Hudba", id="modal-preset-hudba")
                yield Button("~/Music", id="modal-preset-music")
                yield Button("./Hudba", id="modal-preset-local")
                yield Button("Domů (~)", id="modal-preset-home")
            yield DirOnlyTree(str(start_root.parent if start_root != start_root.parent else start_root), id="folder-picker-tree")
            with Horizontal(classes="modal-actions"):
                yield Button("Potvrdit složku", id="folder-confirm-btn", variant="success")
                yield Button("Zrušit", id="folder-cancel-btn", variant="error")

    @on(DirectoryTree.DirectorySelected, "#folder-picker-tree")
    def _on_dir_selected(self, event: DirectoryTree.DirectorySelected) -> None:
        self.query_one("#folder-picker-input", Input).value = str(event.path)

    @on(Button.Pressed, "#modal-preset-hudba")
    def _preset_hudba(self) -> None:
        self.query_one("#folder-picker-input", Input).value = str(Path.home() / "Hudba")

    @on(Button.Pressed, "#modal-preset-music")
    def _preset_music(self) -> None:
        self.query_one("#folder-picker-input", Input).value = str(Path.home() / "Music")

    @on(Button.Pressed, "#modal-preset-local")
    def _preset_local(self) -> None:
        self.query_one("#folder-picker-input", Input).value = str(Path.cwd() / "Hudba")

    @on(Button.Pressed, "#modal-preset-home")
    def _preset_home(self) -> None:
        self.query_one("#folder-picker-input", Input).value = str(Path.home())

    @on(Button.Pressed, "#folder-confirm-btn")
    def _confirm(self) -> None:
        raw = self.query_one("#folder-picker-input", Input).value.strip()
        if not raw:
            self.dismiss(None)
            return
        self.dismiss(Path(raw).expanduser())

    @on(Input.Submitted, "#folder-picker-input")
    def _submit(self) -> None:
        self._confirm()

    @on(Button.Pressed, "#folder-cancel-btn")
    def action_cancel(self) -> None:
        self.dismiss(None)


class CoverZoomModal(ModalScreen[None]):
    """Large high-resolution album cover art modal preview."""

    BINDINGS = [
        Binding("escape", "close", "Zavřít"),
        Binding("v", "close", "Zavřít"),
        Binding("q", "close", "Zavřít"),
    ]

    def __init__(
        self,
        image_bytes: bytes | None,
        *,
        artist: str,
        album: str,
        year: str | None = None,
    ) -> None:
        super().__init__()
        self.image_bytes = image_bytes
        self.artist = artist
        self.album = album
        self.year = year

    def compose(self) -> ComposeResult:
        info = get_cover_info(self.image_bytes)
        res_info = f"{info[0]}×{info[1]} {info[2]}" if info else "Bez obrázku"
        year_part = f" ({self.year})" if self.year else ""
        gfx_label = get_graphics_protocol_label()
        caption = (
            f"[bold cyan]{self.album}[/bold cyan] — {self.artist}{year_part} • "
            f"{res_info} • {gfx_label}"
        )

        # Clamp size cleanly to terminal viewport keeping true 1:1 square proportions
        term_w = self.app.size.width if self.app else 120
        term_h = self.app.size.height if self.app else 38
        art_h = min(18, max(10, term_h - 16))
        art_w = min(compute_square_cell_width(art_h), max(20, term_w - 28))

        with Vertical(id="cover-modal-box"):
            cover_widget = AlbumCoverWidget(
                width=art_w,
                height=art_h,
                framed=True,
                id="cover-zoom-art",
            )
            cover_widget.set_cover(
                self.image_bytes,
                title=self.album[:40],
                subtitle=res_info,
            )
            yield cover_widget
            yield Static(caption, id="cover-zoom-caption")
            with Horizontal(classes="modal-actions"):
                if self.image_bytes:
                    yield Button("Otevřít v prohlížeči", id="cover-open-ext-btn")
                yield Button("Zavřít [Esc]", id="cover-zoom-close-btn", variant="primary")

    @on(Button.Pressed, "#cover-open-ext-btn")
    def _open_external(self) -> None:
        if not self.image_bytes:
            return
        try:
            saved = open_cover_externally(self.image_bytes, title=f"{self.artist}-{self.album}")
            self.app.notify(f"Otevřeno externě: {saved.name}", severity="information")
        except Exception as exc:
            self.app.notify(f"Nepodařilo se otevřít prohlížeč obrázků: {exc}", severity="warning")

    @on(Button.Pressed, "#cover-zoom-close-btn")
    def action_close(self) -> None:
        self.dismiss(None)
