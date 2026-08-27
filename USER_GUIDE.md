# Manual Inspector

Manual Inspector is a Windows desktop quality-control tool for repeated raw OCT B-scans. It copies accepted frames to a separate output tree and never writes to the selected source tree.

## Run from source

```powershell
python -m pip install -r requirements.txt
python -m manual_inspector
```

## Inspect a dataset

1. Select the input root containing acquisition folders.
2. Select a separate output root. The two directory trees may not overlap.
3. Adjust the comma-separated image extensions when needed. To crop the source frames, enter the number of pixels to remove from the left edge (default `20`) and select `Preview crop`. The first acquisition is shown with the proposed crop. Selecting `OK — crop files and start` permanently overwrites every discovered raw frame beneath the input root, after validating every file. Generated average images remain excluded. Select `Start without cropping` to leave sources unchanged.
4. Click a frame to toggle between `KEEP` and `REJECT`. All frames default to `KEEP`. Keyboard shortcuts are `N` for Previous, `M` for Next, and `R` for Reject current set.
5. Use `Next` to confirm and copy the current acquisition folder. Use `Previous` to review earlier folders.
6. Use `Reject current set` when every frame in the current acquisition is unsuitable. This marks all frames rejected, removes any copies for that set, and advances to the next folder.
7. Use `Delete generated averages` to permanently delete matching `<prefix>-Average_L1.png` and `<prefix>-Average_L2.png` files from the current input acquisition. The app lists the exact files and asks for confirmation first. Raw `_Bscan_F00Y` images are never matched by this command.
8. Use `Save current progress and close` at any time to write an incomplete resumable session and exit.
9. Select `Finish` after confirming the last folder. The app validates the complete output before marking the session complete.

Decisions are saved immediately. On restart, choose the same input and output roots to resume at the first unconfirmed acquisition folder. Revisiting a folder and changing a decision marks that folder incomplete until it is confirmed again.

## Image display and memory use

The source images are never loaded as one dataset. The inspector decodes one source image at a time to create a bounded screen preview, closes that source image, and retains only the small previews for the acquisition folder currently on screen. Moving to another folder releases the previous folder's previews. Native 16-bit and floating-point grayscale images are converted to 8-bit previews for monitor display only; source and copied files remain unchanged.

Accepted files are copied sequentially, one source file to one output file. Hashing and copy validation also use bounded streaming buffers rather than loading whole files into memory.

Initial dataset discovery and final validation run in background workers. A progress window reports per-image hashing, preview preparation, synchronization, and validation so the desktop interface remains responsive.

Use the `-` and `+` controls beside the folder progress indicator to decrease or increase preview size. The largest setting is `Fit width`, which gives each image the full available workspace width. The grid and previews also resize when the application window changes. Tiles are centered on the image itself; filenames do not consume display space, while the border and compact corner badge show the keep/reject state. Only the current acquisition's bounded previews are cached.

## Standalone crop utility

To crop manually filtered PNG files without opening or changing an inspection session, run:

```powershell
python crop_png_left.py
```

Paste the filtered root folder when prompted. The utility recursively finds `.png` files, validates the complete set, reports the file count, asks for confirmation, and permanently removes 20 pixels from the left side of each image. A path can also be supplied directly:

```powershell
python crop_png_left.py "D:\path\to\filtered-root"
```

Use `--pixels 30` to select a different crop or `--yes` to skip confirmation. Cropping is cumulative if the utility is run more than once on the same files.

## Filename detection

Raw frames are recognized from names such as `fza-OD-Cross-20260805_171444-Average_L1_Bscan_F001.png`. The patient name is the segment before the first hyphen, so this example is displayed as `Patient: fza`. Generated `-Average_L1.png` and `-Average_L2.png` images are excluded from the review grid and manifest.

Source data remains read-only during normal inspection and copying. The explicit `Delete generated averages` command is the only source-modifying operation. It is restricted to exact generated-average names whose prefix matches a discovered raw frame in the same acquisition.

## Output

The output root contains accepted images under their original relative paths plus:

- `inspection_manifest.csv`: one row for every accepted or rejected source frame;
- `inspection_metadata.json`: counts, paths, extensions, resume state, and completion status;
- `manual_inspector.log`: discovery, copy, validation, and completion events.

`inspection_metadata.json` reports `"completed": true` only after all folders are confirmed and every output file passes validation.

## Build the Windows executable

```powershell
.\build_exe.ps1
```

The executable is written to `dist\ManualInspector.exe`. The build requires an internet connection the first time Python installs Pillow and PyInstaller.

## Test

Core filesystem and resume behavior uses the standard library test runner:

```powershell
python -m unittest discover -s tests -v
```
