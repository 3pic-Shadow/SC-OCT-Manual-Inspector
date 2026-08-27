from __future__ import annotations

import argparse
import os
from pathlib import Path
from uuid import uuid4

from PIL import Image, UnidentifiedImageError


def find_png_files(root: Path) -> list[Path]:
    """Return every PNG below root in deterministic order."""
    return sorted(
        (path for path in root.rglob("*") if path.is_file() and path.suffix.casefold() == ".png"),
        key=lambda path: str(path.relative_to(root)).casefold(),
    )


def validate_pngs(paths: list[Path], left_pixels: int) -> None:
    """Ensure the complete set can be decoded and is wide enough before editing."""
    if left_pixels <= 0:
        raise ValueError("Crop width must be greater than zero.")
    for path in paths:
        try:
            with Image.open(path) as source:
                if source.width <= left_pixels:
                    raise ValueError(
                        f"{path} is only {source.width} px wide; cannot remove {left_pixels} px."
                    )
                source.verify()
        except (OSError, UnidentifiedImageError) as error:
            raise ValueError(f"Cannot read PNG {path}: {error}") from error


def crop_png_in_place(path: Path, left_pixels: int) -> None:
    """Atomically replace one PNG after cropping its left edge."""
    temporary = path.with_name(f".{path.stem}.crop-{uuid4().hex}.tmp.png")
    try:
        with Image.open(path) as source:
            save_options = {
                key: source.info[key]
                for key in ("dpi", "icc_profile", "transparency")
                if key in source.info
            }
            cropped = source.crop((left_pixels, 0, source.width, source.height))
            cropped.load()
            cropped.save(temporary, format="PNG", **save_options)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def parse_arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Recursively remove pixels from the left edge of PNG files in place."
    )
    parser.add_argument("root", nargs="?", help="Root folder containing the filtered PNG files")
    parser.add_argument(
        "--pixels",
        type=int,
        default=20,
        help="Number of pixels to remove from the left (default: 20)",
    )
    parser.add_argument("--yes", action="store_true", help="Skip the overwrite confirmation")
    return parser.parse_args()


def main() -> int:
    arguments = parse_arguments()
    root_text = arguments.root or input("Root folder containing PNG files: ").strip().strip('"')
    root = Path(root_text).expanduser().resolve()
    if not root.is_dir():
        print(f"Error: folder does not exist: {root}")
        return 1

    paths = find_png_files(root)
    if not paths:
        print(f"No PNG files found under: {root}")
        return 0

    try:
        validate_pngs(paths, arguments.pixels)
    except ValueError as error:
        print(f"Validation failed; no files were changed.\n{error}")
        return 1

    print(f"Found {len(paths)} PNG files under: {root}")
    print(f"This will permanently remove {arguments.pixels} pixels from the left of every file.")
    if not arguments.yes:
        answer = input("Continue? [y/N]: ").strip().casefold()
        if answer not in {"y", "yes"}:
            print("Cancelled; no files were changed.")
            return 0

    for index, path in enumerate(paths, start=1):
        try:
            crop_png_in_place(path, arguments.pixels)
        except (OSError, ValueError, UnidentifiedImageError) as error:
            print(f"Stopped at {path}: {error}")
            print(f"The first {index - 1} files were already cropped.")
            return 1
        print(f"[{index}/{len(paths)}] {path.relative_to(root)}")

    print(f"Done. Cropped {len(paths)} PNG files by {arguments.pixels} pixels.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
