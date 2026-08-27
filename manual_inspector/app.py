from __future__ import annotations

import logging
import os
import queue
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Callable, TypeVar
from uuid import uuid4

try:
    from PIL import Image, ImageTk, UnidentifiedImageError
except ImportError as error:  # pragma: no cover - shown to packaged/source users
    raise SystemExit(
        "Pillow is required to display OCT images. Install dependencies with: "
        "python -m pip install -r requirements.txt"
    ) from error

from . import __version__
from .core import DEFAULT_EXTENSIONS, InspectionSession, discover_image_groups

BG = "#f4f6f8"
PANEL = "#ffffff"
TEXT = "#18212b"
MUTED = "#637083"
KEEP = "#19734a"
KEEP_BG = "#e6f4ed"
REJECT = "#b42318"
REJECT_BG = "#fdebea"
BORDER = "#cbd3dc"
SCIENTIFIC_GRAYSCALE_MODES = {"I", "F", "I;16", "I;16B", "I;16L", "I;16N"}
ZOOM_WIDTHS = (150, 180, 220, 270, 330, 400, 480)
FIT_WIDTH_ZOOM = len(ZOOM_WIDTHS)
TaskResult = TypeVar("TaskResult")


def calculate_grid_layout(width: int, frame_count: int, desired_width: int) -> tuple[int, int, int]:
    usable_width = max(320, width)
    columns = max(1, min(frame_count, (usable_width - 16) // (desired_width + 12)))
    tile_width = max(120, (usable_width - 16 - (columns - 1) * 12) // columns)
    image_height = max(100, int((tile_width - 16) * 0.58))
    return columns, tile_width, image_height


def scale_preview_to_target(preview: Image.Image, target_size: tuple[int, int]) -> Image.Image:
    """Scale a decoded preview to the largest size that fits the display area."""
    target_width, target_height = target_size
    scale = min(target_width / preview.width, target_height / preview.height)
    display_size = (
        max(1, round(preview.width * scale)),
        max(1, round(preview.height * scale)),
    )
    if display_size == preview.size:
        return preview
    return preview.resize(display_size, Image.Resampling.LANCZOS)


def create_display_preview(path: Path, target_size: tuple[int, int]) -> Image.Image:
    """Decode one image and return a small Tk-compatible preview.

    Scientific grayscale images are mapped from their native unsigned 16-bit
    range to 8-bit for display only. The source file is never modified.
    """
    with Image.open(path) as source:
        return create_preview_from_image(source, target_size)


def create_preview_from_image(source: Image.Image, target_size: tuple[int, int]) -> Image.Image:
    if source.mode in SCIENTIFIC_GRAYSCALE_MODES:
        working = source.convert("I") if source.mode.startswith("I;16") else source.copy()
        working.thumbnail(target_size, Image.Resampling.LANCZOS)
        return working.point(lambda value: value / 257).convert("L")
    if source.mode in {"1", "L", "LA", "P"}:
        preview = source.convert("L")
    else:
        preview = source.convert("RGB")
    preview.thumbnail(target_size, Image.Resampling.LANCZOS)
    return preview


def create_cropped_display_preview(
    path: Path,
    left_pixels: int,
    target_size: tuple[int, int],
) -> Image.Image:
    with Image.open(path) as source:
        if left_pixels < 0 or left_pixels >= source.width:
            raise ValueError(
                f"Crop must be between 0 and {source.width - 1} px for {path.name}."
            )
        cropped = source.crop((left_pixels, 0, source.width, source.height))
        return create_preview_from_image(cropped, target_size)


def crop_image_left_in_place(path: Path, left_pixels: int) -> None:
    """Atomically overwrite one image after removing pixels from its left edge."""
    temporary = path.with_name(f".{path.stem}.crop-{uuid4().hex}.tmp{path.suffix}")
    try:
        with Image.open(path) as source:
            if left_pixels < 0 or left_pixels >= source.width:
                raise ValueError(
                    f"Crop must be between 0 and {source.width - 1} px for {path.name}."
                )
            source_format = source.format
            save_options = {
                key: source.info[key]
                for key in ("dpi", "icc_profile")
                if key in source.info
            }
            if source_format == "PNG" and "transparency" in source.info:
                save_options["transparency"] = source.info["transparency"]
            if source_format == "TIFF" and "compression" in source.info:
                save_options["compression"] = source.info["compression"]
            cropped = source.crop((left_pixels, 0, source.width, source.height))
            cropped.load()
            cropped.save(temporary, format=source_format, **save_options)
        os.replace(temporary, path)
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


class ScrollableFrame(ttk.Frame):
    def __init__(self, parent: tk.Misc) -> None:
        super().__init__(parent)
        self.canvas = tk.Canvas(self, background=BG, highlightthickness=0)
        self.scrollbar = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview)
        self.content = ttk.Frame(self.canvas, style="Workspace.TFrame")
        self.window_id = self.canvas.create_window((0, 0), window=self.content, anchor="nw")
        self.canvas.configure(yscrollcommand=self.scrollbar.set)
        self.canvas.pack(side="left", fill="both", expand=True)
        self.scrollbar.pack(side="right", fill="y")
        self.content.bind("<Configure>", self._update_scroll_region)
        self.canvas.bind("<Configure>", self._resize_content)
        self.canvas.bind_all("<MouseWheel>", self._on_mousewheel)

    def destroy(self) -> None:
        self.canvas.unbind_all("<MouseWheel>")
        super().destroy()

    def _update_scroll_region(self, _event: tk.Event[tk.Misc]) -> None:
        self.canvas.configure(scrollregion=self.canvas.bbox("all"))

    def _resize_content(self, event: tk.Event[tk.Misc]) -> None:
        self.canvas.itemconfigure(self.window_id, width=event.width)

    def _on_mousewheel(self, event: tk.Event[tk.Misc]) -> None:
        self.canvas.yview_scroll(int(-event.delta / 120), "units")

    def scroll_to_top(self) -> None:
        self.canvas.yview_moveto(0)


class FrameTile(tk.Frame):
    def __init__(
        self,
        parent: tk.Misc,
        image_path: Path,
        filename: str,
        status: str,
        target_size: tuple[int, int],
        command: Callable[[], None],
        error_callback: Callable[[Path, Exception], None] | None = None,
        preview_loader: Callable[[Path, tuple[int, int]], Image.Image] | None = None,
    ) -> None:
        super().__init__(parent, background=PANEL, highlightthickness=3, cursor="hand2")
        self.command = command
        self.error_callback = error_callback
        self.preview_loader = preview_loader
        self.image_ref: ImageTk.PhotoImage | None = None
        self.filename = filename
        self.image_label = tk.Label(self, background="#111820", cursor="hand2", anchor="center")
        self.image_label.pack(fill="both", expand=True, padx=5, pady=5)
        self.status_label = tk.Label(
            self,
            font=("Segoe UI Semibold", 9),
            padx=7,
            pady=2,
            cursor="hand2",
        )
        self.status_label.place(relx=1.0, rely=1.0, x=-10, y=-10, anchor="se")
        for widget in (self, self.image_label, self.status_label):
            widget.bind("<Button-1>", self._clicked)
        self._load_image(image_path, target_size)
        self.set_status(status)

    def _load_image(self, path: Path, target_size: tuple[int, int]) -> None:
        try:
            if self.preview_loader is None:
                preview = create_display_preview(path, target_size)
            else:
                preview = self.preview_loader(path, target_size).copy()
            preview = scale_preview_to_target(preview, target_size)
            self.image_ref = ImageTk.PhotoImage(preview)
            self.image_label.configure(image=self.image_ref, width=target_size[0], height=target_size[1])
        except (OSError, ValueError, TypeError, UnidentifiedImageError) as error:
            if self.error_callback is not None:
                self.error_callback(path, error)
            detail = str(error).strip() or type(error).__name__
            if len(detail) > 90:
                detail = detail[:87] + "..."
            self.image_label.configure(
                text=f"Unable to display image\n{detail}",
                foreground="#ffffff",
                font=("Segoe UI Semibold", 11),
                wraplength=max(180, target_size[0] - 30),
                width=max(20, target_size[0] // 10),
                height=max(8, target_size[1] // 20),
            )

    def _clicked(self, _event: tk.Event[tk.Misc]) -> None:
        self.command()

    def set_status(self, status: str) -> None:
        if status == "keep":
            color, fill, label = KEEP, KEEP_BG, "KEEP"
        else:
            color, fill, label = REJECT, REJECT_BG, "REJECT"
        self.configure(highlightbackground=color, highlightcolor=color)
        self.status_label.configure(text=label, foreground=color, background=fill)


class ManualInspectorApp:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title(f"Manual Inspector {__version__}")
        self.root.geometry("1380x900")
        self.root.minsize(900, 650)
        self.root.configure(background=BG)
        self.root.protocol("WM_DELETE_WINDOW", self._close)
        self.session: InspectionSession | None = None
        self.current_index = 0
        self.tiles: list[FrameTile] = []
        self._resize_job: str | None = None
        self._rendered_width = 0
        self.zoom_index = 3
        self._busy = False
        self._preview_cache_index: int | None = None
        self._preview_cache: dict[Path, Image.Image] = {}
        self._configure_styles()
        self._show_setup()

    def _configure_styles(self) -> None:
        style = ttk.Style()
        if "vista" in style.theme_names():
            style.theme_use("vista")
        style.configure("Workspace.TFrame", background=BG)
        style.configure("Panel.TFrame", background=PANEL)
        style.configure("Title.TLabel", background=PANEL, foreground=TEXT, font=("Segoe UI Semibold", 16))
        style.configure("Heading.TLabel", background=BG, foreground=TEXT, font=("Segoe UI Semibold", 15))
        style.configure("Body.TLabel", background=PANEL, foreground=TEXT, font=("Segoe UI", 10))
        style.configure("Muted.TLabel", background=PANEL, foreground=MUTED, font=("Segoe UI", 9))
        style.configure("Primary.TButton", font=("Segoe UI Semibold", 10), padding=(14, 8))
        style.configure("Nav.TButton", font=("Segoe UI", 10), padding=(12, 7))
        style.configure("Reject.TButton", foreground=REJECT, font=("Segoe UI Semibold", 10), padding=(12, 7))

    def _clear_root(self) -> None:
        for child in self.root.winfo_children():
            child.destroy()

    def _show_setup(self) -> None:
        self._clear_root()
        self._unbind_inspector_hotkeys()
        shell = ttk.Frame(self.root, style="Workspace.TFrame", padding=32)
        shell.pack(fill="both", expand=True)
        panel = ttk.Frame(shell, style="Panel.TFrame", padding=28)
        panel.place(relx=0.5, rely=0.48, anchor="center", width=780)
        ttk.Label(panel, text="Manual Inspector", style="Title.TLabel").pack(anchor="w")
        ttk.Label(
            panel,
            text="Select the raw OCT source and a separate destination for accepted frames.",
            style="Muted.TLabel",
        ).pack(anchor="w", pady=(4, 24))

        self.input_var = tk.StringVar()
        self.output_var = tk.StringVar()
        self.extensions_var = tk.StringVar(value=", ".join(DEFAULT_EXTENSIONS))
        self.crop_left_var = tk.StringVar(value="20")
        self._path_row(panel, "Input root", self.input_var, self._choose_input)
        self._path_row(panel, "Output root", self.output_var, self._choose_output)
        ttk.Label(panel, text="Supported extensions", style="Body.TLabel").pack(anchor="w", pady=(8, 5))
        ttk.Entry(panel, textvariable=self.extensions_var, font=("Segoe UI", 10)).pack(fill="x", ipady=5)
        ttk.Label(panel, text="Crop from left edge (pixels)", style="Body.TLabel").pack(
            anchor="w", pady=(15, 5)
        )
        crop_row = ttk.Frame(panel, style="Panel.TFrame")
        crop_row.pack(fill="x")
        ttk.Entry(
            crop_row,
            textvariable=self.crop_left_var,
            font=("Segoe UI", 10),
            width=10,
        ).pack(side="left", ipady=5)
        ttk.Label(
            crop_row,
            text="Preview first, then confirm to overwrite all discovered raw frames.",
            style="Muted.TLabel",
        ).pack(side="left", padx=(10, 0))
        button_row = ttk.Frame(panel, style="Panel.TFrame")
        button_row.pack(fill="x", pady=(26, 0))
        ttk.Button(button_row, text="Preview crop...", command=self._preview_crop).pack(side="left")
        ttk.Button(
            button_row,
            text="Start without cropping",
            style="Primary.TButton",
            command=self._start,
        ).pack(side="right")

    def _path_row(self, parent: ttk.Frame, label: str, variable: tk.StringVar, command: object) -> None:
        ttk.Label(parent, text=label, style="Body.TLabel").pack(anchor="w", pady=(0, 5))
        row = ttk.Frame(parent, style="Panel.TFrame")
        row.pack(fill="x", pady=(0, 15))
        ttk.Entry(row, textvariable=variable, font=("Segoe UI", 10)).pack(side="left", fill="x", expand=True, ipady=5)
        ttk.Button(row, text="Browse...", command=command).pack(side="left", padx=(8, 0))

    def _choose_input(self) -> None:
        selected = filedialog.askdirectory(title="Select input root")
        if selected:
            self.input_var.set(selected)

    def _choose_output(self) -> None:
        selected = filedialog.askdirectory(title="Select output root", mustexist=False)
        if selected:
            self.output_var.set(selected)

    def _create_setup_session(self) -> InspectionSession:
        extensions = [item.strip() for item in self.extensions_var.get().replace(";", ",").split(",")]
        return InspectionSession(Path(self.input_var.get()), Path(self.output_var.get()), extensions)

    def _crop_left_pixels(self) -> int:
        try:
            pixels = int(self.crop_left_var.get().strip())
        except ValueError as error:
            raise ValueError("Left crop must be a whole number of pixels.") from error
        if pixels < 0:
            raise ValueError("Left crop cannot be negative.")
        return pixels

    def _start(self, restore_previous: bool = True) -> None:
        try:
            session = self._create_setup_session()
        except (OSError, ValueError) as error:
            messagebox.showerror("Cannot start inspection", str(error), parent=self.root)
            return
        maximum_preview_width = max(ZOOM_WIDTHS[-1], self.root.winfo_screenwidth())

        def load_session(
            progress: Callable[[int, int, str], None],
        ) -> tuple[InspectionSession, int, dict[Path, Image.Image]]:
            try:
                session.discover(progress=progress)
                if not session.acquisitions:
                    raise ValueError("No supported image files were found under the input root.")
                if restore_previous:
                    session.restore()
                session.save()
                first_index = session.first_incomplete_index()
                acquisition = session.acquisitions[first_index]
                previews: dict[Path, Image.Image] = {}
                total_frames = len(acquisition.frames)
                maximum_width = maximum_preview_width
                for frame_index, frame in enumerate(acquisition.frames, start=1):
                    progress(
                        frame_index - 1,
                        total_frames,
                        f"Preparing preview {frame_index} / {total_frames}",
                    )
                    path = Path(frame.source_path)
                    try:
                        previews[path] = create_display_preview(
                            path, (maximum_width, int(maximum_width * 0.58))
                        )
                    except (OSError, ValueError, TypeError, UnidentifiedImageError) as error:
                        session.log(logging.ERROR, "Preview decode failed for %s: %s", path, error)
                    progress(
                        frame_index,
                        total_frames,
                        f"Prepared {frame_index} / {total_frames} previews",
                    )
                return session, first_index, previews
            except Exception:
                session.close()
                raise

        def session_loaded(
            result: tuple[InspectionSession, int, dict[Path, Image.Image]],
        ) -> None:
            loaded_session, first_index, previews = result
            self.session = loaded_session
            self.current_index = first_index
            self._preview_cache_index = first_index
            self._preview_cache = previews
            self._show_inspector()

        self._run_background_task("Loading dataset", load_session, session_loaded)

    def _preview_crop(self) -> None:
        try:
            session = self._create_setup_session()
            left_pixels = self._crop_left_pixels()
            groups, _skipped = discover_image_groups(session.input_root, session.extensions)
        except (OSError, ValueError) as error:
            messagebox.showerror("Cannot preview crop", str(error), parent=self.root)
            return
        if not groups:
            messagebox.showerror(
                "Cannot preview crop",
                "No supported image files were found under the input root.",
                parent=self.root,
            )
            return

        first_folder, first_paths = groups[0]

        def prepare_preview(
            progress: Callable[[int, int, str], None],
        ) -> list[Image.Image]:
            previews: list[Image.Image] = []
            total = len(first_paths)
            for index, path in enumerate(first_paths, start=1):
                progress(index - 1, total, f"Previewing {path.name}")
                previews.append(
                    create_cropped_display_preview(path, left_pixels, (360, 210))
                )
                progress(index, total, f"Prepared {index} / {total} previews")
            return previews

        def preview_ready(previews: list[Image.Image]) -> None:
            self._show_crop_preview(groups, first_folder, left_pixels, previews)

        self._run_background_task("Preparing crop preview", prepare_preview, preview_ready)

    def _show_crop_preview(
        self,
        groups: list[tuple[Path, list[Path]]],
        first_folder: Path,
        left_pixels: int,
        previews: list[Image.Image],
    ) -> None:
        total_frames = sum(len(paths) for _folder, paths in groups)
        dialog = tk.Toplevel(self.root)
        dialog.title("Crop preview")
        dialog.transient(self.root)
        dialog.geometry("1120x760")
        dialog.minsize(760, 520)
        dialog.configure(background=BG)

        header = ttk.Frame(dialog, style="Panel.TFrame", padding=(18, 14))
        header.pack(fill="x")
        ttk.Label(header, text=f"Crop {left_pixels} px from the left", style="Title.TLabel").pack(anchor="w")
        relative = first_folder.relative_to(Path(self.input_var.get()).expanduser().resolve())
        relative_text = relative.as_posix() if relative.parts else "."
        ttk.Label(
            header,
            text=(
                f"Previewing first acquisition: {relative_text} ({len(previews)} frames). "
                f"Confirmation will overwrite {total_frames} frames in {len(groups)} acquisition folders."
            ),
            style="Muted.TLabel",
        ).pack(anchor="w", pady=(4, 0))

        scroller = ScrollableFrame(dialog)
        scroller.pack(fill="both", expand=True)
        columns = max(1, min(3, len(previews)))
        for column in range(columns):
            scroller.content.columnconfigure(column, weight=1, uniform="crop-preview")
        photo_refs: list[ImageTk.PhotoImage] = []
        for index, preview in enumerate(previews):
            display = scale_preview_to_target(preview, (340, 198))
            photo = ImageTk.PhotoImage(display)
            photo_refs.append(photo)
            tile = tk.Frame(scroller.content, background=PANEL, highlightthickness=2, highlightbackground=BORDER)
            tile.grid(row=index // columns, column=index % columns, padx=6, pady=6, sticky="nsew")
            tk.Label(tile, image=photo, background="#111820", anchor="center").pack(
                fill="both", expand=True, padx=5, pady=5
            )
        dialog.preview_photo_refs = photo_refs  # type: ignore[attr-defined]

        footer = ttk.Frame(dialog, style="Panel.TFrame", padding=(18, 12))
        footer.pack(fill="x")

        def apply_crop() -> None:
            if left_pixels == 0:
                dialog.destroy()
                self._start(restore_previous=True)
                return
            confirmed = messagebox.askyesno(
                "Overwrite source images",
                f"Permanently remove {left_pixels} pixels from the left side of {total_frames} raw frames "
                f"under:\n\n{self.input_var.get()}\n\n"
                "This resets prior inspection progress for this run and cannot be undone by the inspector. Continue?",
                parent=dialog,
            )
            if not confirmed:
                return
            dialog.destroy()
            self._apply_crop_and_start(groups, left_pixels)

        ttk.Button(footer, text="Cancel", command=dialog.destroy).pack(side="right")
        ttk.Button(
            footer,
            text="OK — crop files and start",
            style="Primary.TButton",
            command=apply_crop,
        ).pack(side="right", padx=(0, 8))
        dialog.protocol("WM_DELETE_WINDOW", dialog.destroy)
        dialog.grab_set()

    def _apply_crop_and_start(
        self,
        groups: list[tuple[Path, list[Path]]],
        left_pixels: int,
    ) -> None:
        paths = [path for _folder, group_paths in groups for path in group_paths]

        def crop_all(progress: Callable[[int, int, str], None]) -> int:
            total = len(paths)
            combined_total = total * 2
            for index, path in enumerate(paths, start=1):
                progress(index - 1, combined_total, f"Checking {path.name}")
                try:
                    with Image.open(path) as source:
                        if left_pixels >= source.width:
                            raise ValueError(
                                f"{path.name} is only {source.width} px wide and cannot be cropped by {left_pixels} px."
                            )
                        source.verify()
                except (OSError, ValueError, UnidentifiedImageError) as error:
                    raise ValueError(f"Crop validation failed for {path}: {error}") from error
                progress(index, combined_total, f"Checked {index} / {total} images")

            for index, path in enumerate(paths, start=1):
                progress(total + index - 1, combined_total, f"Cropping {path.name}")
                try:
                    crop_image_left_in_place(path, left_pixels)
                except (OSError, ValueError, TypeError, UnidentifiedImageError) as error:
                    raise OSError(
                        f"Cropping stopped at {path}. Earlier files may already have been cropped. {error}"
                    ) from error
                progress(total + index, combined_total, f"Cropped {index} / {total} images")
            return total

        def crop_finished(_count: int) -> None:
            self._start(restore_previous=False)

        self._run_background_task("Cropping source images", crop_all, crop_finished)

    def _run_background_task(
        self,
        title: str,
        worker: Callable[[Callable[[int, int, str], None]], TaskResult],
        on_success: Callable[[TaskResult], None],
    ) -> None:
        if self._busy:
            return
        self._busy = True
        events: queue.Queue[tuple[str, object]] = queue.Queue()
        dialog = tk.Toplevel(self.root)
        dialog.title(title)
        dialog.transient(self.root)
        dialog.resizable(False, False)
        dialog.protocol("WM_DELETE_WINDOW", lambda: None)
        panel = ttk.Frame(dialog, style="Panel.TFrame", padding=22)
        panel.pack(fill="both", expand=True)
        status_var = tk.StringVar(value="Scanning folders...")
        ttk.Label(panel, textvariable=status_var, style="Body.TLabel", width=58).pack(anchor="w")
        progress_bar = ttk.Progressbar(panel, mode="indeterminate", length=500)
        progress_bar.pack(fill="x", pady=(12, 0))
        progress_bar.start(12)
        dialog.update_idletasks()
        x = self.root.winfo_rootx() + max(0, (self.root.winfo_width() - dialog.winfo_width()) // 2)
        y = self.root.winfo_rooty() + max(0, (self.root.winfo_height() - dialog.winfo_height()) // 2)
        dialog.geometry(f"+{x}+{y}")
        dialog.grab_set()

        def report(current: int, total: int, text: str) -> None:
            events.put(("progress", (current, total, text)))

        def execute() -> None:
            try:
                events.put(("result", worker(report)))
            except Exception as error:
                events.put(("error", error))

        threading.Thread(target=execute, daemon=True).start()

        def poll() -> None:
            finished = False
            while True:
                try:
                    event_type, payload = events.get_nowait()
                except queue.Empty:
                    break
                if event_type == "progress":
                    current, total, text = payload  # type: ignore[misc]
                    if str(progress_bar.cget("mode")) != "determinate":
                        progress_bar.stop()
                        progress_bar.configure(mode="determinate")
                    progress_bar.configure(maximum=max(1, total), value=current)
                    percentage = int(current * 100 / total) if total else 0
                    status_var.set(f"{text} ({percentage}%)")
                elif event_type == "result":
                    finished = True
                    dialog.grab_release()
                    dialog.destroy()
                    self._busy = False
                    on_success(payload)  # type: ignore[arg-type]
                else:
                    finished = True
                    dialog.grab_release()
                    dialog.destroy()
                    self._busy = False
                    messagebox.showerror(title, str(payload), parent=self.root)
            if not finished and dialog.winfo_exists():
                self.root.after(50, poll)

        self.root.after(50, poll)

    def _show_inspector(self) -> None:
        self._clear_root()
        header = ttk.Frame(self.root, style="Panel.TFrame", padding=(22, 14))
        header.pack(fill="x")
        title_group = ttk.Frame(header, style="Panel.TFrame")
        title_group.pack(side="left", fill="x", expand=True)
        self.patient_label = ttk.Label(title_group, style="Title.TLabel")
        self.patient_label.pack(anchor="w")
        self.path_label = ttk.Label(title_group, style="Muted.TLabel")
        self.path_label.pack(anchor="w", pady=(2, 0))
        self.summary_label = ttk.Label(title_group, style="Muted.TLabel")
        self.summary_label.pack(anchor="w", pady=(2, 0))
        self.progress_label = ttk.Label(header, style="Body.TLabel")
        self.progress_label.pack(side="right")
        zoom_group = ttk.Frame(header, style="Panel.TFrame")
        zoom_group.pack(side="right", padx=(0, 20))
        self.zoom_out_button = ttk.Button(zoom_group, text="-", width=3, command=self._zoom_out)
        self.zoom_out_button.pack(side="left")
        self.zoom_label = ttk.Label(zoom_group, style="Body.TLabel", width=11, anchor="center")
        self.zoom_label.pack(side="left", padx=5)
        self.zoom_in_button = ttk.Button(zoom_group, text="+", width=3, command=self._zoom_in)
        self.zoom_in_button.pack(side="left")

        self.scroller = ScrollableFrame(self.root)
        self.scroller.pack(fill="both", expand=True)
        self.grid_frame = self.scroller.content
        self._grid_column_count = 0
        self.scroller.canvas.bind("<Configure>", self._on_workspace_resize, add="+")

        footer = ttk.Frame(self.root, style="Panel.TFrame", padding=(22, 12))
        footer.pack(fill="x")
        action_row = ttk.Frame(footer, style="Panel.TFrame")
        action_row.pack(fill="x")
        self.delete_averages_button = ttk.Button(
            action_row,
            text="Delete generated averages",
            style="Reject.TButton",
            command=self._delete_generated_averages,
        )
        self.delete_averages_button.pack(side="left")
        self.reject_set_button = ttk.Button(
            action_row,
            text="Reject current set (R)",
            style="Reject.TButton",
            command=self._reject_current_set,
        )
        self.reject_set_button.pack(side="left", padx=8)
        self.save_close_button = ttk.Button(
            action_row,
            text="Save current progress and close",
            style="Nav.TButton",
            command=self._save_and_close,
        )
        self.save_close_button.pack(side="right")

        nav_row = ttk.Frame(footer, style="Panel.TFrame")
        nav_row.pack(fill="x", pady=(8, 0))
        self.back_button = ttk.Button(nav_row, text="Previous (N)", style="Nav.TButton", command=self._previous)
        self.back_button.pack(side="left")
        ttk.Button(nav_row, text="Setup", style="Nav.TButton", command=self._return_to_setup).pack(side="left", padx=8)
        self.finish_button = ttk.Button(nav_row, text="Finish", style="Primary.TButton", command=self._finish)
        self.finish_button.pack(side="right", padx=(8, 0))
        self.next_button = ttk.Button(nav_row, text="Next (M)", style="Nav.TButton", command=self._next)
        self.next_button.pack(side="right", padx=(8, 0))
        self.root.bind("<Left>", lambda _event: self._previous())
        self.root.bind("<Right>", lambda _event: self._next())
        self._bind_inspector_hotkeys()
        self._render_acquisition(force=True)

    def _bind_inspector_hotkeys(self) -> None:
        actions = {
            "n": self._previous,
            "N": self._previous,
            "m": self._next,
            "M": self._next,
            "r": self._reject_current_set,
            "R": self._reject_current_set,
        }
        for key, action in actions.items():
            self.root.bind(f"<KeyPress-{key}>", lambda _event, callback=action: callback())

    def _unbind_inspector_hotkeys(self) -> None:
        for key in ("n", "N", "m", "M", "r", "R"):
            self.root.unbind(f"<KeyPress-{key}>")

    def _on_workspace_resize(self, event: tk.Event[tk.Misc]) -> None:
        if abs(event.width - self._rendered_width) < 8:
            return
        if self._resize_job:
            self.root.after_cancel(self._resize_job)
        self._resize_job = self.root.after(180, lambda: self._render_acquisition(force=False))

    def _layout(self) -> tuple[int, int, int]:
        width = self.scroller.canvas.winfo_width()
        frame_count = len(self.session.acquisitions[self.current_index].frames)  # type: ignore[union-attr]
        desired_width = width if self.zoom_index == FIT_WIDTH_ZOOM else ZOOM_WIDTHS[self.zoom_index]
        return calculate_grid_layout(width, frame_count, desired_width)

    def _zoom_out(self) -> None:
        if self.zoom_index == 0:
            return
        self.zoom_index -= 1
        self._render_acquisition(force=True)

    def _zoom_in(self) -> None:
        if self.zoom_index >= FIT_WIDTH_ZOOM:
            return
        self.zoom_index += 1
        self._render_acquisition(force=True)

    def _render_acquisition(self, force: bool = False) -> None:
        if self.session is None:
            return
        self._resize_job = None
        width = self.scroller.canvas.winfo_width()
        if not force and abs(width - self._rendered_width) < 8:
            return
        self._rendered_width = width
        if self._preview_cache_index != self.current_index:
            self._preview_cache.clear()
            self._preview_cache_index = self.current_index
        for child in self.grid_frame.winfo_children():
            child.destroy()
        for column in range(self._grid_column_count):
            self.grid_frame.columnconfigure(column, weight=0, uniform="")
        acquisition = self.session.acquisitions[self.current_index]
        columns, tile_width, image_height = self._layout()
        self.tiles = []
        for column in range(columns):
            self.grid_frame.columnconfigure(column, weight=1, uniform="frame-column")
        self._grid_column_count = columns
        for index, frame in enumerate(acquisition.frames):
            tile = FrameTile(
                self.grid_frame,
                Path(frame.source_path),
                frame.filename,
                frame.status,
                (tile_width - 16, image_height),
                command=lambda frame_index=index: self._toggle(frame_index),
                error_callback=self._record_preview_error,
                preview_loader=self._load_cached_preview,
            )
            tile.grid(row=index // columns, column=index % columns, padx=6, pady=6, sticky="nsew")
            self.tiles.append(tile)
        self.patient_label.configure(text=f"Patient: {acquisition.patient_name or 'Unknown'}")
        self.path_label.configure(text=acquisition.relative_path)
        self.progress_label.configure(text=f"Folder {self.current_index + 1} / {len(self.session.acquisitions)}")
        zoom_text = "Fit width" if self.zoom_index == FIT_WIDTH_ZOOM else f"{ZOOM_WIDTHS[self.zoom_index]} px"
        self.zoom_label.configure(text=zoom_text)
        self.zoom_out_button.configure(state="normal" if self.zoom_index > 0 else "disabled")
        self.zoom_in_button.configure(state="normal" if self.zoom_index < FIT_WIDTH_ZOOM else "disabled")
        self._update_summary()
        self.back_button.configure(state="normal" if self.current_index > 0 else "disabled")
        self.next_button.configure(state="normal" if self.current_index < len(self.session.acquisitions) - 1 else "disabled")
        self.delete_averages_button.configure(
            state="normal" if self.session.generated_average_files(self.current_index) else "disabled"
        )
        self.scroller.scroll_to_top()

    def _load_cached_preview(self, path: Path, target_size: tuple[int, int]) -> Image.Image:
        cached = self._preview_cache.get(path)
        if cached is None or (cached.width < target_size[0] and cached.height < target_size[1]):
            cached = create_display_preview(path, target_size)
            self._preview_cache[path] = cached
        return cached

    def _record_preview_error(self, path: Path, error: Exception) -> None:
        if self.session is not None:
            self.session.log(logging.ERROR, "Preview decode failed for %s: %s", path, error)

    def _update_summary(self) -> None:
        acquisition = self.session.acquisitions[self.current_index]  # type: ignore[union-attr]
        rejected = sum(frame.status == "reject" for frame in acquisition.frames)
        kept = len(acquisition.frames) - rejected
        self.summary_label.configure(text=f"{len(acquisition.frames)} frames  |  {kept} keep  |  {rejected} reject")

    def _toggle(self, frame_index: int) -> None:
        if self.session is None:
            return
        frame = self.session.acquisitions[self.current_index].frames[frame_index]
        status = "reject" if frame.status == "keep" else "keep"
        self.session.set_status(self.current_index, frame_index, status)
        try:
            self.session.save()
        except OSError as error:
            messagebox.showerror("Could not save decision", str(error), parent=self.root)
        self.tiles[frame_index].set_status(status)
        self._update_summary()

    def _confirm_current(self) -> bool:
        failures = self.session.sync_acquisition(self.current_index)  # type: ignore[union-attr]
        if failures:
            messagebox.showerror(
                "Files could not be synchronized",
                "The folder remains incomplete.\n\n" + "\n".join(failures[:12]),
                parent=self.root,
            )
            return False
        return True

    def _reject_current_set(self) -> None:
        if self.session is None:
            return
        acquisition = self.session.acquisitions[self.current_index]
        confirmed = messagebox.askyesno(
            "Reject current set",
            f"Reject all {len(acquisition.frames)} frames in this acquisition?\n\n"
            "Any accepted copies for this set will be removed from the output.",
            parent=self.root,
        )
        if not confirmed:
            return
        failures = self.session.reject_acquisition(self.current_index)
        if failures:
            messagebox.showerror(
                "Files could not be synchronized",
                "The set was marked rejected, but output cleanup failed.\n\n"
                + "\n".join(failures[:12]),
                parent=self.root,
            )
            self._render_acquisition(force=True)
            return
        if self.current_index < len(self.session.acquisitions) - 1:
            self.current_index += 1
        self._render_acquisition(force=True)

    def _delete_generated_averages(self) -> None:
        if self.session is None:
            return
        candidates = self.session.generated_average_files(self.current_index)
        if not candidates:
            messagebox.showinfo(
                "No generated averages found",
                "No matching L1 or L2 generated average files were found for this acquisition.",
                parent=self.root,
            )
            return
        relative_names = [path.relative_to(self.session.input_root).as_posix() for path in candidates]
        confirmed = messagebox.askyesno(
            "Delete generated averages from input",
            "Permanently delete these generated files from the input folder?\n\n"
            + "\n".join(relative_names)
            + "\n\nRaw B-scan frames will not be deleted.",
            parent=self.root,
        )
        if not confirmed:
            return
        deleted, failures = self.session.delete_generated_averages(self.current_index)
        if failures:
            messagebox.showerror(
                "Some files could not be deleted",
                "\n".join(failures),
                parent=self.root,
            )
        elif deleted:
            messagebox.showinfo(
                "Generated averages deleted",
                f"Deleted {len(deleted)} generated average file(s).",
                parent=self.root,
            )
        self._render_acquisition(force=True)

    def _save_and_close(self) -> None:
        if self.session is None:
            self.root.destroy()
            return
        try:
            self.session.save(completed=False)
        except OSError as error:
            messagebox.showerror("Could not save session", str(error), parent=self.root)
            return
        self.session.close()
        self.session = None
        self._preview_cache.clear()
        self._preview_cache_index = None
        self.root.destroy()

    def _previous(self) -> None:
        if self.session is None or self.current_index == 0:
            return
        try:
            self.session.save()
        except OSError as error:
            messagebox.showerror("Could not save session", str(error), parent=self.root)
            return
        self.current_index -= 1
        self._render_acquisition(force=True)

    def _next(self) -> None:
        if self.session is None or self.current_index >= len(self.session.acquisitions) - 1:
            return
        if not self._confirm_current():
            return
        self.current_index += 1
        self._render_acquisition(force=True)

    def _finish(self) -> None:
        if self.session is None:
            return
        session = self.session
        current_index = self.current_index
        sync_total = len(session.acquisitions[current_index].frames)
        validation_total = len(session.frames)
        combined_total = sync_total + validation_total

        def validate_session(progress: Callable[[int, int, str], None]):
            def sync_progress(current: int, _total: int, text: str) -> None:
                progress(current, combined_total, text)

            failures = session.sync_acquisition(current_index, progress=sync_progress)
            if failures:
                return ("sync_error", failures)
            incomplete = [
                index
                for index, acquisition in enumerate(session.acquisitions)
                if acquisition.relative_path not in session.completed_acquisitions
            ]
            if incomplete:
                return ("incomplete", incomplete[0])

            def validation_progress(current: int, _total: int, text: str) -> None:
                progress(sync_total + current, combined_total, text)

            return ("result", session.finish(progress=validation_progress))

        def validation_finished(outcome: object) -> None:
            outcome_type, payload = outcome
            if outcome_type == "sync_error":
                messagebox.showerror(
                    "Files could not be synchronized",
                    "The current folder remains incomplete.\n\n" + "\n".join(payload[:12]),
                    parent=self.root,
                )
                return
            if outcome_type == "incomplete":
                self.current_index = payload
                self._render_acquisition(force=True)
                messagebox.showwarning(
                    "Inspection not complete",
                    "Every folder must be confirmed before finishing. The first incomplete folder is now open.",
                    parent=self.root,
                )
                return
            result = payload
            if not result.valid:
                messagebox.showerror(
                    "Validation failed",
                    "The session remains incomplete.\n\n" + "\n".join(result.errors[:15]),
                    parent=self.root,
                )
                return
            kept = sum(frame.status == "keep" for frame in session.frames)
            rejected = len(session.frames) - kept
            messagebox.showinfo(
                "Inspection complete",
                f"Validated {len(session.frames)} frames.\nKept: {kept}\nRejected: {rejected}",
                parent=self.root,
            )

        self._run_background_task("Validating inspection", validate_session, validation_finished)

    def _return_to_setup(self) -> None:
        if self.session is not None:
            try:
                self.session.save()
            except OSError as error:
                messagebox.showerror("Could not save session", str(error), parent=self.root)
                return
            self.session.close()
            self.session = None
            self._preview_cache.clear()
            self._preview_cache_index = None
        self.root.unbind("<Left>")
        self.root.unbind("<Right>")
        self._show_setup()

    def _close(self) -> None:
        if self._busy:
            return
        if self.session is not None:
            try:
                self.session.save(completed=self.session.completed)
            except OSError:
                pass
            self.session.close()
        self._preview_cache.clear()
        self._preview_cache_index = None
        self.root.destroy()


def main() -> None:
    root = tk.Tk()
    ManualInspectorApp(root)
    root.mainloop()
