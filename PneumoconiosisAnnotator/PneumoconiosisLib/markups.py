"""Native Slicer Markups, stored in the source radiograph's pixel coordinates."""
from __future__ import annotations

import math
import uuid

import numpy as np
import qt
import slicer
import vtk

from .aim_lens import AimLens
from .core import POINT_KIND_BY_LABEL, freehand_vertex_count, repaired_polygon, shape_issue
from .geometry import POINT_KINDS, circle_geometry, measure, measurement_text


MARKUP_COLORS = {"p": "#46cfff", "q": "#ffc04a", "r": "#e279ff",
                  "s": "#41de95", "t": "#ff7058", "u": "#8294ff", "异物": "#b9ee38"}
REGION_TYPES = ("s", "t", "u")
MARKUP_NODE_CLASSES = {"circle": "vtkMRMLMarkupsShapeNode", "polygon": "vtkMRMLMarkupsClosedCurveNode",
                       **dict.fromkeys(POINT_KINDS, "vtkMRMLMarkupsFiducialNode")}
STROKE_SPACING = 4  # logical screen pixels


def _style_markup(display, kind, label):
    """Apply the image style and report whether color identifies the label."""
    colored = POINT_KIND_BY_LABEL.get(label) == kind or (kind == "polygon" and label in REGION_TYPES)
    if colored:
        color = qt.QColor(MARKUP_COLORS[label])
        rgb = (color.redF(), color.greenF(), color.blueF())
        display.SetSelectedColor(*rgb)
        display.SetActiveColor(*rgb)
        display.SetGlyphScale(.42 if kind in POINT_KINDS else .28)
        display.SetLineThickness(.8)
    else:
        display.SetSelectedColor(*((.35, .85, 1.) if kind == "circle" else (1., .78, .25)))
        display.SetActiveColor(1., .35, .4)
        display.SetGlyphScale(1.5)
        display.SetLineThickness(.2)
    display.SetColor(*display.GetSelectedColor())
    return colored


class ImageMarkups(qt.QWidget):
    def __init__(self, changed, selection_changed):
        super().__init__()
        self.changed = changed
        self.selection_changed = selection_changed
        self.nodes = {}
        self.observers = {}
        self.volume = None
        self.selected_id = None
        self.placing_id = None
        self.editing_point_id = None
        self.updating = False
        self.last_snapshot = []
        self.point_type = None
        self.stroke = None
        self.labels = {}
        self.image = {}
        self.view = slicer.app.layoutManager().sliceWidget("Red").sliceView()
        self.slice = slicer.app.layoutManager().sliceWidget("Red").mrmlSliceNode()
        self.lens = AimLens(self.view)
        self.aiming = False
        self.aim_enabled = False
        self.aim_zoom = 3
        self.aim_line_width = 1
        self.viewport = self.view.VTKWidget()
        self.viewport.installEventFilter(self)
        self.view.installEventFilter(self)
        self.escape = qt.QShortcut(qt.QKeySequence("Esc"), self.view)
        self.escape.setEnabled(False)
        self.escape.connect("activated()", self.finish)
        self.view_observer = self.slice.AddObserver(vtk.vtkCommand.ModifiedEvent, self._position_labels)
        self.interaction = slicer.app.applicationLogic().GetInteractionNode()
        self.interaction_observer = self.interaction.AddObserver(vtk.vtkCommand.ModifiedEvent, self._interaction_changed)

        @vtk.calldata_type(vtk.VTK_OBJECT)
        def removed(_scene, _event, node):
            if not self.updating:
                identifier = next((key for key, value in self.nodes.items() if value == node), None)
                if identifier:
                    self.remove(identifier)

        self.removed_callback = removed
        self.scene_observer = slicer.mrmlScene.AddObserver(slicer.vtkMRMLScene.NodeRemovedEvent, removed)

    def close(self):
        self.clear()
        self.interaction.RemoveObserver(self.interaction_observer)
        slicer.mrmlScene.RemoveObserver(self.scene_observer)
        self.slice.RemoveObserver(self.view_observer)
        self.viewport.removeEventFilter(self)
        self.view.removeEventFilter(self)
        self.escape.deleteLater()
        self.lens.deleteLater()

    def clear(self):
        self.updating = True
        try:
            self.finish()
            for identifier, node in self.nodes.items():
                for observer in self.observers[identifier]:
                    node.RemoveObserver(observer)
                slicer.mrmlScene.RemoveNode(node)
            self.nodes.clear()
            self.observers.clear()
            for label in self.labels.values():
                label.hide()
                label.deleteLater()
            self.labels.clear()
            self.selected_id = None
            self.volume = None
            self.last_snapshot = []
        finally:
            self.updating = False

    def restore(self, volume, records, image):
        scene = slicer.mrmlScene
        # ExtraMarkups initializes circle displays on individual scene node-added events.
        batch = not any(record["kind"] == "circle" for record in records)
        if batch:
            scene.StartState(scene.BatchProcessState)
        try:
            self.clear()
            self.updating = True
            self.volume = volume
            self.image = image
            matrix = vtk.vtkMatrix4x4()
            volume.GetIJKToRASMatrix(matrix)
            for record in records:
                node = self._create_node(record["id"], record["kind"], record["label"])
                self._set_points_ijk(node, record["points_ijk"], matrix)
            self.last_snapshot = self.capture()
            self._update_visuals()
        finally:
            if batch:
                scene.EndState(scene.BatchProcessState)
            self.updating = False
        self.select(next(iter(self.nodes), None))

    def _create_node(self, identifier, kind, label):
        node = slicer.mrmlScene.AddNewNodeByClass(MARKUP_NODE_CLASSES[kind], label)
        if node is None:
            raise RuntimeError("ExtraMarkups 未加载，请先准备项目依赖并使用项目启动器打开。")
        node.SetAttribute("PneumoconiosisAnnotationID", identifier)
        node.SetAttribute("PneumoconiosisKind", kind)
        node.SetAttribute("PneumoconiosisCaseID", self.volume.GetName())
        node.SetName(label)
        if kind in POINT_KINDS:
            node.SetLocked(True)
        node.CreateDefaultDisplayNodes()
        if kind == "circle":
            node.SetShapeName(node.Ring)
            node.SetRadiusMode(node.Circumferential)
            node.SetDrawMode2D(node.Projection)
            node.SetResolution(128)
        elif kind == "polygon":
            node.SetCurveTypeToLinear()
        for index in range(node.GetNumberOfMeasurements()):
            node.GetNthMeasurement(index).SetEnabled(False)
        display = node.GetDisplayNode()
        display.AddViewNodeID(slicer.app.layoutManager().sliceWidget("Red").mrmlSliceNode().GetID())
        _style_markup(display, kind, label)
        display.SetTextScale(1.7)
        display.SetPointLabelsVisibility(False)
        display.SetPropertiesLabelVisibility(False)
        display.SetFillOpacity(0.08)
        self.nodes[identifier] = node
        label_widget = qt.QLabel(self.view)
        label_widget.setAttribute(qt.Qt.WA_TransparentForMouseEvents)
        color = "#72dfff" if kind == "circle" else "#ffcf65"
        label_widget.setStyleSheet(f"color:{color}; background:rgba(15,22,30,190); border-radius:3px; padding:2px 4px; font-size:12px;")
        self.labels[identifier] = label_widget
        self.observers[identifier] = [node.AddObserver(event, self._node_changed) for event in (
            node.PointModifiedEvent, node.PointPositionDefinedEvent, node.PointRemovedEvent, vtk.vtkCommand.ModifiedEvent)]
        return node

    def _update_visuals(self):
        records = self.last_snapshot
        present = {record["id"] for record in records}
        for identifier in self.nodes.keys() - present:
            self.labels[identifier].hide()
        for record in records:
            identifier, points = record["id"], record["points_ijk"]
            display = self.nodes[identifier].GetDisplayNode()
            if _style_markup(display, record["kind"], record["label"]):
                self.labels[identifier].clear()
                self.labels[identifier].hide()
                continue
            valid = not shape_issue(record["kind"], points)
            size = measurement_text(measure(record["kind"], points, self.image)) if valid else "草稿"
            self.labels[identifier].setText(record["label"] + (" · " + size if size else ""))
            self.labels[identifier].adjustSize()
            if record["kind"] == "circle":
                self._constrain_circle(self.nodes[identifier], points, valid)
        self._position_labels()

    def _constrain_circle(self, node, points, valid):
        """ExtraMarkups Ring uses two diameter endpoints and a third point for its plane.

        The chest image already defines that plane. Derive, hide and lock its third
        point so clinicians only place/edit the two actual diameter endpoints.
        """
        if not valid:
            if node.GetNumberOfControlPoints() > 2:
                node.RemoveNthControlPoint(2)
            return
        matrix = vtk.vtkMatrix4x4()
        self.volume.GetIJKToRASMatrix(matrix)
        ends = np.array([matrix.MultiplyPoint(p + [1])[:3] for p in points])
        normal = np.cross([matrix.GetElement(i, 0) for i in range(3)],
                          [matrix.GetElement(i, 1) for i in range(3)])
        normal /= np.linalg.norm(normal)
        plane_point = ends.mean(axis=0) + np.cross(normal, ends[1] - ends[0]) / 2
        state = node.StartModify()
        try:
            if node.GetNumberOfControlPoints() < 3:
                node.AddControlPointWorld(vtk.vtkVector3d(*plane_point))
            else:
                node.SetNthControlPointPositionWorld(2, *plane_point)
            node.SetNthControlPointVisibility(2, False)
            node.SetNthControlPointLocked(2, True)
        finally:
            node.EndModify(state)

    def _position_labels(self, *_):
        if self.volume is None:
            return
        matrix = vtk.vtkMatrix4x4()
        self.volume.GetIJKToRASMatrix(matrix)
        inverse = vtk.vtkMatrix4x4()
        inverse.DeepCopy(self.slice.GetXYToRAS())
        inverse.Invert()
        ratio = self.view.devicePixelRatioF()
        for record in self.last_snapshot:
            label = self.labels.get(record["id"])
            if label is None or not label.text:
                continue
            points = record["points_ijk"]
            anchor = [max(p[0] for p in points), min(p[1] for p in points), 0, 1]
            if record["kind"] == "circle" and not shape_issue("circle", points):
                center, radii = circle_geometry(points, self.image)
                anchor = [center[0] + radii[0], center[1] - radii[1], 0, 1]
            xy = inverse.MultiplyPoint(matrix.MultiplyPoint(anchor))
            x, y = xy[0] / ratio + 8, self.view.height - xy[1] / ratio - 22
            label.setVisible(0 <= x < self.view.width and 0 <= y < self.view.height)
            label.move(round(min(x, self.view.width - label.width)), round(max(0, y)))
            label.raise_()

    def start_points(self, label):
        self.finish()
        self.point_type = label
        self.view.setViewCursor(qt.QCursor(qt.Qt.ArrowCursor))
        self.escape.setEnabled(True)
        self.selection_changed()

    def eventFilter(self, obj, event):
        mouse = event.type()
        if self.aiming and mouse in (qt.QEvent.Hide, qt.QEvent.UngrabMouse, qt.QEvent.WindowDeactivate):
            self._cancel_aim()
        if self.point_type and obj == self.viewport and mouse == qt.QEvent.CursorChange:
            # Native Markups may request a hand as the freehand curve gains vertices.
            self._sync_point_cursor()
        if self.point_type and obj in (self.viewport, self.view) and mouse in (
                qt.QEvent.MouseButtonPress, qt.QEvent.MouseButtonDblClick, qt.QEvent.MouseMove, qt.QEvent.MouseButtonRelease):
            drag = self.stroke is not None or self.aiming
            if (mouse == qt.QEvent.MouseMove and not drag and event.modifiers() == qt.Qt.NoModifier
                    and event.buttons() in (qt.Qt.NoButton, qt.Qt.LeftButton)):
                # Leave pan gestures to Slicer, but don't run native hover picking while drawing.
                event.accept()
                return True
            if (drag and mouse == qt.QEvent.MouseMove
                    or mouse != qt.QEvent.MouseMove and event.button() == qt.Qt.LeftButton
                    and (drag or event.modifiers() == qt.Qt.NoModifier)):
                ratio = self.view.devicePixelRatioF()
                pixel = obj.mapTo(self.view, event.pos())
                xy = [pixel.x() * ratio, (self.view.height - 1 - pixel.y()) * ratio, 0, 1]
                world = self.slice.GetXYToRAS().MultiplyPoint(xy)
                matrix = vtk.vtkMatrix4x4()
                self.volume.GetRASToIJKMatrix(matrix)
                i, j, k, _ = matrix.MultiplyPoint(world)
                inside = (abs(k) <= .001 and -.5 <= i <= self.image["columns"] - .5
                          and -.5 <= j <= self.image["rows"] - .5)
                # Qt delivers the second press of a rapid pair as a double-click.
                press = mouse in (qt.QEvent.MouseButtonPress, qt.QEvent.MouseButtonDblClick)
                inside = inside and self.view.rect.contains(pixel)
                if self.point_type not in REGION_TYPES:
                    if press:
                        self.aiming = inside
                    if self.aiming:
                        if mouse == qt.QEvent.MouseButtonRelease:
                            self._cancel_aim()
                            if inside:
                                node = self._create_node(uuid.uuid4().hex, POINT_KIND_BY_LABEL[self.point_type], self.point_type)
                                node.AddControlPointWorld(vtk.vtkVector3d(*world[:3]))
                        elif inside and self.aim_enabled:
                            transform = vtk.vtkMatrix4x4()
                            vtk.vtkMatrix4x4.Multiply4x4(matrix, self.slice.GetXYToRAS(), transform)
                            self.lens.aim(pixel, self.volume, transform, (i, j, k), self.aim_zoom, self.aim_line_width)
                        else:
                            self.lens.hide()
                        self._sync_point_cursor()
                elif not drag and press and inside:
                    self.stroke = slicer.mrmlScene.AddNewNodeByClass("vtkMRMLMarkupsClosedCurveNode")
                    self.stroke.SetCurveTypeToLinear()
                    self.stroke.CreateDefaultDisplayNodes()
                    display = self.stroke.GetDisplayNode()
                    display.AddViewNodeID(self.slice.GetID())
                    display.SetPointLabelsVisibility(False)
                    display.SetPropertiesLabelVisibility(False)
                    _style_markup(display, "polygon", self.point_type)
                    self.stroke_pixels = []
                if self.stroke is not None:
                    pos = (pixel.x(), pixel.y())
                    if inside and (not self.stroke_pixels or
                                   (math.dist(pos, self.stroke_pixels[-1]) >= STROKE_SPACING and
                                    math.dist(pos, self.stroke_pixels[0]) >= STROKE_SPACING)):
                        self.stroke_pixels.append(pos)
                        self.stroke.AddControlPointWorld(vtk.vtkVector3d(*world[:3]))
                    if mouse == qt.QEvent.MouseButtonRelease:
                        self._finish_region()
                event.accept()
                return True
        if obj == self.view and event.type() == qt.QEvent.Resize:
            self._position_labels()
        return False

    def _finish_region(self):
        count = freehand_vertex_count(self.stroke_pixels, STROKE_SPACING)
        if count >= 3:
            node = self._create_node(uuid.uuid4().hex, "polygon", self.point_type)
            matrix = vtk.vtkMatrix4x4()
            self.volume.GetRASToIJKMatrix(matrix)
            points = self._points_ijk(self.stroke, count, matrix)
            outline = repaired_polygon(points)
            self._replace_polygon(node, outline or points)
            if outline:
                slicer.util.showStatusMessage("已自动去除轮廓中的交叉小环。", 3000)
        self.finish()

    @staticmethod
    def _points_ijk(node, count, matrix):
        points = []
        for index in range(count):
            if node.GetNthControlPointPositionStatus(index) != slicer.vtkMRMLMarkupsNode.PositionDefined:
                continue  # The cursor's preview point is not an annotation.
            world = [0.0] * 3
            node.GetNthControlPointPositionWorld(index, world)
            ijk = matrix.MultiplyPoint(world + [1])
            points.append([round(float(v), 6) for v in ijk[:3]])
        return points

    @staticmethod
    def _set_points_ijk(node, points, matrix):
        positions = vtk.vtkPoints()
        positions.SetDataTypeToDouble()
        for point in points:
            positions.InsertNextPoint(matrix.MultiplyPoint([*point, 1])[:3])
        node.SetControlPointPositionsWorld(positions)

    def _replace_polygon(self, node, points):
        matrix = vtk.vtkMatrix4x4()
        self.volume.GetIJKToRASMatrix(matrix)
        self.updating = True
        try:
            with slicer.util.NodeModify(node):
                self._set_points_ijk(node, points, matrix)
        finally:
            self.updating = False
        self._node_changed(node, None)

    def repair_selected_loop(self):
        record = next((r for r in self.last_snapshot if r["id"] == self.selected_id), None)
        if record and record["kind"] == "polygon":
            outline = repaired_polygon(record["points_ijk"])
            if outline:
                self._replace_polygon(self.nodes[self.selected_id], outline)

    def capture(self):
        if self.volume is None:
            return []
        matrix = vtk.vtkMatrix4x4()
        self.volume.GetRASToIJKMatrix(matrix)
        result = []
        for identifier, node in self.nodes.items():
            if node.GetScene() is None:
                continue
            count = min(2, node.GetNumberOfControlPoints()) if node.GetAttribute("PneumoconiosisKind") == "circle" else node.GetNumberOfControlPoints()
            points = self._points_ijk(node, count, matrix)
            if points:
                result.append({"id": identifier, "kind": node.GetAttribute("PneumoconiosisKind"),
                               "label": node.GetName(), "points_ijk": points})
        return result

    def _node_changed(self, node, _event):
        if self.updating:
            return
        snapshot = self.capture()
        if snapshot == self.last_snapshot:
            return
        self.last_snapshot = snapshot
        self.updating = True
        try:
            self._update_visuals()
        finally:
            self.updating = False
        identifier = node.GetAttribute("PneumoconiosisAnnotationID")
        if self.editing_point_id and self.editing_point_id != identifier:
            self.finish()
        self.selected_id = identifier
        if self.placing_id == self.selected_id and node.GetAttribute("PneumoconiosisKind") == "circle" and node.GetNumberOfDefinedControlPoints() >= 2:
            self.finish()
        self.changed(snapshot)
        self.selection_changed()

    def _interaction_changed(self, *_):
        if self.placing_id and self.interaction.GetCurrentInteractionMode() != self.interaction.Place:
            self.finish()

    def select(self, identifier):
        if (self.placing_id and identifier != self.placing_id
                or self.editing_point_id and identifier != self.editing_point_id):
            self.finish()
        self.selected_id = identifier
        if identifier in self.nodes:
            slicer.modules.markups.logic().SetActiveListID(self.nodes[identifier])
        if not self.updating:
            self.selection_changed()

    def start(self, kind):
        self.finish()
        prefix = "C" if kind == "circle" else "R"
        names = {node.GetName() for node in self.nodes.values()}
        number = 1
        while prefix + str(number) in names:
            number += 1
        identifier = uuid.uuid4().hex
        self._create_node(identifier, kind, prefix + str(number))
        self.select(identifier)
        self.continue_placing()
        return self.nodes[identifier]

    def continue_placing(self):
        node = self.nodes.get(self.selected_id)
        if node is None:
            return
        if node.GetAttribute("PneumoconiosisKind") in POINT_KINDS:
            self.editing_point_id = self.selected_id
            node.SetLocked(False)
            self.escape.setEnabled(True)
            self.selection_changed()
            return
        slicer.modules.markups.logic().SetActiveListID(node)
        slicer.app.applicationLogic().GetSelectionNode().SetReferenceActivePlaceNodeClassName(node.GetClassName())
        self.interaction.SetPlaceModePersistence(1)
        self.interaction.SetCurrentInteractionMode(self.interaction.Place)
        self.placing_id = self.selected_id
        self.selection_changed()

    def _discard_stroke(self):
        if self.stroke is not None:
            slicer.mrmlScene.RemoveNode(self.stroke)
            self.stroke = None

    def _sync_point_cursor(self):
        shape = qt.Qt.BlankCursor if self.lens.isVisible() else qt.Qt.ArrowCursor
        if self.viewport.cursor.shape() != shape:
            self.view.setViewCursor(qt.QCursor(shape))

    def _cancel_aim(self):
        self.aiming = False
        self.lens.hide()
        if self.point_type:
            self._sync_point_cursor()

    def finish(self):
        self._cancel_aim()
        self._discard_stroke()
        if self.point_type or self.editing_point_id:
            if self.editing_point_id:
                node = self.nodes.get(self.editing_point_id)
                self.editing_point_id = None
                if node is not None:
                    node.SetLocked(True)
            self.point_type = None
            self.view.unsetViewCursor()
            self.escape.setEnabled(False)
            if not self.updating:
                self.selection_changed()
        if self.placing_id:
            identifier = self.placing_id
            self.placing_id = None
            self.interaction.SwitchToViewTransformMode()
            self.interaction.SetPlaceModePersistence(0)
            node = self.nodes.get(identifier)
            if node is not None and node.GetNumberOfDefinedControlPoints() == 0:
                self.remove(identifier)
            if not self.updating:
                self.selection_changed()

    def rename(self, label):
        node = self.nodes.get(self.selected_id)
        if node is not None:
            with slicer.util.NodeModify(node):
                if node.GetAttribute("PneumoconiosisKind") in POINT_KINDS:
                    node.SetAttribute("PneumoconiosisKind", POINT_KIND_BY_LABEL[label])
                node.SetName(label)

    def remove(self, identifier=None):
        identifier = identifier or self.selected_id
        if identifier not in self.nodes:
            return
        self.finish()
        if identifier not in self.nodes:
            return
        node = self.nodes.pop(identifier)
        label = self.labels.pop(identifier)
        label.hide()
        label.deleteLater()
        for observer in self.observers.pop(identifier):
            node.RemoveObserver(observer)
        if node.GetScene():
            slicer.mrmlScene.RemoveNode(node)
        self.selected_id = next(reversed(self.nodes), None)
        snapshot = self.capture()
        if snapshot != self.last_snapshot:
            self.last_snapshot = snapshot
            self.changed(snapshot)
        self.select(self.selected_id)
