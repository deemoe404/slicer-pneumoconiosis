"""Read-only magnified radiograph at the selected annotation's stored IJK coordinates."""
import numpy as np
import qt
import slicer
import vtk

from .geometry import POINT_KINDS, circle_contour
from .markups import MARKUP_COLORS


class MarkupPreview(qt.QGroupBox):
    def __init__(self):
        super().__init__("局部放大")
        self.canvas = qt.QLabel()
        self.canvas.setAccessibleName("选中标注的局部胸片")
        self.canvas.setAlignment(qt.Qt.AlignCenter)
        self.canvas.setSizePolicy(qt.QSizePolicy.Ignored, qt.QSizePolicy.Ignored)
        self.canvas.setMinimumHeight(100)
        self.canvas.setStyleSheet("background:#181818; color:#ccc;")
        self.setMaximumHeight(300)
        layout = qt.QVBoxLayout(self)
        layout.addWidget(self.canvas)
        self.volume = self.record = None
        self.display_observer = None
        self.timer = qt.QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.connect("timeout()", self.render_crop)
        self.canvas.installEventFilter(self)
        self.canvas.setText("选择一条标注，查看局部胸片")

    def eventFilter(self, obj, event):
        if event.type() in (qt.QEvent.Resize, qt.QEvent.Show):
            self.refresh()
        return False

    def refresh(self, *_):
        if self.record:
            self.timer.start(0)

    def set_selection(self, volume, record, number=None):
        self.setTitle(f"局部放大 · {number} 号标注" if number else "局部放大")
        source = volume if record else None
        changed = self.volume is not source or self.record != record
        if self.volume is not source:
            if self.volume is not None:
                self.volume.RemoveObserver(self.display_observer)
            self.volume = source
            if source is not None:
                self.display_observer = source.AddObserver(source.DisplayModifiedEvent, self.refresh)
        self.record = record
        self.canvas.setToolTip(record["label"] if record else "")
        if not record:
            self.timer.stop()
            self.canvas.setText("放置标注后显示局部胸片" if number else "选择一条标注，查看局部胸片")
        elif changed:
            self.refresh()

    def render_crop(self):
        if not self.record or not self.volume or not self.volume.GetImageData():
            return
        points = self.record["points_ijk"]
        spacing = np.array(self.volume.GetSpacing()[:2])
        if self.record["kind"] == "circle" and len(points) == 2:
            points = circle_contour(points, {"measurement_scale": {"spacing": spacing}})
        outline = np.asarray(points)[:, :2]
        # Measure the field in the image plane to preserve non-square pixel spacing.
        lo, hi = outline.min(axis=0), outline.max(axis=0)
        center = (lo + hi) / 2
        width, height = self.canvas.width, self.canvas.height
        if min(width, height) < 1:
            return
        columns = self.volume.GetImageData().GetDimensions()[0]
        fit_outline = (hi - lo) * spacing / (.65 * np.array([width, height]))
        field_per_pixel = max(.18 * columns * spacing[0] / width, fit_outline.max())
        step = field_per_pixel / spacing
        ratio = self.canvas.devicePixelRatioF()
        pw, ph = round(width * ratio), round(height * ratio)
        # The display pipeline supplies the current window/level and color table.
        # VTK's Qt conversion flips Y, so sample DICOM rows in decreasing order.
        reslice = vtk.vtkImageReslice()
        reslice.SetInputConnection(self.volume.GetDisplayNode().GetOutputImageDataConnection())
        reslice.SetOutputDimensionality(2)
        reslice.SetResliceAxesDirectionCosines(1, 0, 0, 0, -1, 0, 0, 0, 1)
        reslice.SetResliceAxesOrigin(*center, 0)
        reslice.SetOutputSpacing(*(step / ratio), 1)
        reslice.SetOutputOrigin(-.5 * (pw - 1) * step[0] / ratio,
                                -.5 * (ph - 1) * step[1] / ratio, 0)
        reslice.SetOutputExtent(0, pw - 1, 0, ph - 1, 0, 0)
        reslice.SetInterpolationModeToLinear()
        reslice.Update()
        image = qt.QImage()
        slicer.qMRMLUtils().vtkImageDataToQImage(reslice.GetOutput(), image)
        pixmap = qt.QPixmap.fromImage(image)
        pixmap.setDevicePixelRatio(ratio)
        screen = (outline - center) / step + np.array([pw, ph]) / (2 * ratio)
        painter = qt.QPainter(pixmap)
        try:
            painter.setRenderHint(qt.QPainter.Antialiasing)
            if len(screen) > 1:
                contour = qt.QPainterPath()
                contour.moveTo(*screen[0])
                for vertex in screen[1:]:
                    contour.lineTo(*vertex)
                if len(screen) > 2:
                    contour.closeSubpath()
                for color, thickness in (("#080808", 2.), ("#fff", .8)):
                    painter.setPen(qt.QPen(qt.QColor(color), thickness))
                    painter.drawPath(contour)
            corner = np.array([width - 12., 12.])
            tip = screen[np.argmin(np.linalg.norm(screen - corner, axis=1))]
            label = self.record["label"]
            if self.record["kind"] in POINT_KINDS:
                radius = 3.
                painter.setPen(qt.Qt.NoPen)
                painter.setBrush(qt.QBrush(qt.QColor(MARKUP_COLORS.get(label, "#fff"))))
                painter.drawEllipse(qt.QPointF(*tip), radius, radius)
                # Touch the edge of the dot so its center remains visible.
                direction = corner - tip
                tip = tip + radius * direction / max(1., np.linalg.norm(direction))
            self._draw_label(painter, label, screen, width, height)
            self._draw_arrow(painter, tip, corner, width)
        finally:
            painter.end()
        self.canvas.setPixmap(pixmap)

    @staticmethod
    def _draw_label(painter, label, screen, width, height):
        font = painter.font()
        font.setPixelSize(14)
        font.setBold(True)
        painter.setFont(font)
        metrics = painter.fontMetrics()
        text = metrics.elidedText(label, qt.Qt.ElideRight, max(1, width - 22))
        w, h = metrics.horizontalAdvance(text) + 10, metrics.height() + 4
        # Place the label below and to the left, clear of the arrow in the upper right.
        x = max(6., screen[:, 0].min() - w - 6.)
        y = min(height - h - 6., screen[:, 1].max() + 6.)
        rect = qt.QRectF(x, y, w, h)
        painter.setPen(qt.Qt.NoPen)
        painter.setBrush(qt.QBrush(qt.QColor(16, 16, 16, 224)))
        painter.drawRoundedRect(rect, 3., 3.)
        painter.setPen(qt.QColor("#fff"))
        painter.drawText(rect, qt.Qt.AlignCenter | qt.Qt.TextSingleLine, text)

    @staticmethod
    def _draw_arrow(painter, tip, corner, width):
        direction = corner - tip
        length = min(np.linalg.norm(direction), .38 * width, 150.)
        shaft = min(10., .085 * length)  # half-width in logical pixels
        head = .25 * length
        painter.translate(*tip)
        painter.rotate(float(np.degrees(np.arctan2(direction[1], direction[0]))))
        # Both silhouettes converge at the same subpixel coordinate. The black rim
        # stays visible over bone and the white body stays visible over a dark lung.
        for inset, color in ((0., "#080808"), (2., "#fff")):
            base = head - inset
            side = [(0., 0.), (base, 1.55 * shaft - 1.5 * inset),
                    (base, shaft - inset), (length - inset, shaft - inset)]
            arrow = qt.QPainterPath()
            for x, y in side[1:]:
                arrow.lineTo(x, -y)
            for x, y in reversed(side):
                arrow.lineTo(x, y)
            arrow.closeSubpath()
            painter.fillPath(arrow, qt.QBrush(qt.QColor(color)))
