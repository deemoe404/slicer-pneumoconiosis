"""Pointer loupe using the current window/level and slice-to-image transform."""
import qt
import slicer
import vtk


class AimLens(qt.QLabel):
    def __init__(self, view):
        super().__init__(view)
        self.setAttribute(qt.Qt.WA_TransparentForMouseEvents)
        self.setFixedSize(145, 145)
        self.setStyleSheet("background: transparent; border: none;")
        self.hide()

    def aim(self, pixel, volume, xy_to_ijk, ijk, zoom, line_width):
        view = self.parentWidget()
        ratio = view.devicePixelRatioF()
        # Sample an odd physical-pixel grid with the target at its central pixel.
        radius = self.width // 2
        half = round(radius * ratio)
        size = 2 * half + 1
        axes = vtk.vtkMatrix4x4()
        axes.DeepCopy(xy_to_ijk)
        for row in range(3):
            axes.SetElement(row, 3, ijk[row])
        crop = vtk.vtkImageReslice()
        crop.SetInputConnection(volume.GetDisplayNode().GetOutputImageDataConnection())
        crop.SetResliceAxes(axes)
        crop.SetOutputDimensionality(2)
        crop.SetOutputSpacing(1 / zoom, 1 / zoom, 1)
        crop.SetOutputOrigin(-half / zoom, -half / zoom, 0)
        crop.SetOutputExtent(0, size - 1, 0, size - 1, 0, 0)
        crop.SetInterpolationModeToLinear()
        crop.Update()
        image = qt.QImage()
        slicer.qMRMLUtils().vtkImageDataToQImage(crop.GetOutput(), image)
        lens = qt.QPixmap(size, size)
        lens.fill(qt.Qt.transparent)
        painter = qt.QPainter(lens)
        try:
            disc = qt.QPainterPath()
            disc.addEllipse(qt.QRectF(1, 1, size - 2, size - 2))
            painter.setRenderHint(qt.QPainter.Antialiasing)
            painter.setClipPath(disc)
            painter.drawImage(0, 0, image)
            painter.setPen(qt.QPen(qt.QColor("#dce5ed"), 2 * ratio))
            painter.drawPath(disc)
            painter.setRenderHint(qt.QPainter.Antialiasing, False)
            # Exclusion keeps the reticle visible over light and dark regions.
            painter.setCompositionMode(qt.QPainter.CompositionMode_Exclusion)
            offset = half - line_width // 2
            white = qt.QColor("white")
            painter.fillRect(0, offset, size, line_width, white)
            painter.fillRect(offset, 0, line_width, offset, white)
            painter.fillRect(offset, offset + line_width, line_width, size - offset - line_width, white)
        finally:
            painter.end()
        lens.setDevicePixelRatio(ratio)
        self.setPixmap(lens)
        # Clip at the viewport edge so the target never shifts away from the pointer.
        self.move(pixel.x() - radius, pixel.y() - radius)
        self.show()
        self.raise_()
