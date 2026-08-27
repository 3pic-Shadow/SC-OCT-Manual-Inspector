from __future__ import annotations

import csv
import json
import os
import tempfile
import unittest
from pathlib import Path

from manual_inspector.core import (
    InspectionSession,
    detect_patient_name,
    is_generated_average,
    validate_roots,
)


class InspectionSessionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.sessions: list[InspectionSession] = []
        self.root = Path(self.temporary_directory.name)
        self.input_root = self.root / "raw"
        self.output_root = self.root / "filtered"
        self.input_root.mkdir()

    def tearDown(self) -> None:
        for session in self.sessions:
            session.close()
        self.temporary_directory.cleanup()

    def write_frame(self, relative_path: str, name: str, content: bytes) -> Path:
        folder = self.input_root / relative_path
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / name
        path.write_bytes(content)
        return path

    def create_session(self) -> InspectionSession:
        session = InspectionSession(self.input_root, self.output_root, [".png", "tif"])
        session.discover()
        self.sessions.append(session)
        return session

    def test_discovery_is_naturally_sorted_and_skips_unsupported_files(self) -> None:
        self.write_frame("acquisition_10", "R10.png", b"ten")
        self.write_frame("acquisition_2", "R2.png", b"two")
        self.write_frame("acquisition_2", "R1.png", b"one")
        self.write_frame("acquisition_2", "notes.txt", b"ignored")
        (self.input_root / "empty").mkdir()

        session = self.create_session()

        self.assertEqual([item.relative_path for item in session.acquisitions], ["acquisition_2", "acquisition_10"])
        self.assertEqual([item.filename for item in session.acquisitions[0].frames], ["R1.png", "R2.png"])
        self.assertEqual([item.inspection_order for item in session.frames], [1, 2, 3])
        self.assertIn("empty", session.skipped_folders)

    def test_detects_patient_name_from_raw_frame_filename(self) -> None:
        filename = "fza-OD-Cross-20260805_171444-Average_L1_Bscan_F001.png"

        self.assertEqual(detect_patient_name(filename), "fza")
        self.assertEqual(detect_patient_name("not-a-raw-frame.png"), "")

    def test_generated_averages_are_excluded_from_discovery(self) -> None:
        prefix = "fza-OD-Cross-20260805_171444"
        self.write_frame("acquisition", f"{prefix}-Average_L1_Bscan_F001.png", b"raw")
        self.write_frame("acquisition", f"{prefix}-Average_L1.png", b"average-one")
        self.write_frame("acquisition", f"{prefix}-Average_L2.png", b"average-two")

        session = self.create_session()

        self.assertEqual([frame.filename for frame in session.frames], [f"{prefix}-Average_L1_Bscan_F001.png"])
        self.assertEqual(session.acquisitions[0].patient_name, "fza")
        self.assertTrue(is_generated_average(f"{prefix}-Average_L1.png"))

    def test_deletes_only_matching_generated_l1_and_l2_averages(self) -> None:
        prefix = "fza-OD-Cross-20260805_171444"
        raw = self.write_frame("acquisition", f"{prefix}-Average_L1_Bscan_F001.png", b"raw")
        average_l1 = self.write_frame("acquisition", f"{prefix}-Average_L1.png", b"average-one")
        average_l2 = self.write_frame("acquisition", f"{prefix}-Average_L2.png", b"average-two")
        other_patient = self.write_frame(
            "acquisition", "abc-OD-Cross-20260805_171444-Average_L1.png", b"other"
        )
        similar_raw = self.write_frame(
            "acquisition", f"{prefix}-Average_L2_Bscan_F001.png", b"raw-two"
        )
        session = self.create_session()

        deleted, failures = session.delete_generated_averages(0)

        self.assertEqual(failures, [])
        self.assertEqual({path.name for path in deleted}, {average_l1.name, average_l2.name})
        self.assertFalse(average_l1.exists())
        self.assertFalse(average_l2.exists())
        self.assertTrue(raw.exists())
        self.assertTrue(similar_raw.exists())
        self.assertTrue(other_patient.exists())

    def test_finish_copies_kept_frames_and_records_rejected_frames(self) -> None:
        kept_source = self.write_frame("patient/session", "R1.png", b"keep-content")
        rejected_source = self.write_frame("patient/session", "R2.png", b"reject-content")
        session = self.create_session()
        session.set_status(0, 1, "reject")

        self.assertEqual(session.sync_acquisition(0), [])
        result = session.finish()

        self.assertTrue(result.valid, result.errors)
        self.assertEqual((self.output_root / "patient/session/R1.png").read_bytes(), kept_source.read_bytes())
        self.assertFalse((self.output_root / "patient/session/R2.png").exists())
        self.assertEqual(rejected_source.read_bytes(), b"reject-content")

        with session.manifest_path.open("r", newline="", encoding="utf-8-sig") as stream:
            rows = list(csv.DictReader(stream))
        self.assertEqual([row["status"] for row in rows], ["keep", "reject"])
        metadata = json.loads(session.metadata_path.read_text(encoding="utf-8"))
        self.assertTrue(metadata["completed"])
        self.assertEqual(metadata["total_frames_kept"], 1)
        self.assertEqual(metadata["total_frames_rejected"], 1)

    def test_resume_restores_decisions_and_first_incomplete_folder(self) -> None:
        self.write_frame("acquisition_1", "R1.png", b"one")
        self.write_frame("acquisition_2", "R1.png", b"two")
        first = self.create_session()
        first.set_status(0, 0, "reject")
        first.sync_acquisition(0)
        first.close()

        resumed = self.create_session()
        resumed.restore()

        self.assertEqual(resumed.acquisitions[0].frames[0].status, "reject")
        self.assertEqual(resumed.first_incomplete_index(), 1)

    def test_changing_decision_removes_previously_copied_file(self) -> None:
        self.write_frame("acquisition", "R1.png", b"content")
        session = self.create_session()
        session.sync_acquisition(0)
        destination = self.output_root / "acquisition/R1.png"
        self.assertTrue(destination.exists())

        session.set_status(0, 0, "reject")
        self.assertNotIn("acquisition", session.completed_acquisitions)
        session.sync_acquisition(0)

        self.assertFalse(destination.exists())

    def test_reject_acquisition_rejects_and_removes_all_copies(self) -> None:
        self.write_frame("acquisition", "R1.png", b"one")
        self.write_frame("acquisition", "R2.png", b"two")
        session = self.create_session()
        session.sync_acquisition(0)
        self.assertTrue((self.output_root / "acquisition/R1.png").exists())
        self.assertTrue((self.output_root / "acquisition/R2.png").exists())

        self.assertEqual(session.reject_acquisition(0), [])

        self.assertTrue(all(frame.status == "reject" for frame in session.frames))
        self.assertFalse((self.output_root / "acquisition/R1.png").exists())
        self.assertFalse((self.output_root / "acquisition/R2.png").exists())
        self.assertIn("acquisition", session.completed_acquisitions)

    def test_validation_detects_source_change_across_resume(self) -> None:
        source = self.write_frame("acquisition", "R1.png", b"original")
        first = self.create_session()
        first.sync_acquisition(0)
        first.close()

        source.write_bytes(b"changed-content")
        resumed = self.create_session()
        resumed.restore()
        result = resumed.finish()

        self.assertFalse(result.valid)
        self.assertTrue(any("Source changed during inspection" in error for error in result.errors))
        metadata = json.loads(resumed.metadata_path.read_text(encoding="utf-8"))
        self.assertFalse(metadata["completed"])

    def test_discovery_and_validation_report_progress(self) -> None:
        self.write_frame("acquisition", "R1.png", b"one")
        self.write_frame("acquisition", "R2.png", b"two")
        discovery_events: list[tuple[int, int, str]] = []
        session = InspectionSession(self.input_root, self.output_root, [".png"])
        self.sessions.append(session)
        session.discover(progress=lambda current, total, text: discovery_events.append((current, total, text)))
        session.sync_acquisition(0)
        validation_events: list[tuple[int, int, str]] = []

        result = session.finish(
            progress=lambda current, total, text: validation_events.append((current, total, text))
        )

        self.assertTrue(result.valid, result.errors)
        self.assertEqual(discovery_events[-1][:2], (2, 2))
        self.assertEqual(validation_events[-1][:2], (2, 2))

    def test_validation_detects_same_size_source_content_change(self) -> None:
        source = self.write_frame("acquisition", "R1.png", b"original")
        session = self.create_session()
        original_stat = source.stat()
        session.sync_acquisition(0)

        source.write_bytes(b"modified")
        source.touch()
        os.utime(source, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
        result = session.finish()

        self.assertFalse(result.valid)
        self.assertTrue(any("Source changed during inspection" in error for error in result.errors))

    def test_validation_rejects_untracked_images_in_output(self) -> None:
        self.write_frame("acquisition", "R1.png", b"content")
        session = self.create_session()
        session.sync_acquisition(0)
        unexpected = self.output_root / "acquisition/stale.png"
        unexpected.write_bytes(b"stale")

        result = session.finish()

        self.assertFalse(result.valid)
        self.assertTrue(any("Unexpected image file" in error for error in result.errors))

    def test_restore_requires_metadata_beside_existing_manifest(self) -> None:
        self.write_frame("acquisition", "R1.png", b"content")
        first = self.create_session()
        first.save()
        first.metadata_path.unlink()

        resumed = self.create_session()
        with self.assertRaisesRegex(ValueError, "exists without"):
            resumed.restore()

    def test_roots_must_not_overlap(self) -> None:
        child_output = self.input_root / "filtered"
        with self.assertRaisesRegex(ValueError, "Output root cannot be inside"):
            validate_roots(self.input_root, child_output)

        outer_output = self.root
        with self.assertRaisesRegex(ValueError, "Input root cannot be inside"):
            validate_roots(self.input_root, outer_output)


if __name__ == "__main__":
    unittest.main()
