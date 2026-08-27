# Manual Inspector Specification

## 1. Purpose

`ManualInspector` is a pre-training quality-control tool for repeated OCT B-scan acquisitions.

Its purpose is to let an operator inspect every raw frame before preprocessing and reject frames in which Schlemm's canal (SC) is not sufficiently visible or the acquisition is otherwise unsuitable for CNN training.

Normal inspection never modifies the original source data. The explicit pre-inspection crop command is destructive: after preview and confirmation, it overwrites every discovered raw frame beneath the selected input root. Accepted images are copied into a separate output directory while preserving the original acquisition-folder structure.

Exception: after explicit operator confirmation, the application may delete auto-generated `<prefix>-Average_L1.png` and `<prefix>-Average_L2.png` files whose prefix matches discovered raw `_Bscan_F00Y` frames in the same acquisition folder. Raw frames remain strictly protected.

The output of this tool becomes the only permitted input to the dataset preprocessing stage.

---

## 2. Design Principle

The final CNN will operate on one raw OCT frame at inference time. Therefore, every raw frame admitted into training should itself contain usable SC information.

The manual inspector is intended to prevent training pairs where the target contains clear SC structure but the raw CNN input contains no usable evidence of that structure.

The inspector is a data-quality gate, not an image-processing stage.

It must not:

- register images;
- average images;
- denoise images;
- alter image intensity;
- rescale images;
- crop images except through the explicit, confirmed pre-inspection left-edge crop;
- overwrite the source data.

---

## 3. Inputs

The packaged executable should request:

1. `Input root`
   - Root directory containing acquisition subfolders.
   - Each acquisition subfolder contains repeated raw OCT images.
   - The nominal frame count is 10, but the program must not assume exactly 10 files.

2. `Output root`
   - Destination for accepted images.
   - The original relative subfolder structure must be preserved.

Example input:

```text
RawRoot/
├── acquisition_001/
│   ├── R1.png
│   ├── R2.png
│   ├── ...
│   └── R10.png
├── acquisition_002/
│   ├── R1.png
│   ├── ...
│   └── R10.png
└── acquisition_003/
    └── ...
```

Example output:

```text
FilteredRoot/
├── acquisition_001/
│   ├── R1.png
│   ├── R3.png
│   ├── R4.png
│   ├── R7.png
│   ├── R8.png
│   ├── R9.png
│   └── R10.png
├── acquisition_002/
│   └── ...
└── acquisition_003/
    └── ...
```

Rejected files are not copied.

---

## 4. Folder Discovery

The program must recursively discover acquisition folders under the selected input root.

An acquisition folder is any folder containing one or more supported OCT image files.

Supported image extensions should be configurable, with at least:

```text
.png
.tif
.tiff
.bmp
.jpg
.jpeg
```

The program must:

- sort acquisition folders deterministically;
- sort images within each acquisition deterministically;
- record the discovered order in the inspection manifest;
- tolerate different frame counts between acquisition folders;
- skip empty folders without failing the entire inspection session.

---

## 5. User Interface

The program should be packaged as a Windows `.exe` and provide a simple graphical interface.

For each acquisition folder:

- display all discovered raw images simultaneously when practical;
- nominally support the expected 10-frame layout;
- automatically adapt the grid if fewer or more than 10 images exist;
- center each tile on the image without using display space for a filename footer;
- provide a clear selected/rejected visual state;
- default every frame to `KEEP`;
- allow the operator to click an image to toggle `KEEP` / `REJECT`;
- provide `Previous`, `Next`, and `Finish` controls;
- show current progress, for example `Folder 8 / 103`;
- show the acquisition-folder relative path.

A rejected frame should remain visible but clearly marked so that the operator can reverse the decision before leaving the folder.

No rejection-reason field is required.

---

## 6. Inspection Rule

The operator is primarily answering:

> Does this raw frame contain usable SC information for single-frame CNN training?

Frames may be rejected when, for example:

- SC is not visible enough to provide meaningful input information;
- the scan is severely corrupted;
- the acquisition is grossly displaced;
- the image is incomplete;
- severe saturation or other artifacts make the frame unsuitable.

This document does not define a quantitative SC visibility threshold. The decision is intentionally manual.

---

## 7. Source Data Protection

The source directory is strictly read-only from the application's perspective.

The program must never:

- delete source images;
- rename source images;
- move source images;
- overwrite source images;
- alter source-folder contents.

The only exception is the explicit `Delete generated averages` command described above.

Accepted images are copied to the output root using the same relative path and original filename.

Example:

```text
Input:
D:/Raw/Patient01/sessionA/acquisition_001/R3.png

Output root:
D:/Filtered/Patient01

Copied to:
D:/Filtered/Patient01/sessionA/acquisition_001/R3.png
```

---

## 8. Inspection Manifest

Every inspection session must write:

```text
inspection_manifest.csv
```

Recommended columns:

```text
acquisition_id
acquisition_relative_path
frame_id
filename
source_path
output_path
status
inspection_order
```

`status` must be one of:

```text
keep
reject
```

Example:

```csv
acquisition_id,acquisition_relative_path,frame_id,filename,status,inspection_order
001,acquisition_001,R1,R1.png,keep,1
001,acquisition_001,R2,R2.png,reject,2
001,acquisition_001,R3,R3.png,keep,3
```

The manifest must record rejected frames as well as accepted frames.

---

## 9. Session Metadata

Also write:

```text
inspection_metadata.json
```

Recommended fields:

```text
software_version
inspection_timestamp
input_root
output_root
total_acquisition_folders
total_frames_inspected
total_frames_kept
total_frames_rejected
supported_extensions
completed
```

`completed` should be `true` only after the operator finishes the full inspection session.

---

## 10. Resume Support

The inspector should support interrupted sessions.

If an existing manifest is found in the selected output directory, the application should be able to resume from the first acquisition folder that has not been completed.

Previously recorded decisions must be restored.

The application should not duplicate accepted files when resuming.

---

## 11. Output Validation

Before declaring the inspection complete, verify that:

- every discovered source frame has a `keep` or `reject` record;
- every `keep` record has a corresponding copied output file;
- every copied file matches its source filename and relative folder structure;
- no rejected file was copied;
- source files remain unchanged.

Any copy failure must be recorded and shown to the operator.

---

## 12. Logging

Write a human-readable log such as:

```text
manual_inspector.log
```

The log should include:

- discovered acquisition count;
- discovered frame count;
- skipped folders;
- copy failures;
- duplicate filenames if any;
- inspection completion status.

A problem in one acquisition must not terminate the entire run unless continued operation would risk corrupt output.

---

## 13. Required Output Contract

A successful output root should contain:

```text
FilteredRoot/
├── <preserved acquisition folders and accepted raw images>
├── inspection_manifest.csv
├── inspection_metadata.json
└── manual_inspector.log
```

The preprocessing stage should refuse to use an inspection output if `inspection_metadata.json` reports `completed: false`, unless an explicit override is supplied.

---

## 14. Non-Goals

This tool does not:

- create training combinations;
- perform registration;
- generate targets;
- create confidence maps;
- create masks;
- perform train/validation/test splitting;
- randomize training samples;
- train the CNN.

Those responsibilities belong to later stages.
