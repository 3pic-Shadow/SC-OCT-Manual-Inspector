from __future__ import annotations

import csv
import hashlib
import json
import logging
import os
import re
import shutil
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable

from . import __version__

DEFAULT_EXTENSIONS = (".png", ".tif", ".tiff", ".bmp", ".jpg", ".jpeg")
MANIFEST_NAME = "inspection_manifest.csv"
METADATA_NAME = "inspection_metadata.json"
LOG_NAME = "manual_inspector.log"
MANIFEST_FIELDS = (
    "acquisition_id",
    "acquisition_relative_path",
    "patient_name",
    "frame_id",
    "filename",
    "source_path",
    "output_path",
    "status",
    "inspection_order",
    "copy_error",
    "source_size",
    "source_mtime_ns",
    "source_sha256",
)
RAW_FRAME_PATTERN = re.compile(
    r"^(?P<prefix>.+)-Average_L(?P<level>[12])_Bscan_F(?P<frame>\d+)(?P<extension>\.[^.]+)$",
    re.IGNORECASE,
)
GENERATED_AVERAGE_PATTERN = re.compile(
    r"^(?P<prefix>.+)-Average_L(?P<level>[12])\.png$",
    re.IGNORECASE,
)
ProgressCallback = Callable[[int, int, str], None]


def natural_key(value: str) -> tuple[object, ...]:
    return tuple(int(part) if part.isdigit() else part.casefold() for part in re.split(r"(\d+)", value))


def normalize_extensions(extensions: Iterable[str]) -> tuple[str, ...]:
    normalized = {
        extension.casefold() if extension.startswith(".") else f".{extension.casefold()}"
        for extension in extensions
        if extension.strip()
    }
    if not normalized:
        raise ValueError("At least one supported image extension is required.")
    return tuple(sorted(normalized))


def parse_raw_frame_filename(filename: str) -> re.Match[str] | None:
    return RAW_FRAME_PATTERN.fullmatch(filename)


def is_generated_average(filename: str) -> bool:
    return GENERATED_AVERAGE_PATTERN.fullmatch(filename) is not None


def detect_patient_name(filename: str) -> str:
    match = parse_raw_frame_filename(filename)
    if match is None:
        return ""
    return match.group("prefix").split("-", 1)[0].strip()


def _is_relative_to(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def validate_roots(input_root: Path, output_root: Path) -> tuple[Path, Path]:
    source = input_root.expanduser().resolve()
    destination = output_root.expanduser().resolve()
    if not source.is_dir():
        raise ValueError("Input root must be an existing directory.")
    if source == destination:
        raise ValueError("Input root and output root must be different.")
    if _is_relative_to(destination, source):
        raise ValueError("Output root cannot be inside the input root.")
    if _is_relative_to(source, destination):
        raise ValueError("Input root cannot be inside the output root.")
    return source, destination


def discover_image_groups(
    input_root: Path,
    extensions: Iterable[str],
    error_callback: Callable[[OSError], None] | None = None,
) -> tuple[list[tuple[Path, list[Path]]], list[str]]:
    """Find acquisition folders without reading or modifying image contents."""
    root = input_root.expanduser().resolve()
    if not root.is_dir():
        raise ValueError("Input root must be an existing directory.")
    supported = normalize_extensions(extensions)
    discovered: list[tuple[Path, list[Path]]] = []
    skipped: list[str] = []
    for folder, directory_names, filenames in os.walk(
        root, followlinks=False, onerror=error_callback
    ):
        directory_names.sort(key=natural_key)
        folder_path = Path(folder)
        images = [
            folder_path / filename
            for filename in filenames
            if Path(filename).suffix.casefold() in supported
            and not is_generated_average(filename)
        ]
        images.sort(key=lambda path: natural_key(path.name))
        if images:
            discovered.append((folder_path, images))
        elif folder_path != root:
            skipped.append(folder_path.relative_to(root).as_posix())
    discovered.sort(key=lambda item: natural_key(item[0].relative_to(root).as_posix()))
    return discovered, skipped


@dataclass
class FrameRecord:
    acquisition_id: str
    acquisition_relative_path: str
    patient_name: str
    frame_id: str
    filename: str
    source_path: str
    output_path: str
    status: str
    inspection_order: int
    copy_error: str = ""
    source_size: int = 0
    source_mtime_ns: int = 0
    source_sha256: str = ""

    @property
    def key(self) -> tuple[str, str]:
        return (self.acquisition_relative_path.casefold(), self.filename.casefold())


@dataclass
class Acquisition:
    acquisition_id: str
    relative_path: str
    patient_name: str
    frames: list[FrameRecord]


@dataclass
class ValidationResult:
    errors: list[str]
    warnings: list[str]

    @property
    def valid(self) -> bool:
        return not self.errors


class InspectionSession:
    def __init__(self, input_root: Path, output_root: Path, extensions: Iterable[str]) -> None:
        self.input_root, self.output_root = validate_roots(input_root, output_root)
        self.extensions = normalize_extensions(extensions)
        self.acquisitions: list[Acquisition] = []
        self.completed_acquisitions: set[str] = set()
        self.started_at = datetime.now(timezone.utc).isoformat()
        self.completed = False
        self.skipped_folders: list[str] = []
        self.discovery_errors: list[str] = []
        self.deleted_average_files: list[str] = []
        self._logger: logging.Logger | None = None

    @property
    def manifest_path(self) -> Path:
        return self.output_root / MANIFEST_NAME

    @property
    def metadata_path(self) -> Path:
        return self.output_root / METADATA_NAME

    @property
    def log_path(self) -> Path:
        return self.output_root / LOG_NAME

    @property
    def frames(self) -> list[FrameRecord]:
        return [frame for acquisition in self.acquisitions for frame in acquisition.frames]

    def _configure_logging(self) -> None:
        self.output_root.mkdir(parents=True, exist_ok=True)
        name = f"manual_inspector.{id(self)}"
        logger = logging.getLogger(name)
        logger.setLevel(logging.INFO)
        logger.propagate = False
        handler = logging.FileHandler(self.log_path, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s | %(levelname)s | %(message)s"))
        logger.addHandler(handler)
        self._logger = logger

    def close(self) -> None:
        if self._logger is None:
            return
        for handler in list(self._logger.handlers):
            handler.close()
            self._logger.removeHandler(handler)
        self._logger = None

    def log(self, level: int, message: str, *args: object) -> None:
        if self._logger is not None:
            self._logger.log(level, message, *args)

    def discover(self, progress: ProgressCallback | None = None) -> None:
        self.output_root.mkdir(parents=True, exist_ok=True)
        self._configure_logging()
        discovered: list[tuple[Path, list[Path]]] = []
        skipped: list[str] = []
        discovery_errors: list[str] = []

        def record_walk_error(error: OSError) -> None:
            message = f"Could not scan folder: {error}"
            discovery_errors.append(message)
            self.log(logging.ERROR, message)

        discovered, skipped = discover_image_groups(
            self.input_root,
            self.extensions,
            error_callback=record_walk_error,
        )
        width = max(3, len(str(max(1, len(discovered)))))
        total_images = sum(len(images) for _folder, images in discovered)
        processed_images = 0
        order = 1
        acquisitions: list[Acquisition] = []
        for acquisition_index, (folder, images) in enumerate(discovered, start=1):
            relative = folder.relative_to(self.input_root)
            relative_text = relative.as_posix() if relative.parts else "."
            acquisition_id = str(acquisition_index).zfill(width)
            frames: list[FrameRecord] = []
            patient_names = {detect_patient_name(image.name) for image in images}
            patient_names.discard("")
            patient_name = ""
            if patient_names:
                patient_name = sorted(patient_names, key=natural_key)[0]
                if len(patient_names) > 1:
                    self.log(
                        logging.WARNING,
                        "Multiple patient names detected in %s: %s",
                        relative_text,
                        ", ".join(sorted(patient_names, key=natural_key)),
                    )
            seen_names: set[str] = set()
            for image_path in images:
                name_key = image_path.name.casefold()
                if name_key in seen_names:
                    self.log(logging.WARNING, "Duplicate filename in %s: %s", relative_text, image_path.name)
                seen_names.add(name_key)
                try:
                    if progress is not None:
                        progress(processed_images, total_images, f"Reading {image_path.name}")
                    stat = image_path.stat()
                    source_sha256 = self._sha256(image_path)
                    output_path = self.output_root / relative / image_path.name
                    frames.append(
                        FrameRecord(
                            acquisition_id=acquisition_id,
                            acquisition_relative_path=relative_text,
                            patient_name=patient_name,
                            frame_id=image_path.stem,
                            filename=image_path.name,
                            source_path=str(image_path),
                            output_path=str(output_path),
                            status="keep",
                            inspection_order=order,
                            source_size=stat.st_size,
                            source_mtime_ns=stat.st_mtime_ns,
                            source_sha256=source_sha256,
                        )
                    )
                    order += 1
                except OSError as error:
                    message = f"Could not read image {image_path}: {error}"
                    discovery_errors.append(message)
                    self.log(logging.ERROR, message)
                finally:
                    processed_images += 1
                    if progress is not None:
                        progress(processed_images, total_images, f"Read {processed_images} / {total_images} images")
            if frames:
                acquisitions.append(Acquisition(acquisition_id, relative_text, patient_name, frames))

        self.acquisitions = acquisitions
        self.skipped_folders = skipped
        self.discovery_errors = discovery_errors
        self.log(logging.INFO, "Discovered %d acquisition folders and %d frames", len(acquisitions), len(self.frames))
        self.log(logging.INFO, "Skipped %d folders without supported images", len(skipped))
        for folder in skipped:
            self.log(logging.INFO, "Skipped empty/unsupported folder: %s", folder)

    def restore(self) -> None:
        if not self.manifest_path.exists():
            return
        if not self.metadata_path.exists():
            raise ValueError(
                f"{MANIFEST_NAME} exists without {METADATA_NAME}; choose a new output root or restore the metadata file."
            )
        previous: dict[tuple[str, str], dict[str, str]] = {}
        with self.manifest_path.open("r", newline="", encoding="utf-8-sig") as stream:
            for row in csv.DictReader(stream):
                key = (row.get("acquisition_relative_path", "").casefold(), row.get("filename", "").casefold())
                previous[key] = row
        for frame in self.frames:
            row = previous.get(frame.key)
            if row and row.get("status") in {"keep", "reject"}:
                frame.status = row["status"]
                frame.copy_error = row.get("copy_error", "")
                try:
                    frame.source_size = int(row.get("source_size", frame.source_size))
                    frame.source_mtime_ns = int(row.get("source_mtime_ns", frame.source_mtime_ns))
                    frame.source_sha256 = row.get("source_sha256", frame.source_sha256)
                except (TypeError, ValueError):
                    self.log(logging.WARNING, "Invalid source snapshot in manifest for %s", frame.source_path)

        try:
            metadata = json.loads(self.metadata_path.read_text(encoding="utf-8"))
            stored_input_text = metadata.get("input_root")
            if not stored_input_text:
                raise ValueError("Inspection metadata does not contain an input root.")
            stored_input = Path(stored_input_text).resolve()
            if stored_input != self.input_root:
                raise ValueError("The existing session belongs to a different input root.")
            valid_paths = {acquisition.relative_path for acquisition in self.acquisitions}
            self.completed_acquisitions = set(metadata.get("completed_acquisitions", [])) & valid_paths
            self.started_at = metadata.get("inspection_timestamp", self.started_at)
            self.completed = bool(metadata.get("completed", False))
            self.deleted_average_files = list(metadata.get("deleted_average_files", []))
        except (OSError, json.JSONDecodeError, TypeError) as error:
            raise ValueError(f"Could not restore inspection metadata: {error}") from error
        self.log(logging.INFO, "Restored %d prior decisions", len(previous))

    def first_incomplete_index(self) -> int:
        for index, acquisition in enumerate(self.acquisitions):
            if acquisition.relative_path not in self.completed_acquisitions:
                return index
        return max(0, len(self.acquisitions) - 1)

    def set_status(self, acquisition_index: int, frame_index: int, status: str) -> None:
        if status not in {"keep", "reject"}:
            raise ValueError(f"Invalid status: {status}")
        self.acquisitions[acquisition_index].frames[frame_index].status = status
        self.acquisitions[acquisition_index].frames[frame_index].copy_error = ""
        self.completed_acquisitions.discard(self.acquisitions[acquisition_index].relative_path)
        self.completed = False

    def reject_acquisition(self, acquisition_index: int) -> list[str]:
        """Reject every frame in one acquisition and synchronize its output."""
        acquisition = self.acquisitions[acquisition_index]
        for frame_index in range(len(acquisition.frames)):
            self.set_status(acquisition_index, frame_index, "reject")
        return self.sync_acquisition(acquisition_index)

    def generated_average_files(self, acquisition_index: int) -> list[Path]:
        acquisition = self.acquisitions[acquisition_index]
        prefixes = {
            match.group("prefix").casefold()
            for frame in acquisition.frames
            if (match := parse_raw_frame_filename(frame.filename)) is not None
        }
        if not prefixes or not acquisition.frames:
            return []
        source_folder = Path(acquisition.frames[0].source_path).parent
        candidates: list[Path] = []
        try:
            entries = source_folder.iterdir()
            for entry in entries:
                match = GENERATED_AVERAGE_PATTERN.fullmatch(entry.name)
                if entry.is_file() and match and match.group("prefix").casefold() in prefixes:
                    candidates.append(entry)
        except OSError as error:
            self.log(logging.ERROR, "Could not scan generated averages in %s: %s", source_folder, error)
            return []
        return sorted(candidates, key=lambda path: natural_key(path.name))

    def delete_generated_averages(self, acquisition_index: int) -> tuple[list[Path], list[str]]:
        deleted: list[Path] = []
        failures: list[str] = []
        for path in self.generated_average_files(acquisition_index):
            try:
                path.unlink()
                deleted.append(path)
                relative = path.relative_to(self.input_root).as_posix()
                if relative not in self.deleted_average_files:
                    self.deleted_average_files.append(relative)
                self.log(logging.WARNING, "Deleted generated average from input: %s", path)
            except OSError as error:
                failures.append(f"{path.name}: {error}")
                self.log(logging.ERROR, "Could not delete generated average %s: %s", path, error)
        self.save()
        return deleted, failures

    @staticmethod
    def _sha256(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
        return digest.hexdigest()

    def _same_file_content(self, source: Path, destination: Path) -> bool:
        if not destination.is_file() or source.stat().st_size != destination.stat().st_size:
            return False
        return self._sha256(source) == self._sha256(destination)

    @staticmethod
    def _source_matches_snapshot(frame: FrameRecord) -> bool:
        stat = Path(frame.source_path).stat()
        if stat.st_size != frame.source_size or stat.st_mtime_ns != frame.source_mtime_ns:
            return False
        return not frame.source_sha256 or InspectionSession._sha256(Path(frame.source_path)) == frame.source_sha256

    def sync_acquisition(
        self,
        acquisition_index: int,
        mark_complete: bool = True,
        progress: ProgressCallback | None = None,
    ) -> list[str]:
        acquisition = self.acquisitions[acquisition_index]
        failures: list[str] = []
        total_frames = len(acquisition.frames)
        for frame_index, frame in enumerate(acquisition.frames, start=1):
            source = Path(frame.source_path)
            destination = Path(frame.output_path)
            try:
                if progress is not None:
                    progress(frame_index - 1, total_frames, f"Synchronizing {frame.filename}")
                if not self._source_matches_snapshot(frame):
                    raise OSError("source file changed after it was discovered")
                if frame.status == "keep":
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    source_hash = frame.source_sha256 or self._sha256(source)
                    destination_matches = (
                        destination.is_file()
                        and source.stat().st_size == destination.stat().st_size
                        and self._sha256(destination) == source_hash
                    )
                    if not destination_matches:
                        shutil.copy2(source, destination)
                    frame.copy_error = ""
                elif destination.exists():
                    destination.unlink()
                    frame.copy_error = ""
            except OSError as error:
                frame.copy_error = str(error)
                message = f"{frame.filename}: {error}"
                failures.append(message)
                self.log(logging.ERROR, "Copy synchronization failed for %s: %s", source, error)
            finally:
                if progress is not None:
                    progress(frame_index, total_frames, f"Synchronized {frame_index} / {total_frames} images")
        if failures:
            self.completed_acquisitions.discard(acquisition.relative_path)
        elif mark_complete:
            self.completed_acquisitions.add(acquisition.relative_path)
        self.save()
        return failures

    def save(self, completed: bool | None = None) -> None:
        self.output_root.mkdir(parents=True, exist_ok=True)
        if completed is not None:
            self.completed = completed
        manifest_temp = self.manifest_path.with_suffix(".csv.tmp")
        with manifest_temp.open("w", newline="", encoding="utf-8-sig") as stream:
            writer = csv.DictWriter(stream, fieldnames=MANIFEST_FIELDS, extrasaction="ignore")
            writer.writeheader()
            for frame in self.frames:
                writer.writerow(asdict(frame))
        manifest_temp.replace(self.manifest_path)

        inspected = sum(
            len(acquisition.frames)
            for acquisition in self.acquisitions
            if acquisition.relative_path in self.completed_acquisitions
        )
        kept = sum(frame.status == "keep" for frame in self.frames)
        rejected = sum(frame.status == "reject" for frame in self.frames)
        metadata = {
            "software_version": __version__,
            "inspection_timestamp": self.started_at,
            "last_saved_timestamp": datetime.now(timezone.utc).isoformat(),
            "input_root": str(self.input_root),
            "output_root": str(self.output_root),
            "total_acquisition_folders": len(self.acquisitions),
            "total_frames_discovered": len(self.frames),
            "total_frames_inspected": inspected,
            "total_frames_kept": kept,
            "total_frames_rejected": rejected,
            "supported_extensions": list(self.extensions),
            "discovery_errors": list(self.discovery_errors),
            "deleted_average_files": sorted(self.deleted_average_files, key=natural_key),
            "completed_acquisitions": sorted(self.completed_acquisitions, key=natural_key),
            "completed": self.completed,
        }
        metadata_temp = self.metadata_path.with_suffix(".json.tmp")
        metadata_temp.write_text(json.dumps(metadata, indent=2, ensure_ascii=False), encoding="utf-8")
        metadata_temp.replace(self.metadata_path)

    def validate(self, progress: ProgressCallback | None = None) -> ValidationResult:
        errors: list[str] = []
        warnings: list[str] = []
        frames = self.frames
        total_frames = len(frames)
        for frame_index, frame in enumerate(frames, start=1):
            source = Path(frame.source_path)
            destination = Path(frame.output_path)
            if progress is not None:
                progress(frame_index - 1, total_frames, f"Validating {frame.filename}")
            if frame.status not in {"keep", "reject"}:
                errors.append(f"Missing decision: {source}")
                if progress is not None:
                    progress(frame_index, total_frames, f"Validated {frame_index} / {total_frames} images")
                continue
            try:
                stat = source.stat()
                source_hash = self._sha256(source)
                if (
                    stat.st_size != frame.source_size
                    or stat.st_mtime_ns != frame.source_mtime_ns
                    or (frame.source_sha256 and source_hash != frame.source_sha256)
                ):
                    errors.append(f"Source changed during inspection: {source}")
            except OSError as error:
                errors.append(f"Cannot read source: {source} ({error})")
                if progress is not None:
                    progress(frame_index, total_frames, f"Validated {frame_index} / {total_frames} images")
                continue
            if frame.status == "keep":
                if not destination.is_file():
                    errors.append(f"Kept file was not copied: {destination}")
                else:
                    try:
                        if (
                            destination.stat().st_size != stat.st_size
                            or self._sha256(destination) != source_hash
                        ):
                            errors.append(f"Copied file differs from source: {destination}")
                    except OSError as error:
                        errors.append(f"Cannot validate copied file: {destination} ({error})")
            elif destination.exists():
                errors.append(f"Rejected file exists in output: {destination}")
            if progress is not None:
                progress(frame_index, total_frames, f"Validated {frame_index} / {total_frames} images")

        expected_outputs = {
            Path(frame.output_path).resolve()
            for frame in self.frames
            if frame.status == "keep"
        }
        for folder, _directory_names, filenames in os.walk(self.output_root, followlinks=False):
            for filename in filenames:
                candidate = Path(folder) / filename
                if candidate.suffix.casefold() in self.extensions and candidate.resolve() not in expected_outputs:
                    errors.append(f"Unexpected image file exists in output: {candidate}")
        if self.completed_acquisitions != {item.relative_path for item in self.acquisitions}:
            errors.append("Not every acquisition folder has been inspected.")
        return ValidationResult(errors, warnings)

    def finish(self, progress: ProgressCallback | None = None) -> ValidationResult:
        result = self.validate(progress=progress)
        self.save(completed=result.valid)
        self.log(logging.INFO, "Inspection completion status: %s", "complete" if result.valid else "incomplete")
        for error in result.errors:
            self.log(logging.ERROR, "Validation: %s", error)
        return result
