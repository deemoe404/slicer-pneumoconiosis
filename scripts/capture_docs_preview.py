"""Capture the real module with a synthetic fixture; run in an isolated Slicer process.

No patient images, existing projects or microphone input are used. The prepared
lung model runs on the ImageGen fixture only; this does not validate its accuracy.
Only docs/img/main.png is a delivery; fixture data stays under ignored local-data/qa.
"""
from pathlib import Path
import time
import traceback
import uuid

import numpy as np
import pydicom
from pydicom.dataset import FileDataset, FileMetaDataset
from pydicom.uid import DigitalXRayImageStorageForPresentation, ExplicitVRLittleEndian, generate_uid
import qt
import slicer
import vtk
from vtk.util.numpy_support import vtk_to_numpy

ROOT = Path(__file__).resolve().parents[1]


def events(seconds=.2):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        slicer.app.processEvents()
        time.sleep(.01)


def capture():
    fixture = ROOT / "local-data" / "qa" / "docs-preview" / uuid.uuid4().hex
    source = fixture / "input"
    source.mkdir(parents=True)
    reader = vtk.vtkPNGReader()
    reader.SetFileName(str(ROOT / "docs" / "img" / "synthetic-chest.png"))
    reader.Update()
    image = reader.GetOutput()
    columns, rows, _ = image.GetDimensions()
    channels = image.GetNumberOfScalarComponents()
    rgb = vtk_to_numpy(image.GetPointData().GetScalars()).reshape(rows, columns, channels)
    # PNG's VTK origin is bottom-left; DICOM stores its first row at the top.
    gray = rgb[..., :3].mean(axis=-1) if channels >= 3 else rgb[..., 0]
    pixels = np.flipud(gray).astype(np.uint16) * 16

    meta = FileMetaDataset()
    meta.MediaStorageSOPClassUID = DigitalXRayImageStorageForPresentation
    meta.MediaStorageSOPInstanceUID = generate_uid()
    meta.TransferSyntaxUID = ExplicitVRLittleEndian
    ds = FileDataset(str(source / "synthetic.dcm"), {}, file_meta=meta, preamble=b"\0" * 128)
    ds.SOPClassUID = meta.MediaStorageSOPClassUID
    ds.SOPInstanceUID = meta.MediaStorageSOPInstanceUID
    ds.StudyInstanceUID, ds.SeriesInstanceUID = generate_uid(), generate_uid()
    ds.Modality = "DX"
    ds.PatientName, ds.PatientID = "SYNTHETIC^DEMO", "SYNTHETIC-DEMO"
    ds.PatientOrientation = ["L", "F"]
    ds.SeriesDescription = "Synthetic documentation fixture - no patient data"
    ds.Rows, ds.Columns, ds.SamplesPerPixel = rows, columns, 1
    ds.PhotometricInterpretation = "MONOCHROME2"
    ds.BitsAllocated, ds.BitsStored, ds.HighBit, ds.PixelRepresentation = 16, 12, 11, 0
    ds.WindowCenter, ds.WindowWidth = 2048, 4096
    ds.PixelData = pixels.astype("<u2").tobytes()
    ds.save_as(ds.filename, enforce_file_format=True)
    ds.SOPInstanceUID = ds.file_meta.MediaStorageSOPInstanceUID = generate_uid()
    ds.save_as(str(source / "synthetic-next.dcm"), enforce_file_format=True)

    slicer.util.selectModule("PneumoconiosisAnnotator")
    widget = slicer.app.moduleManager().module("PneumoconiosisAnnotator").widgetRepresentation().self()
    widget.dataRoot = fixture / "settings"
    if not widget.openDirectory(source, fixture / "project", "reader-01"):
        raise RuntimeError("Synthetic documentation fixture could not be opened")

    from PneumoconiosisLib.core import ZONES
    deadline = time.monotonic() + 60
    while widget.features.partition.state is None and time.monotonic() < deadline:
        events(.1)
    if widget.features.jobs or widget.features.partition.state is None:
        raise RuntimeError("Demo lung segmentation failed or timed out: " + widget.saveLabel.text)
    partition = widget.features.partition.capture()
    zones = {zone: {"state": "scored", "grade": grade}
             for zone, grade in zip(ZONES, ("0/0", "1/1", "2/2", "0/1", "1/2", "2/3"))}
    widget.currentRecord = widget.store.save(
        widget.cases[0]["case_id"], widget.currentReader, zones,
        diagnosis={"stage": "壹期"}, quality={"grade": 2, "defects": ["吸气不足"]}, partition=partition)
    widget._populate()
    widget._restoreSpatial()
    widget.features.restore()
    widget.updateControls()

    window = slicer.util.mainWindow()
    window.setWindowTitle("尘肺胸片标注 · 合成演示")
    window.resize(1450, 1050)
    slicer.util.setPythonConsoleVisible(False)
    events(.5)
    widget.fitImage()
    view = slicer.app.layoutManager().sliceWidget("Red").sliceView()
    # Exercise Qt clicks in the displayed image (including high-DPI scaling).
    ras = vtk.vtkMatrix4x4()
    widget.volume.GetIJKToRASMatrix(ras)
    inverse = vtk.vtkMatrix4x4()
    inverse.DeepCopy(widget.markups.slice.GetXYToRAS())
    inverse.Invert()
    ratio = view.devicePixelRatioF()
    # Use a non-default zoom/pan to verify placement through the slice transform.
    node = widget.markups.slice
    fx, fy, fz = node.GetFieldOfView()
    node.SetFieldOfView(fx * .9, fy * .9, fz)
    ox, oy, oz = node.GetXYZOrigin()
    node.SetXYZOrigin(ox + 5, oy, oz)
    node.UpdateMatrices()
    events()
    inverse.DeepCopy(node.GetXYToRAS())
    inverse.Invert()
    assert not widget.aimEnabled.isChecked()
    widget.aimEnabled.click()
    placements = (("p", .30, .4, qt.QEvent.MouseButtonPress),
                  ("p", .303, .4, qt.QEvent.MouseButtonDblClick),
                  ("q", .60, .52, qt.QEvent.MouseButtonPress))
    viewport = view.VTKWidget()
    for label, i, j, press in placements:
        if widget.markups.point_type != label:
            widget.pointButtons[label].click()
        x, y, _, _ = inverse.MultiplyPoint(ras.MultiplyPoint([columns*i, rows*j, 0, 1]))
        pixel = qt.QPoint(round(x/ratio), round(view.height - 1 - y/ratio))
        global_pixel = view.mapToGlobal(pixel)
        local_pixel = viewport.mapFromGlobal(global_pixel)
        count_before = len(widget.markups.nodes)
        for kind, button, held in ((qt.QEvent.MouseMove, qt.Qt.NoButton, qt.Qt.NoButton),
                                   (press, qt.Qt.LeftButton, qt.Qt.LeftButton),
                                   (qt.QEvent.MouseButtonRelease, qt.Qt.LeftButton, qt.Qt.NoButton)):
            event = qt.QMouseEvent(kind, qt.QPointF(local_pixel), qt.QPointF(global_pixel),
                                   button, held, qt.Qt.NoModifier)
            slicer.app.sendEvent(viewport, event)
            if kind == press:
                assert widget.markups.lens.isVisible() and len(widget.markups.nodes) == count_before
                assert widget.markups.lens.geometry.center() == pixel
                assert viewport.cursor.shape() == qt.Qt.BlankCursor
        assert not widget.markups.lens.isVisible() and len(widget.markups.nodes) == count_before + 1
        assert viewport.cursor.shape() == qt.Qt.ArrowCursor
    slicer.app.sendEvent(widget.markups.escape, qt.QShortcutEvent(widget.markups.escape.key, widget.markups.escape.id()))
    assert widget.markups.point_type is None
    assert [p["label"] for p in widget.spatialState] == ["p", "p", "q"]
    assert all(n.GetLocked() for n in widget.markups.nodes.values())
    assert widget.spatialState[0]["points_ijk"] != widget.spatialState[1]["points_ijk"]
    widget.pointType.setCurrentIndex(2)
    assert widget.flushSave()
    from PneumoconiosisLib.labelme_export import label_file
    exported, skipped = label_file(widget.currentRecord)
    assert not skipped and [p["label"] for p in exported["shapes"]] == ["p", "p", "r"]
    for shape, (_label, i, j, _press) in zip(exported["shapes"], placements):
        assert shape["shape_type"] == "point" and np.allclose(shape["points"][0], [columns*i, rows*j], atol=4)
    ids = [p["id"] for p in widget.currentRecord["spatial_annotations"]]
    assert widget.finishMarkupButton.text == "调整位置"
    widget.finishMarkupButton.click()
    start = tuple(round(v) for v in inverse.MultiplyPoint(ras.MultiplyPoint([columns*.60, rows*.52, 0, 1]))[:2])
    end = tuple(round(v) for v in inverse.MultiplyPoint(ras.MultiplyPoint([columns*.64, rows*.55, 0, 1]))[:2])
    interactor = view.interactorStyle().GetInteractor()
    interactor.EnterEvent()
    interactor.SetEventPosition(*start)
    interactor.MouseMoveEvent()
    slicer.util.clickAndDrag(view, "Left", start, end, steps=10)
    events()
    assert widget.flushSave()
    moved = widget.currentRecord["spatial_annotations"][-1]
    assert np.allclose(moved["points_ijk"][0][:2], [columns*.64, rows*.55], atol=4), moved
    widget.finishMarkupButton.click()
    assert all(n.GetLocked() for n in widget.markups.nodes.values())
    widget.readerCombo.setCurrentIndex(widget.readerCombo.findData("reader-02"))
    assert widget.features.stage.value is None and not widget.spatialState
    widget.features.stage.buttons["无尘肺"].click()
    widget.features.qualityChoices.buttons[1].click()
    assert widget.flushSave()
    widget.readerCombo.setCurrentIndex(widget.readerCombo.findData("reader-01"))
    assert widget.features.stage.value == "壹期" and widget.features.defects["吸气不足"].isChecked()
    assert list(widget.markups.nodes) == ids
    assert widget._zonesFromUI() == zones
    assert not widget.previousButton.isEnabled() and widget.nextButton.isEnabled()
    widget.nextButton.click()
    assert widget.progressLabel.text == "第 2 张  /  共 2 张胸片" and not widget.nextButton.isEnabled()
    widget.previousButton.click()
    assert widget.progressLabel.text == "第 1 张  /  共 2 张胸片" and widget._zonesFromUI() == zones
    assert widget.rightLungDock.isVisible()
    assert widget.lungPanels["L"].mapToGlobal(qt.QPoint(0, 0)).x() < view.mapToGlobal(qt.QPoint(0, 0)).x()
    assert view.mapToGlobal(qt.QPoint(view.width - 1, 0)).x() < widget.lungPanels["R"].mapToGlobal(qt.QPoint(0, 0)).x()
    widget.fitImage()
    watermark = qt.QLabel("SYNTHETIC DEMO · 合成演示，非患者影像", view)
    watermark.setStyleSheet("color:#ffffff; background:#24394f; padding:8px 12px; font-size:16px;")
    watermark.adjustSize()
    watermark.move(20, 20)
    watermark.show()
    for width, height in ((1366, 768), (1920, 1080)):
        window.setFixedSize(width, height)
        events(.3)
        assert (window.width, window.height) == (width, height), (window.width, window.height, window.minimumSizeHint)
        widget.fitImage()
        events(.2)
        pos = widget.completeButton.mapTo(window, qt.QPoint(0, 0))
        assert widget.completeButton.height >= 48 and pos.y() > height * .75
        nav = widget.headerWidget.mapTo(window, qt.QPoint(0, 0))
        assert nav.x() >= width / 2 and height / 2 < nav.y() < pos.y()
        scroll = widget.reviewScroll.verticalScrollBar()
        scroll.setValue(scroll.maximum)
        events()
        assert widget.headerWidget.mapTo(window, qt.QPoint(0, 0)) == nav
        assert widget.completeButton.mapTo(window, qt.QPoint(0, 0)) == pos
        scroll.setValue(0)
        assert widget.features.audioWidget.collapsed
        assert widget.features.diagnosisWidget.width >= widget.features.diagnosisWidget.minimumSizeHint.width()
        assert window.grab().save(str(fixture / f"layout-{width}x{height}.png"))
    destination = ROOT / "docs" / "img" / "main.png"
    destination.parent.mkdir(parents=True, exist_ok=True)
    if not window.grab().save(str(destination)):
        raise RuntimeError("Documentation screenshot could not be saved")
    print("Synthetic documentation screenshot: " + str(destination), flush=True)
    assert not widget.completeCase() and "确认" in widget.saveLabel.text
    events()
    assert window.focusWidget() == widget.features.confirmButton, window.focusWidget()
    assert widget.features.confirm_partition()
    cid = widget.currentRecord["case_id"]
    widget.store.connection.executescript("CREATE TEMP TRIGGER reject_save BEFORE INSERT ON annotations BEGIN SELECT RAISE(ABORT, 'test save failure'); END;")
    widget.features.stage.buttons["无尘肺"].click()
    assert not widget.flushSave() and widget.retryButton.isVisible()
    widget.store.connection.execute("DROP TRIGGER reject_save")
    widget.retryButton.click()
    assert not widget.saveError
    assert widget.completeCase() and widget.currentIndex == 1
    assert widget.store.get(cid, "reader-01")["status"] == "complete"
    print("Layout and workflow checks passed: " + str(fixture), flush=True)
    assert widget.caseStatusLabel.text == "本张未完成"
    widget.previousButton.click()
    assert widget.caseStatusLabel.text == "本张已完成"
    widget.headerWidget.grab().save(str(fixture / "case-complete.png"))
    widget.readerCombo.setCurrentIndex(widget.readerCombo.findData("reader-02"))
    assert widget.caseStatusLabel.text == "本张未完成"
    widget.readerCombo.setCurrentIndex(widget.readerCombo.findData("reader-01"))
    assert widget.caseStatusLabel.text == "本张已完成"
    widget.features.stage.buttons["壹期"].click()
    assert widget.caseStatusLabel.text == "本张未完成"
    widget.headerWidget.grab().save(str(fixture / "case-draft.png"))
    widget.cleanup()


try:
    capture()
except Exception:
    traceback.print_exc()
    slicer.util.exit(1)
else:
    slicer.util.exit(0)
