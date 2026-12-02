import csv
import json
import sqlite3
import sys
import tempfile
import unittest
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "PneumoconiosisAnnotator"))
from PneumoconiosisLib.core import AnnotationStore, GRADES, GRADE_CODES, ZONES, completion_issues, empty_zones, freehand_vertex_count, polygon_issue, repaired_polygon, validate_complete


class PersistenceTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.directory = Path(self.temporary.name)
        self.store = AnnotationStore(self.directory)
        self.cases = [{"case_id": f"CXR-{i}", "source_sha256": str(i), "file_path": "/private/source.dcm",
                       "source_relative_path": f"批次 {i}/胸片.dcm",
                       "rows": 3000, "columns": 2500} for i in range(2)]
        self.store.import_cases(self.cases)

    def tearDown(self):
        self.store.close()
        self.temporary.cleanup()

    def test_diagnosis_and_defects_are_per_reader_and_exported(self):
        zones = {z: {"state": "not_scorable", "grade": None} for z in ZONES}
        for reader, stage, defects in (("a", "未明确", ["运动模糊"]), ("b", "壹期", ["吸气不足", "伪影"])):
            self.store.save("CXR-0", reader, zones, "complete", quality={"grade": 2, "defects": defects},
                            diagnosis={"stage": stage, "note": reader})
        folder = self.store.export(self.directory / "exports", ["CXR-0"])
        for reader, stage, defects in (("a", "未明确", "运动模糊"), ("b", "壹期", "吸气不足|伪影")):
            with (folder / reader / (reader + ".csv")).open(encoding="utf-8-sig") as stream:
                rows = list(csv.DictReader(stream))
            self.assertEqual(len(rows), 6)
            self.assertTrue(all((row["diagnosis_stage"], row["diagnosis_note"], row["quality_defects"]) ==
                                (stage, reader, defects) for row in rows))
        for quality, diagnosis, message in (({"grade": 4}, {"stage": "未明确"}, "缺陷"),
                ({"grade": 1}, {}, "最终诊断"), ({"grade": 3, "defects": ["其他"]}, {"stage": "壹期"}, "说明")):
            with self.assertRaisesRegex(ValueError, message):
                self.store.save("CXR-0", "a", zones, "complete", quality=quality, diagnosis=diagnosis)
        self.assertEqual(self.store.get("CXR-0", "a")["diagnosis"]["stage"], "未明确")

    def test_display_only_save_of_legacy_complete_record(self):
        zones = {z: {"state": "scored", "grade": "0/0"} for z in ZONES}
        record = self.store.save("CXR-0", "a", zones, quality={"grade": 3})
        for key in ("diagnosis", "updated_at"):
            del record[key]
        del record["quality"]["defects"]
        record.update(schema_version=6, status="complete")
        with self.store.connection:
            self.store.connection.execute("UPDATE annotations SET payload_json=?", (json.dumps(record),))
        saved = self.store.save("CXR-0", "a", zones, "complete", display={"zoom": 2}, quality=record["quality"])
        self.assertEqual(saved["status"], "complete")
        self.assertIsNone(saved["diagnosis"]["stage"])
        zones["LU"]["grade"] = "1/1"
        with self.assertRaisesRegex(ValueError, "缺陷"):
            self.store.save("CXR-0", "a", zones, "complete", quality=record["quality"])

    def test_every_grade_survives_restart_as_text(self):
        for grade in GRADES:
            zones = {z: {"state": "scored", "grade": grade} for z in ZONES}
            self.store.save("CXR-0", "reader-01", zones, "complete", diagnosis={"stage": "未明确"}, quality={"grade": 1, "reason": ""})
            self.store.close()
            self.store = AnnotationStore(self.directory)
            self.assertEqual(self.store.get("CXR-0", "reader-01")["zones"], zones)

    def test_unread_and_not_scorable_are_not_zero(self):
        zones = empty_zones()
        zones["RU"] = {"state": "not_scorable", "grade": None}
        self.store.save("CXR-0", "reader-01", zones)
        read = self.store.get("CXR-0", "reader-01")
        self.assertIsNone(read["zones"]["RU"]["grade"])
        self.assertEqual(read["zones"]["RM"]["state"], "unread")
        with self.assertRaises(ValueError):
            validate_complete(zones)
        zones = {z: {"state": "not_scorable", "grade": None} for z in ZONES}
        validate_complete(zones)
        saved = self.store.save("CXR-0", "reader-01", zones, "complete", diagnosis={"stage": "未明确"}, quality={"grade": 4, "defects": ["运动模糊"]})
        self.assertEqual(saved["status"], "complete")
        self.assertEqual(saved["audio"], [])
        self.assertNotIn("note", saved)

    def test_large_opacity_and_grade_are_independent(self):
        zones = empty_zones()
        zones["LU"]["large_opacity"] = True
        self.store.save("CXR-0", "a", zones)
        folder = self.store.export(self.directory / "exports", ["CXR-0"]) / "a"
        record = json.loads((folder / "a.json").read_text())["records"][0]
        self.assertEqual((record["schema_version"], record["reading_state"], record["zones"]), (9, "draft", zones))
        zones.update({z: {"state": "scored", "grade": "1/2"} for z in ZONES if z != "LU"})
        validate_complete(zones)
        zones["LU"].update(state="scored", grade="0/0")
        self.store.save("CXR-0", "a", zones, "complete", quality={"grade": 1}, diagnosis={"stage": "未明确"})
        folder = self.store.export(self.directory / "exports", ["CXR-0"]) / "a"
        with (folder / "a.csv").open(encoding="utf-8-sig") as stream:
            rows = {row["zone"]: row for row in csv.DictReader(stream)}
        self.assertEqual((rows["LU"]["profusion_code"], rows["LU"]["large_opacity"]), (GRADE_CODES["0/0"], "1"))
        self.assertEqual(rows["RU"]["large_opacity"], "0")
        del zones["LU"]["large_opacity"]
        self.store.save("CXR-0", "a", zones)
        self.assertEqual(self.store.get("CXR-0", "a")["zones"], zones)

    def test_old_exclusive_large_opacity_reopens_as_checked_without_a_grade(self):
        record = self.store.save("CXR-0", "a", empty_zones())
        record["schema_version"] = 8
        record["zones"]["RU"] = {"state": "large_opacity", "grade": None}
        record["zones"]["LU"] = {"state": "not_scorable", "grade": None}
        old_payload = json.dumps(record)
        with self.store.connection:
            self.store.connection.execute("UPDATE annotations SET payload_json=?", (old_payload,))
            self.store.connection.execute("UPDATE revisions SET payload_json=?", (old_payload,))
        bundle = self.store.export(self.directory / "exports", ["CXR-0"]) / "a" / "a.json"
        package = json.loads(bundle.read_text())
        current = package["records"][0]
        self.assertEqual(current["zones"]["RU"], {"state": "unread", "grade": None, "large_opacity": True})
        self.assertEqual(current["zones"]["LU"], record["zones"]["LU"])
        self.assertEqual(current["schema_version"], 9)
        self.assertEqual(package["history"][0]["annotation"], record)

    def test_readers_and_cases_remain_independent(self):
        zones = empty_zones()
        zones["LU"] = {"state": "scored", "grade": "2/3"}
        self.store.save("CXR-0", "reader-01", zones)
        self.assertEqual(self.store.get("CXR-0", "reader-02")["zones"], empty_zones())
        self.assertEqual(self.store.get("CXR-1", "reader-01")["zones"], empty_zones())

    def test_completion_reports_all_missing_fields_and_preserves_optional_inputs(self):
        zones = empty_zones()
        zones["RU"] = {"state": "not_scorable", "grade": None}
        shape = self.spatial(points=[[100, 100, 0], [200, 200, 0]])
        pending = {"state": "pending_review"}
        issues = completion_issues(zones, None, [shape], pending, self.cases[0])
        self.assertEqual(set(issues), {"ratings", "quality", "spatial", "partition", "diagnosis"})
        self.assertEqual(zones["RM"]["state"], "unread")
        for zone in ZONES[1:]:
            zones[zone] = {"state": "scored", "grade": "0/0"}
        issues = completion_issues(zones, {"grade": 4, "defects": ["运动模糊"]}, [self.spatial()], None, self.cases[0], {"stage": "未明确"})
        self.assertEqual(issues, {})
        self.store.save("CXR-0", "reader-01", zones, "complete", diagnosis={"stage": "未明确"}, quality={"grade": 4, "defects": ["运动模糊"]})
        self.assertEqual(self.store.get("CXR-0", "reader-01")["status"], "complete")

    def test_invalid_input_never_overwrites_saved_record(self):
        self.store.save("CXR-0", "r", empty_zones())
        invalid = empty_zones()
        invalid["RU"] = {"state": "scored", "grade": "4/4"}
        with self.assertRaises(ValueError):
            self.store.save("CXR-0", "r", invalid)
        self.assertEqual(self.store.get("CXR-0", "r")["zones"], empty_zones())

    def test_failed_transaction_keeps_previous_rating_and_revision(self):
        self.store.save("CXR-0", "r", empty_zones())
        self.store.connection.executescript("CREATE TRIGGER reject_revision BEFORE INSERT ON revisions BEGIN SELECT RAISE(ABORT, 'forced disk failure'); END;")
        changed = empty_zones()
        changed["RU"] = {"state": "scored", "grade": "1/0"}
        with self.assertRaises(sqlite3.DatabaseError):
            self.store.save("CXR-0", "r", changed)
        self.assertEqual(self.store.get("CXR-0", "r")["zones"], empty_zones())
        self.assertEqual(self.store.connection.execute("SELECT count(*) FROM revisions").fetchone()[0], 1)

    def test_changed_source_is_rejected_atomically(self):
        changed = [dict(self.cases[0], source_sha256="changed"), self.cases[1]]
        with self.assertRaises(ValueError):
            self.store.import_cases(changed)
        row = self.store.connection.execute("SELECT metadata_json FROM cases WHERE case_id='CXR-0'").fetchone()
        self.assertEqual(json.loads(row[0])["source_sha256"], "0")

    def test_export_includes_unread_preserves_grades_and_protects_spreadsheets(self):
        zones = {z: {"state": "scored", "grade": GRADES[i]} for i, z in enumerate(ZONES)}
        shape = dict(self.spatial(), label='=HYPERLINK("example")')
        self.store.save("CXR-0", "r", zones, "complete", diagnosis={"stage": "未明确"}, quality={"grade": 1, "reason": ""}, spatial_annotations=[shape])
        bundle = self.store.export(self.directory / "exports", [c["case_id"] for c in self.cases]) / "r"
        paths = [bundle / name for name in ("r.csv", "r.json", "r-spatial.csv", "r-images.csv")]
        rows = list(csv.DictReader(paths[0].read_text(encoding="utf-8-sig").splitlines()))
        package = json.loads(paths[1].read_text())
        self.assertEqual(len(rows), 12)
        self.assertEqual(rows[0]["profusion_code"], GRADE_CODES["0/-"])
        vertices = list(csv.DictReader(paths[2].read_text(encoding="utf-8-sig").splitlines()))
        self.assertTrue(vertices[0]["label"].startswith("'="))
        self.assertNotIn("note", rows[0])
        self.assertEqual(package["records"][0]["zones"], zones)
        self.assertEqual(package["records"][1]["zones"], empty_zones())
        self.assertEqual(package["records"][0]["spatial_annotations"][0]["label"], '=HYPERLINK("example")')
        self.assertEqual(package["schema_version"], 7)
        self.assertNotIn("note", package["records"][0])
        self.assertNotIn("/private/source", paths[1].read_text())
        self.assertEqual(len(package["history"]), 1)

    def test_image_index_preserves_paths_after_restart_and_uses_only_current_cases(self):
        self.cases[1]["source_relative_path"] = '=原片, "一".dcm'
        self.store.import_cases(self.cases)
        self.store.save("CXR-1", "r", empty_zones(), quality={"grade": 1})
        self.store.close()
        self.store = AnnotationStore(self.directory)
        bundle = self.store.export(self.directory / "exports", ["CXR-1"]) / "r"
        paths = [bundle / name for name in ("r.csv", "r.json", "r-spatial.csv", "r-images.csv")]
        self.assertTrue(paths[3].name.endswith("-images.csv"))
        with paths[3].open(encoding="utf-8-sig", newline="") as stream:
            images = list(csv.DictReader(stream))
        self.assertEqual(images, [{"case_id": "CXR-1", "source_relative_path": './=原片, "一".dcm',
                                   "source_sha256": "1"}])
        with paths[0].open(encoding="utf-8-sig", newline="") as stream:
            scores = list(csv.DictReader(stream))
        self.assertEqual(len(scores), 6)
        self.assertEqual({row["case_id"] for row in scores}, {row["case_id"] for row in images})
        package = json.loads(paths[1].read_text(encoding="utf-8"))
        self.assertEqual(package["records"][0]["zones"], empty_zones())
        self.assertNotIn("source_relative_path", paths[1].read_text(encoding="utf-8"))
        self.assertNotIn("/private/source", paths[3].read_text(encoding="utf-8"))

    def test_missing_source_relative_path_stops_export_before_publishing_bundle(self):
        del self.cases[0]["source_relative_path"]
        self.store.import_cases(self.cases)
        self.store.save("CXR-0", "r", empty_zones(), quality={"grade": 1})
        destination = self.directory / "exports"
        with self.assertRaisesRegex(ValueError, "重新打开胸片目录"):
            self.store.export(destination, ["CXR-0"])
        self.assertEqual(list(destination.iterdir()), [])

    def test_export_groups_active_readers_and_ignores_navigation_and_other_cases(self):
        self.store.import_cases([dict(self.cases[0], case_id="CXR-outside")])
        self.store.save("CXR-0", "reader-01", empty_zones(), quality={"grade": 2})
        zones = empty_zones()
        zones["RU"] = {"state": "not_scorable", "grade": None}
        self.store.save("CXR-1", "reader-02", zones)
        self.store.save("CXR-0", "reader-03", empty_zones(), display={"window": 100, "level": 50})
        self.store.save("CXR-outside", "reader-04", empty_zones(), quality={"grade": 1})
        self.store.set_preference("reader", "reader-03")
        bundle = self.store.export(self.directory / "exports", ["CXR-0", "CXR-1"])
        self.assertRegex(bundle.name, r"^\d{8}-\d{6}-\d{6}$")
        self.assertEqual({p.name for p in bundle.iterdir()}, {"reader-01", "reader-02", "manifest.json", "交付说明.txt"})
        from PneumoconiosisLib.core import file_sha256
        manifest = json.loads((bundle / "manifest.json").read_text(encoding="utf-8"))
        self.assertFalse(manifest["includes_source_images"])
        self.assertEqual(manifest["case_count"], 2)
        self.assertEqual(manifest["readers"][0]["status_counts"], {"complete": 0, "draft": 1, "unread": 1})
        self.assertEqual({item["path"] for item in manifest["files"]},
                         {p.relative_to(bundle).as_posix() for p in bundle.rglob("*") if p.is_file() and p.name != "manifest.json"})
        for item in manifest["files"]:
            self.assertEqual(item["sha256"], file_sha256(bundle / item["path"]))
        for reader in ("reader-01", "reader-02"):
            folder = bundle / reader
            self.assertEqual({p.name for p in folder.iterdir()},
                             {f"{reader}.csv", f"{reader}.json", f"{reader}-spatial.csv", f"{reader}-images.csv"})
            package = json.loads((folder / f"{reader}.json").read_text(encoding="utf-8"))
            self.assertEqual(package["reader_id"], reader)
            self.assertEqual([r["case_id"] for r in package["records"]], ["CXR-0", "CXR-1"])
            self.assertTrue(all(r["reader_id"] == reader for r in package["records"]))
            self.assertEqual(len(package["history"]), 1)
            self.assertEqual(package["history"][0]["annotation"]["reader_id"], reader)
            with (folder / f"{reader}.csv").open(encoding="utf-8-sig", newline="") as stream:
                rows = list(csv.DictReader(stream))
            self.assertEqual(len(rows), 12)
            self.assertEqual({row["reader_id"] for row in rows}, {reader})
            if reader == "reader-01":
                self.assertEqual(package["records"][0]["quality"]["grade"], 2)
                self.assertEqual(package["records"][1]["zones"], empty_zones())
            else:
                self.assertIsNone(package["records"][0]["quality"]["grade"])
                self.assertEqual(package["records"][1]["zones"], zones)

    def test_export_retains_reader_whose_actual_annotation_remains_only_in_history(self):
        self.store.save("CXR-0", "reader-02", empty_zones(), spatial_annotations=[self.spatial()])
        self.store.save("CXR-0", "reader-02", empty_zones(), spatial_annotations=[])
        bundle = self.store.export(self.directory / "exports", ["CXR-0"])
        package = json.loads((bundle / "reader-02/reader-02.json").read_text(encoding="utf-8"))
        self.assertEqual(package["records"][0]["spatial_annotations"], [])
        self.assertEqual(len(package["history"]), 2)
        self.assertEqual(len(package["history"][0]["annotation"]["spatial_annotations"]), 1)

    def test_export_without_actual_reading_does_not_publish_an_empty_bundle(self):
        destination = self.directory / "exports"
        with self.assertRaisesRegex(ValueError, "还没有实际阅片记录"):
            self.store.export(destination, ["CXR-0"])
        self.store.save("CXR-0", "reader-01", empty_zones(), display={"window": 100, "level": 50})
        with self.assertRaisesRegex(ValueError, "还没有实际阅片记录"):
            self.store.export(destination, ["CXR-0"])
        self.assertEqual(list(destination.iterdir()), [])

    def spatial(self, kind="polygon", points=None):
        return {"id": uuid.uuid4().hex, "kind": kind, "label": "region",
                "points_ijk": points or [[100, 200, 0], [400, 250, 0], [200, 500, 0]]}

    def test_spatial_restart_reader_case_isolation_and_vertex_export(self):
        point = self.spatial("circle", [[-0.125, 350.5, 0], [20, 380, 0]])
        polygon = self.spatial()
        self.store.save("CXR-0", "r", empty_zones(), spatial_annotations=[point, polygon])
        self.store.close()
        self.store = AnnotationStore(self.directory)
        annotations = self.store.get("CXR-0", "r")["spatial_annotations"]
        self.assertEqual(annotations[0]["points_ijk"], point["points_ijk"])
        self.assertEqual(annotations[1]["state"], "ready")
        self.assertEqual(self.store.get("CXR-1", "r")["spatial_annotations"], [])
        self.assertEqual(self.store.get("CXR-0", "other")["spatial_annotations"], [])
        bundle = self.store.export(self.directory / "exports", ["CXR-0", "CXR-1"]) / "r"
        paths = [bundle / name for name in ("r.csv", "r.json", "r-spatial.csv", "r-images.csv")]
        vertices = list(csv.DictReader(paths[2].read_text(encoding="utf-8-sig").splitlines()))
        self.assertEqual(len(vertices), 5)
        self.assertEqual(float(vertices[0]["i"]), -0.125)
        self.assertEqual(vertices[0]["measurement_method"], "circle_diameter")
        self.assertEqual(vertices[0]["measurement_unit"], "px")
        self.assertAlmostEqual(float(vertices[0]["diameter"]), (20.125 ** 2 + 29.5 ** 2) ** .5)
        package = json.loads(paths[1].read_text())
        self.assertEqual(package["coordinate_system"]["index_base"], 0)
        self.assertEqual(package["records"][0]["image"]["measurement_scale"]["unit"], "px")
        self.assertEqual(package["records"][0]["spatial_annotations"], annotations)

    def test_unfinished_or_crossed_region_autosaves_as_draft_but_cannot_complete(self):
        zones = {z: {"state": "scored", "grade": "0/0"} for z in ZONES}
        for points in ([[100, 100, 0]], [[100, 100, 0], [200, 200, 0]],
                       [[100, 100, 0], [300, 300, 0], [100, 300, 0], [300, 100, 0]],
                       [[100, 100, 0], [200, 100, 0], [300, 100, 0]]):
            shape = self.spatial(points=points)
            saved = self.store.save("CXR-0", "r", zones, spatial_annotations=[shape])
            self.assertEqual(saved["spatial_annotations"][0]["state"], "draft")
            with self.assertRaises(ValueError):
                self.store.save("CXR-0", "r", zones, "complete", spatial_annotations=[shape], quality={"grade": 1, "reason": ""})
        self.assertIsNone(polygon_issue([[0, 0, 0], [100, 0, 0], [100, 100, 0], [0, 100, 0]]))

    def test_polygon_validation_tracks_edits_to_the_same_vertex_list(self):
        points = [[0, 0], [20, 0], [20, 20], [0, 20]]
        self.assertIsNone(polygon_issue(points))
        points[1][:] = [0, 20]
        self.assertIn("重合", polygon_issue(points))
        points[1][:] = [20, 0]
        self.assertIsNone(polygon_issue(points))

    def test_freehand_release_clips_only_a_short_invalid_finishing_hook(self):
        outline = [(0, 0), (22, -8), (43, -6), (55, 9), (58, 24), (49, 42),
                   (33, 49), (15, 46), (-2, 38), (-11, 24), (-9, 13), (-4, 8), (4, 4)]
        hooked = outline + [(11, 1), (14, 7)]
        self.assertIsNotNone(polygon_issue(hooked))
        self.assertEqual(freehand_vertex_count(hooked, 4), len(outline))
        self.assertIsNone(polygon_issue(outline))
        concave = outline + [(12, 4)]
        self.assertIsNone(polygon_issue(concave))
        for stroke in (outline, concave, [(0, 0), (40, 40), (0, 40), (40, 0)],
                       [(0, 0), (8, 8), (0, 8), (8, 0)], [(0, 0), (5, 0)]):
            self.assertEqual(freehand_vertex_count(stroke, 4), len(stroke))

    def test_small_crossing_loop_repairs_only_the_local_geometry(self):
        path = [(0, 0), (48, 0), (62, 0), (55, 8), (55, -5), (75, -5),
                (100, 0), (100, 100), (65, 77), (0, 100)]
        main = [(55, 0), *path[4:], *path[:2]]
        # Include a stroke sampled exactly at the crossing on one or both passes.
        for stroke in (path, [*path[:2], (55, 0), *path[2:]],
                       [*path[:2], (55, 0), *path[2:4], (55, 0), *path[4:]]):
            for scale in (.5, 10):
                points = [(10 + x * scale, 20 + y * scale, 0) for x, y in stroke]
                expected = [(10 + x * scale, 20 + y * scale, 0) for x, y in main]
                for shift in range(len(points)):
                    rotated = points[shift:] + points[:shift]
                    for trace, ring in ((rotated, expected), (rotated[::-1], expected[::-1])):
                        repaired = repaired_polygon(trace)
                        self.assertIsNotNone(repaired)
                        start = ring.index(repaired[0])
                        self.assertEqual(list(repaired), ring[start:] + ring[:start])
                        self.assertIsNone(polygon_issue(repaired))

    def test_freehand_tips_inside_closed_outline(self):
        # Recreate the supplied stroke: down the inside, around the outline,
        # then back through the junction to finish inside the same region.
        path = [(128, 105), (90, 177), (78, 213), (77, 255), (100, 296),
                (143, 313), (191, 310), (241, 283), (270, 225), (270, 211),
                (219, 158), (163, 73), (131, 46), (82, 40), (53, 67),
                (40, 103), (51, 151), (73, 188), (95, 203), (139, 208),
                (156, 173), (156, 146), (146, 131)]
        for direction in (path, path[::-1]):
            points = [(x, y, 0) for x, y in direction]
            self.assertIsNotNone(polygon_issue(points))
            fixed = repaired_polygon(points)
            self.assertIsNotNone(fixed)
            self.assertIsNone(polygon_issue(fixed))
            outer = [(x, y, 0) for x, y in path[2:18]]
            self.assertEqual(list(fixed[1:]), outer if direction == path else outer[::-1])

    def test_repair_preserves_valid_polygons_and_ambiguous_drafts(self):
        for outline in (
            [(0, 0), (40, 0), (40, 40), (20, 15), (0, 40)],  # Valid concavity
            [(0, 0), (100, 100), (0, 100), (100, 0)],         # Comparable lobes
            [(0, 0), (48, 0), (56, 0), (55, 85), (55, -5), (100, 0), (100, 100), (0, 100)],  # Long spike
            [(0, 0), (80, 0), (40, 7), (40, -4), (20, -4), (20, 8), (0, 80)],  # Two crossings
            [(0, 0), (80, 0), (20, 0), (90, 0), (90, 100), (0, 100)],          # Overlap
            [(0, 0), (20, 10)],
        ):
            with self.subTest(outline=outline):
                self.assertIsNone(repaired_polygon([(x, y, 0) for x, y in outline]))

    def test_bad_spatial_coordinate_cannot_overwrite_and_deletion_is_audited(self):
        point = self.spatial("circle", [[100, 200, 0], [120, 240, 0]])
        self.store.save("CXR-0", "r", empty_zones(), spatial_annotations=[point])
        for coordinates in ([float("nan"), 200, 0], [2501, 200, 0], [100, -1, 0], [100, 200, 1]):
            invalid = dict(point, points_ijk=[coordinates])
            with self.assertRaises(ValueError):
                self.store.save("CXR-0", "r", empty_zones(), spatial_annotations=[invalid])
            self.assertEqual(self.store.get("CXR-0", "r")["spatial_annotations"][0]["points_ijk"], point["points_ijk"])
        self.store.save("CXR-0", "r", empty_zones(), spatial_annotations=[])
        self.assertEqual(self.store.get("CXR-0", "r")["spatial_annotations"], [])
        self.assertEqual(self.store.connection.execute("SELECT count(*) FROM revisions").fetchone()[0], 2)


if __name__ == "__main__":
    unittest.main()
