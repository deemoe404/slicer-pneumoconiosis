"""Image fidelity, current-reader isolation and the real isolated export worker."""
from contextlib import closing
import copy
import csv
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import uuid
from zipfile import ZIP_DEFLATED, ZipFile

import numpy as np
from PIL import Image
from pydicom.dataset import FileDataset, FileMetaDataset
from pydicom.uid import DigitalXRayImageStorageForPresentation, ExplicitVRLittleEndian, generate_uid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "PneumoconiosisAnnotator"))
from PneumoconiosisLib.core import AnnotationStore, empty_zones, scan_cases
from PneumoconiosisLib.labelme_export import export_labelme, label_file, render_image
from PneumoconiosisLib.dicom_source import verified_dicom_path
from PneumoconiosisLib.geometry import measurement_scale
from PneumoconiosisLib.runtime import worker_command


def write_image(path, **values):
    path.parent.mkdir(parents=True, exist_ok=True)
    meta = FileMetaDataset()
    meta.TransferSyntaxUID = ExplicitVRLittleEndian
    meta.MediaStorageSOPClassUID = DigitalXRayImageStorageForPresentation
    meta.MediaStorageSOPInstanceUID = generate_uid()
    ds = FileDataset(str(path), {}, file_meta=meta, preamble=b"\0" * 128)
    ds.SOPClassUID, ds.SOPInstanceUID = meta.MediaStorageSOPClassUID, meta.MediaStorageSOPInstanceUID
    ds.StudyInstanceUID, ds.SeriesInstanceUID = generate_uid(), generate_uid()
    ds.Modality, ds.Rows, ds.Columns = "DX", 8, 10
    ds.SamplesPerPixel, ds.PhotometricInterpretation = 1, "MONOCHROME2"
    ds.BitsAllocated, ds.BitsStored, ds.HighBit, ds.PixelRepresentation = 8, 8, 7, 0
    ds.WindowCenter, ds.WindowWidth = 128, 256
    pixels = np.arange(80, dtype=np.uint8).reshape(8, 10)
    ds.PixelData = pixels.tobytes()
    for key, value in values.items():
        setattr(ds, key, value)
    ds.save_as(path, enforce_file_format=True)
    return pixels


class MediaImportTests(unittest.TestCase):
    def test_media_relocation_preserves_reading_and_export_pixels(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            closing(AnnotationStore(Path(directory) / "project")) as store,
        ):
            root = Path(directory)
            source = root / "原片"
            loose = source / "IMG00001"
            other = source / "second.DICOM"
            write_image(loose)
            write_image(other)
            cases, _ = scan_cases(source)
            archived = next(case for case in cases if case["file_path"] == str(other.resolve()))
            expected_png = root / "expected.png"
            render_image(archived, expected_png)
            store.import_cases(cases)
            store.save(archived["case_id"], "reader-01", empty_zones(), quality={"grade": 1})
            member = "DICOM/IMG00002"
            with ZipFile(source / "媒体.zip", "w", ZIP_DEFLATED) as archive:
                archive.write(loose, "DICOM/IMG00001")
                archive.write(other, member)
                archive.writestr("DICOMDIR", b"Index")
                archive.writestr("__MACOSX/._IMG00002", b"metadata")
            other.unlink()
            source = source.rename(root / "已搬移")
            imported, _ = scan_cases(source)
            self.assertEqual([c["case_id"] for c in imported], [c["case_id"] for c in cases])
            self.assertEqual(sum("archive_member" in c for c in imported), 1)
            record = next(c for c in imported if "archive_member" in c)
            self.assertEqual(record["source_sha256"], archived["source_sha256"])
            with verified_dicom_path(record) as filename:
                self.assertEqual(hashlib.sha256(Path(filename).read_bytes()).hexdigest(), record["source_sha256"])
            self.assertFalse(Path(filename).exists())
            store.import_cases(imported)
            self.assertEqual(store.get(record["case_id"], "reader-01")["quality"]["grade"], 1)
            case_ids = [c["case_id"] for c in imported]
            bundle = store.export(root / "bundle", case_ids)
            with (bundle / "reader-01/reader-01-images.csv").open(encoding="utf-8-sig", newline="") as stream:
                rows = list(csv.DictReader(stream))
            row = next(row for row in rows if row["archive_member"])
            with ZipFile(source / row["source_relative_path"]) as archive:
                self.assertEqual(hashlib.sha256(archive.read(row["archive_member"][2:])).hexdigest(), row["source_sha256"])
            result = export_labelme(root / "labelme", store.export_snapshot(case_ids))
            image = Path(result["directory"]) / "reader-01" / (record["case_id"] + ".png")
            self.assertEqual(image.read_bytes(), expected_png.read_bytes())

    def test_conflicting_or_changed_archived_content_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory)
            image = source / "IMG"
            write_image(image)
            original = image.read_bytes()
            container = source / "media.zip"
            def write_member(data):
                with ZipFile(container, "w", ZIP_DEFLATED) as archive:
                    archive.writestr("DICOM/IMG", data)
            write_member(original)
            image.unlink()
            case = scan_cases(source)[0][0]
            write_member(original[:-1] + bytes([original[-1] ^ 1]))
            with self.assertRaisesRegex(ValueError, "已变化"):
                with verified_dicom_path(case):
                    self.fail("changed member was exposed")
            with self.assertRaisesRegex(ValueError, "已变化"):
                render_image(case, source / "invalid.png")
            image.write_bytes(original)
            with self.assertRaisesRegex(ValueError, "内容不同"):
                scan_cases(source)


class LabelmeTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.directory = Path(self.temporary.name)
        self.source = self.directory / "原片 输入"
        self.pixels = write_image(self.source / "批次 A/胸片.dcm")
        write_image(self.source / "批次 B/胸片.dcm")
        self.cases, _ = scan_cases(self.source)
        self.case = next(c for c in self.cases if "批次 A" in c["file_path"])
        self.store = AnnotationStore(self.directory / "project")
        self.store.import_cases(self.cases)
        self.circle = {"id": str(uuid.uuid4()), "kind": "circle", "label": "圆形小阴影 一",
                      "points_ijk": [[-.125, 3.5, 0], [2, 6, 0]]}
        self.polygon = {"id": str(uuid.uuid4()), "kind": "polygon", "label": "区域",
                        "points_ijk": [[2, 1, 0], [8, 1, 0], [6, 6, 0], [2, 6, 0]]}
        self.draft = {"id": str(uuid.uuid4()), "kind": "polygon", "label": "未画完",
                      "points_ijk": [[4, 3, 0], [5, 4, 0]]}
        self.store.save(self.case["case_id"], "reader-01", empty_zones(),
                        spatial_annotations=[self.circle, self.polygon, self.draft])

    def tearDown(self):
        self.store.close()
        self.temporary.cleanup()

    def snapshot(self):
        return self.store.export_snapshot([c["case_id"] for c in self.cases])

    def test_bundle_preserves_raster_coordinates_reader_isolation_and_snapshot(self):
        second = dict(self.circle, label="第二位读者", points_ijk=[[4, 3, 0], [8, 6, 0]])
        self.store.save(self.case["case_id"], "reader-02", empty_zones(), spatial_annotations=[second])
        self.store.save(self.case["case_id"], "reader-03", empty_zones(), display={"window": 10})
        snapshot = self.snapshot()
        self.store.save(self.case["case_id"], "reader-01", empty_zones(), spatial_annotations=[])
        events = []
        result = export_labelme(self.directory / "exports", snapshot, progress=lambda *p: events.append(p))
        bundle = Path(result["directory"])
        self.assertEqual(result["reader_count"], 2)
        self.assertEqual(result["skipped_count"], 1)
        self.assertEqual({p.name for p in bundle.iterdir()}, {"reader-01", "reader-02", "export-report.json"})
        self.assertEqual(events[-1], (6, 6))
        for reader in ("reader-01", "reader-02"):
            folder = bundle / reader
            self.assertEqual(len(list(folder.glob("*.json"))), 2)
            self.assertEqual(len(list(folder.glob("*.png"))), 2)
            path = folder / (self.case["case_id"] + ".json")
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertIsNone(data["imageData"])
            self.assertEqual((data["imageHeight"], data["imageWidth"]), (8, 10))
            self.assertEqual(data["reader_id"], reader)
            self.assertEqual(data["shapes"][0]["source_points_ijk"], (self.circle if reader == "reader-01" else second)["points_ijk"])
            self.assertEqual(len(data["shapes"][0]["points"]), 2)
            self.assertEqual(data["shapes"][0]["shape_type"], "circle")
            ends = np.asarray((self.circle if reader == "reader-01" else second)["points_ijk"])
            np.testing.assert_allclose(data["shapes"][0]["points"], [ends[:, :2].mean(axis=0), ends[1, :2]])
            if reader == "reader-01":
                self.assertEqual(data["shapes"][1]["points"], [p[:2] for p in self.polygon["points_ijk"]])
                self.assertTrue(data["flags"]["has_skipped_shapes"])
            with Image.open(folder / data["imagePath"]) as image:
                np.testing.assert_array_equal(np.asarray(image), self.pixels)
            unread = next(c for c in self.cases if c != self.case)
            empty = json.loads((folder / (unread["case_id"] + ".json")).read_text())
            self.assertEqual(empty["shapes"], [])
            self.assertFalse(empty["flags"]["case_complete"])
        text = (bundle / "export-report.json").read_text(encoding="utf-8")
        report = json.loads(text)
        self.assertNotIn(str(self.source), text)
        self.assertNotIn(self.case["sop_uid"], text)
        self.assertEqual({i["source_relative_path"] for i in report["images"]}, {"./批次 A/胸片.dcm", "./批次 B/胸片.dcm"})
        self.assertTrue(any(r["skipped_shapes"] for r in report["records"]))
        for case in self.cases:
            self.assertEqual(hashlib.sha256(Path(case["file_path"]).read_bytes()).hexdigest(), case["source_sha256"])

    def test_foreign_body_points_round_trip_as_separate_labels_and_coordinates(self):
        case_id, reader = self.case["case_id"], "reader-01"
        labels = [("foreign_body_point", "异物"), ("foreign_body_point", "异物"), ("opacity_point", "p")]
        annotations = [{"id": str(uuid.uuid4()), "kind": kind, "label": label, "points_ijk": [[i + .25, 2.5, 0]]}
                       for i, (kind, label) in enumerate(labels)]
        self.store.save(case_id, reader, empty_zones(), spatial_annotations=annotations, quality={"grade": 2})
        self.store.close()
        self.store = AnnotationStore(self.directory / "project")
        saved = self.store.get(case_id, reader)
        self.assertEqual(saved["schema_version"], 10)
        self.assertIsNone(saved["quality"]["grade"])
        self.assertEqual(saved["quality"]["defects"], ["异物"])
        native = self.store.export(self.directory / "exports", [case_id]) / reader
        with (native / (reader + "-spatial.csv")).open(encoding="utf-8-sig") as stream:
            rows = list(csv.DictReader(stream))
        self.assertEqual([(r["kind"], r["label"]) for r in rows], labels)
        self.assertEqual([(float(r["i"]), float(r["j"])) for r in rows], [(i + .25, 2.5) for i in range(3)])
        shapes, skipped = label_file(saved)
        self.assertFalse(skipped)
        for original, shape in zip(annotations, shapes["shapes"], strict=True):
            self.assertEqual(shape["shape_type"], "point")
            self.assertEqual((shape["source_kind"], shape["label"]), (original["kind"], original["label"]))
            self.assertEqual(shape["points"], [original["points_ijk"][0][:2]])
            self.assertIsNone(shape["measurement"])
        for invalid in (dict(annotations[0], label="p"), dict(annotations[0], kind="opacity_point"),
                        dict(annotations[0], points_ijk=[[0, 0, 0], [1, 1, 0]])):
            with self.assertRaises(ValueError):
                self.store.save(case_id, reader, empty_zones(), spatial_annotations=[invalid])
        self.assertEqual(self.store.get(case_id, reader)["spatial_annotations"], saved["spatial_annotations"])

    def test_non_square_pixels_export_same_physical_circle_without_resampling(self):
        record = self.store.get(self.case["case_id"], "reader-01")
        record["image"]["measurement_scale"] = measurement_scale({"PixelSpacing": [.2, .4]})
        label, _ = label_file(record)
        shape = label["shapes"][0]
        self.assertEqual((shape["source_kind"], shape["shape_type"], len(shape["points"])), ("circle", "polygon", 128))
        ends = np.asarray(self.circle["points_ijk"])[:, :2]
        center = ends.mean(axis=0)
        radius = np.linalg.norm((ends[1] - ends[0]) * [.4, .2]) / 2
        np.testing.assert_allclose(np.linalg.norm((np.asarray(shape["points"]) - center) * [.4, .2], axis=1), radius)
        self.assertAlmostEqual(shape["measurement"]["diameter"], 2 * radius)

    def test_png_inversion_and_rescale_keep_stored_pixel_order(self):
        path = self.source / "批次 A/胸片.dcm"
        write_image(path, PhotometricInterpretation="MONOCHROME1", RescaleSlope=2, RescaleIntercept=-100,
                    WindowCenter=None, WindowWidth=None, PixelSpacing=[.2, .4])
        case = next(c for c in scan_cases(self.source)[0] if "批次 A" in c["file_path"])
        # Remove empty window tags so the declared fallback is used.
        import pydicom
        ds = pydicom.dcmread(path)
        del ds.WindowCenter, ds.WindowWidth
        ds.save_as(path, enforce_file_format=True)
        case["source_sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
        output = self.directory / "inverted.png"
        render_image(case, output)
        with Image.open(output) as image:
            np.testing.assert_array_equal(np.asarray(image), np.rint((1 - self.pixels / 79) * 255).astype(np.uint8))

    def test_changed_or_missing_source_never_publishes_a_bundle(self):
        snapshot = self.snapshot()
        original = Path(self.case["file_path"])
        original.write_bytes(original.read_bytes() + b"changed")
        destination = self.directory / "exports"
        with self.assertRaisesRegex(ValueError, "原始胸片内容已变化"):
            export_labelme(destination, snapshot)
        self.assertTrue(all(p.name.startswith(".partial-labelme-") for p in destination.iterdir()))
        original.unlink()
        with self.assertRaises(FileNotFoundError):
            export_labelme(destination, snapshot)
        self.assertTrue(all(p.name.startswith(".partial-labelme-") for p in destination.iterdir()))

    def test_bad_shape_cannot_silently_disappear(self):
        snapshot = copy.deepcopy(self.snapshot())
        record = next(r for r in snapshot["packages"][0]["records"] if r["case_id"] == self.case["case_id"])
        record["spatial_annotations"][0]["points_ijk"] = [[100, 200, 0]]
        with self.assertRaisesRegex(ValueError, "超出胸片边界"):
            export_labelme(self.directory / "exports", snapshot)

    def test_real_worker_exports_labelme_and_native_export_remains_independent(self):
        snapshot = self.snapshot()
        snapshot_path = self.directory / "snapshot.json"
        snapshot_path.write_text(json.dumps(snapshot), encoding="utf-8")
        result = subprocess.run(worker_command(ROOT, "labelme", {"snapshot": str(snapshot_path),
                                "destination": str(self.directory / "labelme")}), text=True,
                                capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        events = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual(events[-1]["event"], "exported")
        self.assertTrue((Path(events[-1]["directory"]) / "reader-01" / (self.case["case_id"] + ".json")).is_file())
        native = self.store.export(self.directory / "native", [c["case_id"] for c in self.cases])
        self.assertTrue((native / "reader-01/reader-01.csv").is_file())
        self.assertEqual(list(native.rglob("*.png")), [])
