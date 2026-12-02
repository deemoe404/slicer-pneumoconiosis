"""Simple single-frame chest-radiograph reader for independent six-zone research ratings."""
from __future__ import annotations

import sqlite3
import logging
import math
import sys
from pathlib import Path

import qt
import slicer
from slicer.ScriptedLoadableModule import ScriptedLoadableModule, ScriptedLoadableModuleWidget

MODULE_DIR = Path(__file__).resolve().parent
ROOT = MODULE_DIR.parent
READER_IDS = tuple(f"reader-{number:02d}" for number in range(1, 11))
if str(MODULE_DIR) not in sys.path:
    sys.path.insert(0, str(MODULE_DIR))
from PneumoconiosisLib.dicom_source import verified_dicom_path
from PneumoconiosisLib.core import (
    AnnotationStore, GRADES, ZONES, ZONE_NAMES, completion_issues, repaired_polygon, shape_issue, scan_cases,
    validate_complete, validate_reader, validate_spatial, zone_is_assessed,
)
from PneumoconiosisLib.markups import ImageMarkups, MARKUP_COLORS, REGION_TYPES
from PneumoconiosisLib.markup_preview import MarkupPreview
from PneumoconiosisLib.features import CaseFeatures
from PneumoconiosisLib.core import POINT_KIND_BY_LABEL, validate_quality
from PneumoconiosisLib.partition import validate_partition
from PneumoconiosisLib.grade_slider import GradeRuler, GradeSlider
from PneumoconiosisLib.viewer_toolbar import ViewerToolbar
from PneumoconiosisLib.image_view import image_zoom, orient_image, remove_volume, set_background
from PneumoconiosisLib.reference_view import ReferenceView, VIEW_NAME as REFERENCE_VIEW
from PneumoconiosisLib.runtime import data_directory
from PneumoconiosisLib.labelme_export_view import LabelmeExport
from PneumoconiosisLib.busy import BusyOverlay, blocking
from PneumoconiosisLib.geometry import POINT_KINDS, measure, measurement_text
from PneumoconiosisLib.project import DEFAULT_PROJECT_NAME, validate_project
from PneumoconiosisLib.directory_picker import choose_directory


def style_group(widget, name):
    widget.setObjectName(name)
    widget.setStyleSheet(
        f"QGroupBox#{name} {{border:1px solid #c6d0dc; border-radius:4px; margin-top:1.2em;}}"
        f"QGroupBox#{name}::title {{subcontrol-origin:margin; left:8px; padding:0 4px; color:#334155; font-weight:600;}}")


class PneumoconiosisAnnotator(ScriptedLoadableModule):
    def __init__(self, parent):
        super().__init__(parent)
        self.parent.title = "尘肺胸片标注"
        self.parent.categories = ["Research"]
        self.parent.dependencies = ["DICOM", "Volumes", "Colors", "Markups", "Shape", "Segmentations", "SegmentEditor"]
        self.parent.contributors = ["SUEP CT Research"]
        self.parent.helpText = "整片质量、六区评分、语音录音和医生可修正的自动肺野分区。原图只读，标注自动保存到本地。"
        self.parent.acknowledgementText = "基于 3D Slicer 的科研标注模块。"


class CloseGuard(qt.QWidget):
    def __init__(self, widget):
        super().__init__()
        self.widget = widget

    def eventFilter(self, obj, event):
        if event.type() != qt.QEvent.Close:
            return False
        if self.widget.busy.nesting:
            event.ignore()
            return True
        if obj.property("PneumoProjectWorkflow"):
            # This launcher owns an annotation project, not a Slicer scene file.
            # Quit through the application only after its own persistence guard.
            event.ignore()
            qt.QTimer.singleShot(0, self.widget.finishExit)
            return True
        if not self.widget.prepareLeave():
            event.ignore()
            return True
        return False


class PictureWheelGuard(qt.QWidget):
    """Keep ordinary file drops and image navigation inside the annotation workflow."""
    def __init__(self, widget):
        super().__init__()
        self.widget = widget

    def eventFilter(self, obj, event):
        if (event.type() in (qt.QEvent.DragEnter, qt.QEvent.DragMove, qt.QEvent.Drop)
                and not self.widget.viewerToolbar.fullInterface and obj.isWidgetType()
                and obj.window() == slicer.util.mainWindow() and event.mimeData().hasUrls()):
            event.acceptProposedAction()
            if event.type() == qt.QEvent.Drop:
                paths = [url.toLocalFile() for url in event.mimeData().urls()]
                qt.QTimer.singleShot(0, lambda: self.openDroppedDirectory(paths))
            return True
        if event.type() != qt.QEvent.Wheel or not self.widget.entered:
            return False
        if not obj.isWidgetType():
            return False
        manager = slicer.app.layoutManager()
        node = None
        for name, volume in (("Red", self.widget.volume), (REFERENCE_VIEW, self.widget.references.volume)):
            widget = manager.sliceWidget(name)
            if widget is not None and volume is not None:
                view = widget.sliceView()
                if obj == view or view.isAncestorOf(obj):
                    node = widget.mrmlSliceNode()
                    break
        if node is None:
            return False
        delta = event.angleDelta().y()
        if not delta:
            return False
        fov = node.GetFieldOfView()
        factor = 2.0 ** (max(-1200, min(1200, delta)) / 600.0)
        node.SetFieldOfView(fov[0] / factor, fov[1] / factor, fov[2])
        node.UpdateMatrices()
        event.accept()
        return True

    def openDroppedDirectory(self, paths):
        if len(paths) != 1 or not paths[0] or not Path(paths[0]).is_dir():
            self.widget.showError("请拖入一个胸片文件夹，或点击「选择胸片文件夹」。")
            return
        try:
            if self.widget.openDirectory(paths[0]):
                slicer.util.selectModule("PneumoconiosisAnnotator")
        except Exception as exc:
            logging.exception("Cannot open the dropped chest-radiograph directory")
            self.widget.showError("打开失败：" + str(exc))


class PneumoconiosisAnnotatorWidget(ScriptedLoadableModuleWidget):
    def setup(self):
        super().setup()
        self.store = None
        self.projectLock = None
        self.sourceDirectory = None
        self.cases = []
        self.currentIndex = -1
        self.currentReader = "reader-01"
        self.currentRecord = None
        self.volume = None
        self.dirty = False
        self.saveError = None
        self.updating = False
        self.entered = False
        self.spatialState = []
        self.spatialUpdating = False
        self.dataRoot = data_directory(ROOT)
        self.busy = BusyOverlay()
        self.saveTimer = qt.QTimer()
        self.saveTimer.setSingleShot(True)
        self.saveTimer.setInterval(450)
        self.saveTimer.connect("timeout()", self.flushSave)

        self.layout.setContentsMargins(12, 8, 12, 8)
        self.headerWidget = qt.QWidget()
        window = slicer.util.mainWindow()
        header = qt.QVBoxLayout(self.headerWidget)
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(6)
        project = qt.QToolButton()
        project.setText("项目")
        project.setPopupMode(qt.QToolButton.InstantPopup)
        menu = qt.QMenu(project)
        project.setMenu(menu)
        self.openButton = menu.addAction("选择胸片文件夹")
        self.openButton.connect("triggered()", self.chooseDirectory)
        self.welcome = None
        self.newProjectButton = menu.addAction("新建到其他位置…")
        self.newProjectButton.connect("triggered()", lambda: self.chooseProject(create=True))
        self.openProjectButton = menu.addAction("打开已有项目…")
        self.openProjectButton.connect("triggered()", lambda: self.chooseProject(create=False))
        self.projectInfo = menu.addAction("项目信息")
        self.projectInfo.connect("triggered()", lambda: qt.QMessageBox.information(window, "项目信息", self.projectInfo.toolTip))
        menu.addSeparator()
        self.saveLabel = qt.QLabel("选择胸片文件夹即可开始阅片。")
        self.saveLabel.setTextFormat(qt.Qt.PlainText)
        self.saveLabel.setWordWrap(True)
        self.retryButton = qt.QPushButton("重试保存")
        self.retryButton.connect("clicked()", self.flushSave)
        self.retryButton.hide()
        case_row = qt.QHBoxLayout()
        case_row.setSpacing(4)
        self.caseCombo = qt.QComboBox()
        self.caseCombo.setMinimumContentsLength(16)
        self.caseCombo.setSizeAdjustPolicy(qt.QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.caseCombo.setAccessibleName("选择病例")
        self.caseCombo.connect("currentIndexChanged(int)", self.selectCase)
        case_row.addWidget(self.caseCombo, 1)
        header.addLayout(case_row)
        navigation = qt.QHBoxLayout()
        self.previousButton = qt.QPushButton("← 上一张胸片")
        self.nextButton = qt.QPushButton("下一张胸片 →")
        for button, label in ((self.previousButton, "上一张胸片"), (self.nextButton, "下一张胸片")):
            button.setMinimumHeight(42)
            button.setStyleSheet("font-size:16px; font-weight:600;")
            button.setToolTip("保存当前进度，查看" + label)
            button.setAccessibleName(label)
            navigation.addWidget(button, 1)
        self.previousButton.connect("clicked()", lambda: self.selectCase(self.currentIndex - 1))
        self.nextButton.connect("clicked()", lambda: self.selectCase(self.currentIndex + 1))
        self.completeButton = qt.QPushButton("完成并下一例")
        self.completeButton.setMinimumHeight(48)
        self.completeButton.setStyleSheet("font-weight:600;")
        self.completeButton.connect("clicked()", self.completeCase)
        header.addLayout(navigation)

        progress_row = qt.QHBoxLayout()
        progress_row.setSpacing(4)
        self.progressLabel = qt.QLabel("请选择目录")
        self.progressLabel.setStyleSheet("color:#243b53; font-size:20px; font-weight:600;")
        self.progressLabel.setWordWrap(True)
        position_row = qt.QHBoxLayout()
        position_row.addWidget(self.progressLabel, 1)
        self.caseStatusLabel = qt.QLabel()
        self.caseStatusLabel.setStyleSheet("""
            QLabel {color:#874600; background:#fff0d8; border-radius:4px; padding:4px 8px; font-size:16px; font-weight:600;}
            QLabel[text="本张已完成"] {color:#17603b; background:#dff3e7;}
        """)
        position_row.addWidget(self.caseStatusLabel)
        header.insertLayout(0, position_row)
        self.completedLabel = qt.QLabel()
        progress_row.addWidget(project)
        progress_row.addWidget(self.completedLabel, 1)
        progress_row.addWidget(qt.QLabel("读者"))
        self.readerCombo = qt.QComboBox()
        for number, reader in enumerate(READER_IDS, 1):
            self.readerCombo.addItem(f"{number:02d}", reader)
        self.readerCombo.setFixedWidth(58)
        self.readerCombo.setAccessibleName("读者")
        self.readerCombo.setToolTip("每位读者选择自己的编号，评分与标注分别保存。")
        self.readerCombo.connect("currentIndexChanged(int)", self.changeReader)
        progress_row.addWidget(self.readerCombo)
        self.exportButton = menu.addAction("导出交付包")
        self.exportButton.setToolTip("供医院交给研究者：所有参与读者的标注、附件和原片对照表；胸片另行交付。")
        self.exportButton.connect("triggered()", self.chooseExport)
        self.labelmeExport = LabelmeExport(self, ROOT)
        menu.addAction(self.labelmeExport.button)
        header.addLayout(progress_row)

        self.features = CaseFeatures(self, ROOT)

        self.gradeSliders = {}
        self.lungPanels = {}
        self.lungRulers = {}
        for side, title in (("L", "患者左肺"), ("R", "患者右肺")):
            panel = qt.QGroupBox(title)
            self.lungPanels[side] = panel
            column = qt.QVBoxLayout(panel)
            column.setSpacing(4)
            for zone in (z for z in ZONES if z.startswith(side)):
                control = GradeSlider(ZONE_NAMES[zone], self.ratingChanged, panel)
                control.nameLabel.setText(ZONE_NAMES[zone][-1])
                self.gradeSliders[zone] = control
                column.addWidget(control)
            ruler = GradeRuler(self.gradeSliders[side + "U"].slider, panel)
            self.lungRulers[side] = ruler
            column.insertWidget(0, ruler)
        self.ratingsWidget = self.lungPanels["R"]
        self.gradeRuler = self.lungRulers["R"]
        self.layout.addWidget(self.ratingsWidget)
        window = slicer.util.mainWindow()
        self.rightLungDock = qt.QDockWidget("患者左肺", window)
        self.rightLungDock.setObjectName("PneumoconiosisRightLungDock")
        self.rightLungDock.setFeatures(qt.QDockWidget.NoDockWidgetFeatures)
        self.rightLungDock.setAllowedAreas(qt.Qt.RightDockWidgetArea)
        self.rightLungDock.setTitleBarWidget(qt.QWidget())
        container = qt.QWidget()
        rightLayout = qt.QVBoxLayout(container)
        self.reviewScroll = qt.QScrollArea()
        self.reviewScroll.setWidgetResizable(True)
        self.reviewScroll.setFrameShape(qt.QFrame.NoFrame)
        self.reviewScroll.setHorizontalScrollBarPolicy(qt.Qt.ScrollBarAlwaysOff)
        form = qt.QWidget()
        formLayout = qt.QVBoxLayout(form)
        formLayout.setContentsMargins(0, 0, 0, 0)
        for group in (self.lungPanels["L"], self.features.qualityWidget,
                      self.features.diagnosisWidget, self.features.audioWidget):
            formLayout.addWidget(group)
        formLayout.addStretch(1)
        self.reviewScroll.setWidget(form)
        container.setMinimumWidth(form.minimumSizeHint.width() + 38)
        rightLayout.addWidget(self.reviewScroll, 1)
        self.missingLabel = qt.QLabel()
        self.missingLabel.setWordWrap(True)
        rightLayout.addWidget(self.headerWidget)
        rightLayout.addWidget(self.saveLabel)
        rightLayout.addWidget(self.retryButton)
        rightLayout.addWidget(self.missingLabel)
        rightLayout.addWidget(self.completeButton)
        self.rightLungDock.setWidget(container)
        window.addDockWidget(qt.Qt.RightDockWidgetArea, self.rightLungDock)
        self.rightLungDock.hide()
        self.layout.addWidget(self.features.partitionWidget)

        spatial = qt.QGroupBox("小阴影与异物标注")
        self.spatialGroup = spatial
        spatial_layout = qt.QVBoxLayout(spatial)
        tools = qt.QGridLayout()
        for column in range(3):
            tools.setColumnStretch(column, 1)
        self.pointButtons = {}
        for index, label in enumerate(POINT_KIND_BY_LABEL):
            button = qt.QToolButton()
            swatch = qt.QPixmap(10, 10)
            swatch.fill(qt.QColor(MARKUP_COLORS[label]))
            button.setIcon(qt.QIcon(swatch))
            button.setIconSize(swatch.size())
            button.setToolButtonStyle(qt.Qt.ToolButtonTextBesideIcon)
            button.setText(label)
            button.setSizePolicy(qt.QSizePolicy.Expanding, qt.QSizePolicy.Fixed)
            button.setCheckable(True)
            button.connect("clicked()", lambda label=label: self.markups.start_points(label))
            row, column = (0, 3) if label == "异物" else divmod(index, 3)
            tools.addWidget(button, row, column)
            self.pointButtons[label] = button
        self.finishMarkupButton = qt.QPushButton("结束绘制")
        self.finishMarkupButton.connect("clicked()", self.finishOrContinueMarkup)
        tools.addWidget(self.finishMarkupButton, 1, 3)
        spatial_layout.addLayout(tools)
        aim_settings = qt.QHBoxLayout()
        self.aimEnabled = qt.QCheckBox("瞄准镜")
        self.aimEnabled.connect("toggled(bool)", self.aimSettingsChanged)
        aim_settings.addWidget(self.aimEnabled)
        self.aimZoom = qt.QSpinBox()
        self.aimLineWidth = qt.QSpinBox()
        for control, label, suffix, maximum, default in (
                (self.aimZoom, "倍率", "×", 12, 3),
                (self.aimLineWidth, "十字线宽", " px", 8, 1)):
            control.setRange(1, maximum)
            control.setSuffix(suffix)
            control.setValue(default)
            control.setAccessibleName(label)
            control.connect("valueChanged(int)", self.aimSettingsChanged)
            aim_settings.addWidget(qt.QLabel(label))
            aim_settings.addWidget(control)
        spatial_layout.addLayout(aim_settings)
        self.markupList = qt.QListWidget()
        self.markupList.setAccessibleName("小阴影与异物标注列表")
        self.markupList.setSelectionMode(qt.QAbstractItemView.SingleSelection)
        self.markupList.setUniformItemSizes(True)
        self.markupList.setHorizontalScrollBarPolicy(qt.Qt.ScrollBarAlwaysOff)
        self.markupList.setTextElideMode(qt.Qt.ElideRight)
        self.markupList.connect("currentRowChanged(int)", self.selectMarkup)
        spatial_layout.addWidget(self.markupList)
        selection = qt.QHBoxLayout()
        self.markupNameEdit = qt.QLineEdit()
        self.markupNameEdit.setPlaceholderText("选中标注后可修改名称")
        self.markupNameEdit.setMaxLength(80)
        self.markupNameEdit.connect("textEdited(QString)", self.renameMarkup)
        selection.addWidget(self.markupNameEdit, 1)
        self.pointType = qt.QComboBox()
        self.pointType.addItems(list(POINT_KIND_BY_LABEL))
        self.pointType.connect("currentIndexChanged(int)", lambda index: self.renameMarkup(self.pointType.itemText(index)))
        selection.addWidget(self.pointType)
        self.repairMarkupButton = qt.QPushButton("修正小环")
        self.repairMarkupButton.setToolTip("去除选中轮廓的交叉小环，保留主轮廓。")
        self.repairMarkupButton.hide()
        self.repairMarkupButton.connect("clicked()", self.repairMarkup)
        selection.addWidget(self.repairMarkupButton)
        self.deleteMarkupButton = qt.QPushButton("删除")
        self.deleteMarkupButton.connect("clicked()", self.deleteMarkup)
        selection.addWidget(self.deleteMarkupButton)
        spatial_layout.addLayout(selection)
        self.spatialHint = qt.QLabel("p/q/r 和异物按住瞄准，松开落点。s/t/u 按住左键描边，松开即完成。")
        self.spatialHint.setWordWrap(True)
        self.spatialHint.setStyleSheet("color:#7d8899; font-size:11px;")
        spatial_layout.addWidget(self.spatialHint)
        self.layout.addWidget(spatial)
        self.markupPreview = MarkupPreview()
        style_group(self.markupPreview, "markupPreview")
        self.layout.addWidget(self.markupPreview, 1)
        self.layout.addStretch(0)
        self.markups = ImageMarkups(self.spatialChanged, self.updateSpatialControls)

        self.viewerToolbar = ViewerToolbar(self)
        self.references = ReferenceView(self, self.viewerToolbar)

        self.closeGuard = CloseGuard(self)
        slicer.util.mainWindow().installEventFilter(self.closeGuard)
        self.wheelGuard = PictureWheelGuard(self)
        slicer.app.installEventFilter(self.wheelGuard)
        self.sceneCloseObserver = slicer.mrmlScene.AddObserver(slicer.vtkMRMLScene.StartCloseEvent, self.onSceneClose)
        self.updateControls()

    def enter(self):
        self.entered = True
        if self.welcome is not None and not self.welcome.isWindow() and self.store is None:
            self.welcome.show()
        self.rightLungDock.show()
        self.viewerToolbar.applyInterface()
        probe = getattr(slicer.modules, "DataProbeInstance", None)
        if probe is not None and probe.infoWidget is not None:
            annotations = probe.infoWidget.sliceAnnotations
            annotations.sliceViewAnnotationsEnabled = False
            annotations.updateSliceViewFromGUI()
        red = slicer.app.layoutManager().sliceWidget("Red")
        red.sliceView().setBackgroundColor(qt.QColor("#15191f"))

    def exit(self):
        if self.welcome is not None and not self.welcome.isWindow():
            self.welcome.hide()
        self.rightLungDock.hide()
        self.prepareLeave()
        self.entered = False

    def cleanup(self, saved=False):
        if getattr(self, "cleanedUp", False):
            return
        self.cleanedUp = True
        self.saveTimer.stop()
        self.labelmeExport.close()
        if not saved:
            self.prepareLeave()
        self.references.close()
        self.viewerToolbar.close()
        slicer.util.mainWindow().removeDockWidget(self.rightLungDock)
        self.rightLungDock.deleteLater()
        self.features.close()
        self.markupPreview.set_selection(None, None)
        self.markups.close()
        if getattr(self, "closeGuard", None):
            slicer.util.mainWindow().removeEventFilter(self.closeGuard)
        if getattr(self, "sceneCloseObserver", None):
            slicer.mrmlScene.RemoveObserver(self.sceneCloseObserver)
        if getattr(self, "wheelGuard", None):
            slicer.app.removeEventFilter(self.wheelGuard)
        if self.store:
            self.store.close()
            self.store = None
        if self.projectLock:
            self.projectLock.unlock()
            self.projectLock = None

    def finishExit(self):
        if self.prepareLeave():
            self.cleanup(saved=True)
            slicer.app.exit(0)

    def onSceneClose(self, *_):
        saved = self.prepareLeave()
        self.references.clear()
        self.features.clear(preserve=not saved)
        self.markups.clear()
        self.volume = None
        if saved:
            self.currentRecord = None
            self.currentIndex = -1
        self.updateControls()

    def showWelcome(self):
        if self.welcome is None:
            if sys.platform == "darwin":
                # Keep the startup action in the workbench. Opening a Cocoa sheet
                # here disables its parent while Qt is still activating the window.
                panel = qt.QFrame()
                panel.setAccessibleName("欢迎使用尘肺胸片标注")
                panel.setStyleSheet("QFrame#PneumoWelcomeDialog {background:palette(window); border-radius:4px;}")
                self.viewerToolbar.frame.layout().addWidget(panel)
            else:
                panel = qt.QDialog(slicer.util.mainWindow())
                panel.setWindowTitle("欢迎使用尘肺胸片标注")
                panel.setWindowModality(qt.Qt.WindowModal)
                panel.setMinimumWidth(440)
            panel.setObjectName("PneumoWelcomeDialog")
            layout = qt.QVBoxLayout(panel)
            layout.setContentsMargins(28, 24, 28, 24)
            layout.setSpacing(14)
            title = qt.QLabel("尘肺胸片标注")
            title.setStyleSheet("font-size:23px; font-weight:600;")
            layout.addWidget(title)
            hint = qt.QLabel("标注进度保存在所选文件夹的「阅片标注」子文件夹。\n下次选择同一文件夹即可继续。")
            hint.setWordWrap(True)
            layout.addWidget(hint)
            self.welcomeError = qt.QLabel()
            self.welcomeError.setWordWrap(True)
            self.welcomeError.setTextFormat(qt.Qt.PlainText)
            self.welcomeError.setStyleSheet("color:#ad403c;")
            layout.addWidget(self.welcomeError)
            self.welcomeButton = qt.QPushButton("选择胸片文件夹")
            self.welcomeButton.setDefault(True)
            self.welcomeButton.setMinimumHeight(44)
            self.welcomeButton.connect("clicked()", self.chooseDirectory)
            layout.addWidget(self.welcomeButton)
            self.welcome = panel
        self.welcomeError.hide()
        self.welcome.show()
        self.welcomeButton.setFocus()

    def pickSource(self, parent):
        initial = self.sourceDirectory or qt.QStandardPaths.writableLocation(qt.QStandardPaths.DocumentsLocation)
        return choose_directory(parent, "选择胸片文件夹", initial, "PneumoCaseDirectoryDialog")

    def chooseDirectory(self):
        welcome = self.welcome if self.welcome and self.welcome.isVisible() else None
        parent = welcome.window() if welcome else slicer.util.mainWindow()
        directory = self.pickSource(parent)
        if not directory:
            return
        try:
            if self.openDirectory(directory):
                if welcome and welcome.isWindow():
                    welcome.accept()
                return
            message = self.saveLabel.text
        except Exception as exc:
            logging.exception("Cannot open the selected chest-radiograph directory")
            message = "打开失败：" + str(exc)
        self.showError(message)
        if welcome:
            self.welcomeError.setText(message)
            self.welcomeError.show()

    def chooseProject(self, create=False):
        window = slicer.util.mainWindow()
        source = self.pickSource(window)
        if not source:
            return
        directory = choose_directory(
            window, "新建标注项目：选择或新建一个空文件夹" if create else "打开已有标注项目",
            Path(source).parent, "PneumoNewProjectDialog" if create else "PneumoOpenProjectDialog", create=create)
        try:
            if directory:
                self.openDirectory(source, directory, create=create)
        except Exception as exc:
            logging.exception("Cannot open annotation project")
            self.showError("项目未打开：" + str(exc))

    def clearProject(self):
        """Detach only after prepareLeave succeeds, keeping every project on disk."""
        self.saveTimer.stop()
        self.features.close()
        self.features.clear()
        self.markupPreview.set_selection(None, None)
        self.markups.clear()
        remove_volume(self.volume)
        self.volume = None
        if self.store:
            self.store.close()
        if self.projectLock:
            self.projectLock.unlock()
        self.store, self.projectLock = None, None
        self.currentIndex, self.currentRecord = -1, None
        self.spatialState = []
        self.dirty, self.saveError = False, None
        self.updating = True
        self.caseCombo.clear()
        for control in self.gradeSliders.values():
            control.set_value("unread")
            control.largeOpacityCheck.setChecked(False)
        self.features.restore_reading({}, {})
        self.updating = False

    @blocking("正在打开胸片目录…")
    def openDirectory(self, source, projectDirectory=None, reader=None, *, create=None):
        if not self.prepareLeave():
            return False
        source = Path(source).resolve()
        cases, skipped = scan_cases(source)
        if projectDirectory is None:
            projectDirectory = source / DEFAULT_PROJECT_NAME
            if projectDirectory.is_symlink():
                raise ValueError(f"默认保存位置是符号链接，请核对：{projectDirectory}")
        if create is None:
            create = not (Path(projectDirectory) / "annotations.sqlite3").exists()
        if create and (Path(projectDirectory) / "reader.lock").is_file():
            raise ValueError("标注项目正在使用或创建中，请先关闭另一个窗口并重试。")
        projectDirectory = validate_project(projectDirectory, cases, create=create)
        write_error = f"无法写入标注项目：{projectDirectory}。可将胸片复制到可写目录，或从工作台「项目」菜单指定其他保存位置。"
        try:
            projectDirectory.mkdir(parents=True, exist_ok=True)
        except PermissionError as exc:
            raise ValueError(write_error) from exc
        same_project = self.store is not None and self.store.directory == projectDirectory
        project_lock = self.projectLock if same_project else qt.QLockFile(str(projectDirectory / "reader.lock"))
        project_lock.setStaleLockTime(0)
        if not same_project and not project_lock.tryLock(100):
            if project_lock.error() != qt.QLockFile.LockFailedError:
                raise ValueError(write_error)
            raise ValueError("这个标注项目正由另一个窗口使用，请先关闭那个窗口。")
        new_store = None
        try:
            if (projectDirectory / "annotations.sqlite3").is_file():
                validate_project(projectDirectory, cases, create=False)
            new_store = AnnotationStore(projectDirectory)
            new_store.import_cases(cases)
            recovered = new_store.recover_audio()
            new_reader = validate_reader(reader or new_store.preference("reader", "reader-01"))
            if new_reader not in READER_IDS:
                raise ValueError("读者请选择 01–10。")
            last_id = new_store.preference("last_case:" + new_reader)
            index = next((i for i, case in enumerate(cases) if case["case_id"] == last_id), 0)
            aim_enabled = new_store.preference("aim_enabled", False)
            zoom = new_store.preference("aim_zoom", 3)
            width = new_store.preference("aim_line_width", 1)
            record = new_store.get(cases[index]["case_id"], new_reader)
            new_volume = self._loadVolume(cases[index], projectDirectory)
        except Exception as exc:
            if new_store:
                new_store.close()
            if not same_project:
                project_lock.unlock()
            if isinstance(exc, PermissionError) or isinstance(exc, sqlite3.OperationalError) and "readonly" in str(exc).lower():
                raise ValueError(write_error) from exc
            raise
        if same_project:
            self.projectLock = None  # Reuse this window's lock through the transition.
        self.clearProject()
        self.projectLock = project_lock
        self.sourceDirectory = source
        self.store, self.cases = new_store, cases
        self.aimEnabled.blockSignals(True)
        self.aimEnabled.setChecked(aim_enabled)
        self.aimEnabled.blockSignals(False)
        self.markups.aim_enabled = self.aimEnabled.isChecked()
        for control, value in ((self.aimZoom, zoom), (self.aimLineWidth, width)):
            control.blockSignals(True)
            control.setValue(value)
            control.blockSignals(False)
        self.markups.aim_zoom = self.aimZoom.value
        self.markups.aim_line_width = self.aimLineWidth.value
        self.currentReader = new_reader
        self.currentIndex, self.currentRecord = -1, None
        self.dirty = False
        self.updating = True
        self.readerCombo.setCurrentIndex(self.readerCombo.findData(new_reader))
        self.caseCombo.clear()
        for case_index, case in enumerate(cases):
            self.caseCombo.addItem(f"病例 {case_index + 1:03d} · {case['case_id'][-6:]}")
        self.updating = False
        self.displayCase(index, record, new_volume)
        if self.welcome is not None and not self.welcome.isWindow():
            self.welcome.hide()
        self.updateControls()
        self.progressLabel.setToolTip(f"扫描时跳过 {skipped} 个非目标或重复文件。" if skipped else "")
        self.references.restore_once()
        if recovered:
            self.setSaveStatus(f"已保存 · 已恢复 {recovered} 段本地录音。")
        return True

    def _loadVolume(self, case, projectDirectory=None):
        with verified_dicom_path(case) as path:
            return self._loadDicomFile(case, path, projectDirectory)

    def _loadDicomFile(self, case, path, projectDirectory):
        from DICOMLib import DICOMUtils
        import ctk
        import numpy as np
        import pydicom

        previous_selection = slicer.app.applicationLogic().GetSelectionNode().GetActiveVolumeID()
        created = None
        try:
            with DICOMUtils.TemporaryDICOMDatabase(str((projectDirectory or self.store.directory) / "dicom-cache")) as db:
                indexer = ctk.ctkDICOMIndexer()
                indexer.addFile(db, path, False)
                indexer.waitForImportFinished()
                plugin = slicer.modules.dicomPlugins["DICOMScalarVolumePlugin"]()
                loadables = plugin.examineForImport([[path]])
                if not loadables:
                    raise ValueError("Slicer 无法读取这张胸片。")
                loadable = max(loadables, key=lambda x: x.confidence)
                loadable.name = case["case_id"]
                created = plugin.load(loadable)
                if created is None or created.GetImageData() is None:
                    raise ValueError("胸片像素未成功加载。")
            dimensions = created.GetImageData().GetDimensions()
            if list(dimensions) != [case["columns"], case["rows"], 1]:
                raise ValueError("读取尺寸与原始胸片不一致。")
            created.SetName(case["case_id"])
            # Use the same image-plane metric for native circles and saved measurements.
            created.SetSpacing(*case["measurement_scale"]["spacing"], created.GetSpacing()[2])
            # GDCM may already invert MONOCHROME1. Inspect pixels before selecting a display LUT.
            ds = pydicom.dcmread(path)
            display = created.GetDisplayNode()
            display.AutoWindowLevelOff()
            if str(ds.PhotometricInterpretation) == "MONOCHROME1":
                raw = ds.pixel_array.astype(np.float64)
                raw = raw * float(ds.get("RescaleSlope", 1)) + float(ds.get("RescaleIntercept", 0))
                loaded = slicer.util.arrayFromVolume(created)[0].astype(np.float64)
                if np.allclose(loaded, raw):
                    display.SetAndObserveColorNodeID("vtkMRMLColorTableNodeInvertedGrey")
                elif np.allclose(loaded + raw, (loaded + raw).flat[0]):
                    display.SetAndObserveColorNodeID("vtkMRMLColorTableNodeGrey")
                else:
                    raise ValueError("无法确认 MONOCHROME1 灰度映射，已停止切换病例。")
            self.defaultDisplay = {"window": display.GetWindow(), "level": display.GetLevel(), "color": display.GetColorNodeID()}
            return created
        except Exception:
            if created is not None:
                slicer.mrmlScene.RemoveNode(created)
            if self.volume is not None:
                set_background(self.volume)
                slicer.app.applicationLogic().GetSelectionNode().SetActiveVolumeID(previous_selection)
            raise

    def _orientImage(self):
        """Display stored columns left-to-right and stored rows top-to-bottom, without guessing anatomy."""
        orient_image(self.volume)

    def selectCase(self, index):
        if self.updating:
            return False
        if index < 0 or index >= len(self.cases):
            return False
        if index == self.currentIndex:
            return True
        return self._selectCase(index)

    @blocking("正在切换胸片…")
    def _selectCase(self, index):
        if not self.prepareLeave():
            self._resetCombo()
            return False
        view = slicer.app.layoutManager().sliceWidget("Red")
        zoom = image_zoom(view, self.volume)
        try:
            record = self.store.get(self.cases[index]["case_id"], self.currentReader)
            new_volume = self._loadVolume(self.cases[index])
        except Exception as exc:
            # The DICOM plugin can refit the view before reporting a load failure.
            self._restoreDisplay(self.currentRecord.get("display", {}))
            self._resetCombo()
            self.showError("读取失败：" + str(exc))
            return False
        return self.displayCase(index, record, new_volume, zoom=zoom)

    def displayCase(self, index, record, new_volume, *, zoom=None):
        old_volume = self.volume
        self.volume = new_volume
        self.currentIndex = index
        self.currentRecord = record
        set_background(new_volume)
        self._orientImage()
        self._restoreDisplay(self.currentRecord.get("display", {}), zoom=zoom)
        self._restoreSpatial()
        remove_volume(old_volume)
        self._populate()
        self.features.restore()
        self.store.set_preference("last_case:" + self.currentReader, self.cases[index]["case_id"])
        self.updateControls()
        return True

    def _resetCombo(self):
        self.updating = True
        self.caseCombo.setCurrentIndex(self.currentIndex)
        self.updating = False

    def _populate(self):
        self.updating = True
        for zone, control in self.gradeSliders.items():
            value = self.currentRecord["zones"][zone]
            token = value["grade"] if value["state"] == "scored" else value["state"]
            control.set_value(token)
            control.largeOpacityCheck.setChecked(value.get("large_opacity", False))
        self.caseCombo.setCurrentIndex(self.currentIndex)
        self.updating = False
        self.dirty = False
        self.setSaveStatus("已完成 · 已保存" if self.currentRecord["status"] == "complete" else ("草稿 · 已保存" if self.currentRecord["updated_at"] else "未评 · 修改后自动保存"))

    def _zonesFromUI(self):
        values = {}
        for zone, control in self.gradeSliders.items():
            token = control.value
            values[zone] = {"state": "scored" if token in GRADES else token, "grade": token if token in GRADES else None}
            if control.largeOpacityCheck.isChecked():
                values[zone]["large_opacity"] = True
        return values

    def ratingChanged(self, *_):
        if self.updating or self.currentRecord is None:
            return
        self.currentRecord["status"] = "draft"
        self.dirty = True
        self.flushSave()

    def _restoreSpatial(self):
        self.spatialState = self.currentRecord["spatial_annotations"]
        self.markups.restore(self.volume, self.spatialState, self.cases[self.currentIndex])
        self.spatialState = self.markups.last_snapshot
        self.updateSpatialControls()

    def aimSettingsChanged(self, _value):
        if self.store is None:
            return
        try:
            if self.aimEnabled.isChecked() != self.markups.aim_enabled:
                self.store.set_preference("aim_enabled", self.aimEnabled.isChecked())
                self.markups.aim_enabled = self.aimEnabled.isChecked()
                self.updateSpatialControls()
            if self.aimZoom.value != self.markups.aim_zoom:
                self.store.set_preference("aim_zoom", self.aimZoom.value)
                self.markups.aim_zoom = self.aimZoom.value
            if self.aimLineWidth.value != self.markups.aim_line_width:
                self.store.set_preference("aim_line_width", self.aimLineWidth.value)
                self.markups.aim_line_width = self.aimLineWidth.value
        except sqlite3.Error as exc:
            self.aimEnabled.setChecked(self.markups.aim_enabled)
            self.aimZoom.setValue(self.markups.aim_zoom)
            self.aimLineWidth.setValue(self.markups.aim_line_width)
            slicer.util.errorDisplay(f"瞄准镜设置保存失败：{exc}")

    def spatialChanged(self, annotations):
        self.spatialState = annotations
        if self.updating or self.currentRecord is None:
            return
        self.features.sync_foreign_body(annotations)
        self.currentRecord["status"] = "draft"
        self.dirty = True
        self.setSaveStatus("正在保存…")
        self.saveTimer.start()
        self.updateSpatialControls()

    def updateSpatialControls(self):
        if not hasattr(self, "markups"):
            return
        self.spatialUpdating = True
        try:
            previous = self.markupList.currentItem()
            previous_id = previous.data(qt.Qt.UserRole) if previous else None
            scroll = self.markupList.verticalScrollBar().value
            identifiers = list(self.markups.nodes)
            if [self.markupList.item(row).data(qt.Qt.UserRole) for row in range(self.markupList.count)] != identifiers:
                self.markupList.clear()
                for identifier in identifiers:
                    item = qt.QListWidgetItem("", self.markupList)
                    item.setData(qt.Qt.UserRole, identifier)
            selected_item = None
            selected_issue = None
            records = {record["id"]: record for record in self.spatialState}
            for row, (identifier, node) in enumerate(self.markups.nodes.items()):
                kind = node.GetAttribute("PneumoconiosisKind")
                count = node.GetNumberOfDefinedControlPoints()
                record = records.get(identifier)
                draft = record is not None and shape_issue(kind, record["points_ijk"])
                suffix = " · 草稿" if draft else (" · 待放置" if count == 0 else "")
                size = measurement_text(measure(kind, record["points_ijk"], self.cases[self.currentIndex])) if record and not draft else ""
                shape_name = {"circle": "圆形", "polygon": "多边形"}.get(kind, "点")
                text = f"{row + 1}. {shape_name} · {node.GetName()}{suffix}" + (" · " + size if size else "")
                item = self.markupList.item(row)
                item.setText(text)
                item.setToolTip(draft or text)
                if identifier == self.markups.selected_id:
                    selected_item = item
                    selected_issue = draft
            self.markupList.setCurrentRow(self.markupList.row(selected_item) if selected_item is not None else -1)
            number = self.markupList.currentRow + 1 if selected_item is not None else None
            self.markupPreview.set_selection(self.volume, records.get(self.markups.selected_id), number)
            row_height = max(qt.QFontMetrics(self.markupList.font).height() + 8, self.markupList.sizeHintForRow(0))
            rows = min(5, max(1, self.markupList.count))
            self.markupList.setFixedHeight(rows * row_height + 2 * self.markupList.frameWidth)
            if selected_item is not None and previous_id != self.markups.selected_id:
                self.markupList.scrollToItem(selected_item)
            else:
                self.markupList.verticalScrollBar().setValue(scroll)
            selected = self.markups.nodes.get(self.markups.selected_id)
            placing = bool(self.markups.placing_id or self.markups.point_type)
            active = self.volume is not None and self.currentRecord is not None
            point = selected is not None and selected.GetAttribute("PneumoconiosisKind") in POINT_KINDS
            self.aimEnabled.setEnabled(active)
            self.aimZoom.setEnabled(active and self.markups.aim_enabled)
            self.aimLineWidth.setEnabled(active and self.markups.aim_enabled)
            for label, button in self.pointButtons.items():
                button.setEnabled(active)
                button.setChecked(self.markups.point_type == label)
            self.pointType.setVisible(point)
            self.markupNameEdit.setVisible(not point)
            if point:
                self.pointType.setCurrentIndex(self.pointType.findText(selected.GetName()))
            self.markupList.setEnabled(active and bool(self.markups.nodes))
            repairable = bool(selected_issue and not placing and records[self.markups.selected_id]["kind"] == "polygon"
                              and repaired_polygon(records[self.markups.selected_id]["points_ijk"]))
            self.repairMarkupButton.setVisible(repairable)
            self.deleteMarkupButton.setEnabled(active and selected is not None)
            self.markupNameEdit.setEnabled(active and selected is not None)
            if not self.markupNameEdit.hasFocus():
                self.markupNameEdit.setText(selected.GetName() if selected else "")
            if point and not placing:
                self.finishMarkupButton.setText("结束调整" if self.markups.editing_point_id else "调整位置")
            else:
                self.finishMarkupButton.setText("结束绘制" if placing else "继续绘制")
            self.finishMarkupButton.setEnabled(active and (placing or point or (selected is not None and
                (selected.GetAttribute("PneumoconiosisKind") == "polygon" or selected.GetNumberOfDefinedControlPoints() < 2))))
            if self.markups.editing_point_id:
                self.spatialHint.setText("拖动选中的点调整位置，Esc 结束。")
            elif self.markups.point_type in POINT_KIND_BY_LABEL and self.markups.point_type not in REGION_TYPES:
                self.spatialHint.setText("按住左键放大瞄准，移动微调，松开落点。Esc 结束。" if self.markups.aim_enabled
                                         else "移动鼠标选择位置，松开左键落点。Esc 结束。")
            elif placing:
                self.spatialHint.setText("按住左键沿边界描画，松开即可完成这一处。" if self.markups.point_type in REGION_TYPES else "正在编辑已有轮廓。")
            elif repairable:
                self.spatialHint.setText("轮廓有一处交叉小环，可点「修正小环」保留主轮廓。")
            elif selected_issue:
                self.spatialHint.setText(selected_issue)
            else:
                self.spatialHint.setText("p/q/r 和异物按住瞄准，松开落点。s/t/u 按住左键描边，松开即完成。")
        finally:
            self.spatialUpdating = False
        if hasattr(self, "viewerToolbar"):
            self.viewerToolbar.updateMouseMode()
        self.updateCompletionControls()

    def selectMarkup(self, row):
        if not self.spatialUpdating:
            item = self.markupList.item(row)
            self.markups.select(item.data(qt.Qt.UserRole) if item else None)

    def renameMarkup(self, text):
        if not self.spatialUpdating and text.strip():
            self.markups.rename(text.strip())

    def repairMarkup(self):
        self.markups.repair_selected_loop()
        self.flushSave()

    def deleteMarkup(self):
        self.markups.remove()
        self.flushSave()

    def finishOrContinueMarkup(self):
        if self.markups.placing_id or self.markups.point_type or self.markups.editing_point_id:
            self.markups.finish()
            if self.flushSave():
                record = next((r for r in self.currentRecord["spatial_annotations"] if r["id"] == self.markups.selected_id), None)
                if record and record["state"] == "draft":
                    self.showError(record["label"] + "：" + shape_issue(record["kind"], record["points_ijk"]) + "已保存草稿，可继续绘制。")
        else:
            self.markups.continue_placing()
        self.updateSpatialControls()

    def _captureDisplay(self):
        if self.volume is None or self.volume.GetDisplayNode() is None:
            return self.currentRecord.get("display", {}) if self.currentRecord else {}
        display = self.volume.GetDisplayNode()
        node = slicer.app.layoutManager().sliceWidget("Red").mrmlSliceNode()
        return {"window": display.GetWindow(), "level": display.GetLevel(), "color": display.GetColorNodeID(),
                "field_of_view": list(node.GetFieldOfView()), "origin": list(node.GetXYZOrigin())}

    def _restoreDisplay(self, state, *, zoom=None):
        if not state and zoom is None:
            return
        display = self.volume.GetDisplayNode()
        if all(math.isfinite(float(state.get(k, float("nan")))) for k in ("window", "level")):
            display.AutoWindowLevelOff()
            display.SetWindowLevel(float(state["window"]), float(state["level"]))
        if state.get("color") and slicer.mrmlScene.GetNodeByID(state["color"]):
            display.SetAndObserveColorNodeID(state["color"])
        view = slicer.app.layoutManager().sliceWidget("Red")
        node = view.mrmlSliceNode()
        if zoom is not None:
            current_zoom = image_zoom(view, self.volume)
            if current_zoom is not None:
                width, height, depth = node.GetFieldOfView()
                scale = current_zoom / zoom
                node.SetFieldOfView(width * scale, height * scale, depth)
        elif len(state.get("field_of_view", [])) == 3:
            node.SetFieldOfView(*state["field_of_view"])
        if len(state.get("origin", [])) == 3:
            node.SetXYZOrigin(*state["origin"])
        node.UpdateMatrices()

    def flushSave(self):
        self.saveTimer.stop()
        if self.store is None or self.currentRecord is None:
            return True
        try:
            if self.dirty and self.volume is not None:
                background = slicer.app.layoutManager().sliceWidget("Red").mrmlSliceCompositeNode().GetBackgroundVolumeID()
                if background != self.volume.GetID():
                    raise ValueError("当前显示图像不对应所选病例，已停止保存。")
            self.currentRecord = self.store.save(
                self.cases[self.currentIndex]["case_id"], self.currentReader,
                self._zonesFromUI(), self.currentRecord["status"], self._captureDisplay(),
                spatial_annotations=self.spatialState, **self.features.capture())
            self.dirty = False
            self.setSaveStatus(("已完成 · " if self.currentRecord["status"] == "complete" else "草稿 · ") + "已自动保存")
            self.updateControls()
            return True
        except Exception as exc:
            logging.exception("Pneumoconiosis annotation save failed")
            self.dirty = True
            self.setSaveStatus("保存失败：" + str(exc) + " 当前输入仍保留，暂不能切换或关闭。", error=True)
            return False

    def prepareLeave(self):
        if not self.features.prepare_leave():
            return False
        self.markups.finish()
        return self.flushSave()

    @blocking("正在切换读者并恢复标注…")
    def changeReader(self, *_):
        if self.updating:
            return True
        reader = self.readerCombo.currentData
        if reader == self.currentReader:
            return True
        if not self.prepareLeave():
            self.readerCombo.blockSignals(True)
            self.readerCombo.setCurrentIndex(self.readerCombo.findData(self.currentReader))
            self.readerCombo.blockSignals(False)
            return False
        if self.store and self.currentIndex >= 0:
            try:
                record = self.store.get(self.cases[self.currentIndex]["case_id"], reader)
            except Exception as exc:
                self.readerCombo.blockSignals(True)
                self.readerCombo.setCurrentIndex(self.readerCombo.findData(self.currentReader))
                self.readerCombo.blockSignals(False)
                self.showError("无法恢复该读者的标注：" + str(exc))
                return False
            self.currentReader = reader
            self.currentRecord = record
            self._restoreSpatial()
            self.store.set_preference("reader", reader)
            self._populate()
            self.features.restore()
            self.updateControls()
        else:
            self.currentReader = reader
        return True

    def completeCase(self):
        if self.currentRecord is None:
            return False
        issues = self.updateCompletionControls()
        # Saving/recording can be retried by this action; form errors need correction first.
        if issues.keys() - {"save", "audio"}:
            for area in ("ratings", "quality", "diagnosis", "partition", "spatial"):
                if area not in issues:
                    continue
                if area == "ratings":
                    missing_zone = next(z for z, value in self._zonesFromUI().items() if not zone_is_assessed(value))
                    target = self.gradeSliders[missing_zone].slider
                elif area == "quality":
                    quality = self.features.quality()
                    if quality["grade"] is None:
                        target = self.features.qualityChoices.buttons[3 if self.features.foreign_body_marked else 1]
                    elif not quality["defects"]:
                        target = self.features.defectGrid.itemAtPosition(1, 0).widget()
                    else:
                        target = self.features.reason
                else:
                    target = {"diagnosis": self.features.stage.buttons["无尘肺"],
                              "partition": self.features.confirmButton,
                              "spatial": self.markupList}[area]
                ancestor = target.parentWidget()
                while ancestor and not isinstance(ancestor, qt.QScrollArea):
                    ancestor = ancestor.parentWidget()
                if ancestor:
                    ancestor.ensureWidgetVisible(target)
                target.setFocus(qt.Qt.OtherFocusReason)
                self.showError(issues[area])
                break
            return False
        return self.saveCompletedCase()

    @blocking("正在检查并保存当前病例…")
    def saveCompletedCase(self):
        try:
            validate_complete(self._zonesFromUI())
            validate_spatial(self.spatialState, self.cases[self.currentIndex], complete=True)
            values = self.features.capture()
            validate_quality(values["quality"], complete=True, foreign_body=self.features.foreign_body_marked)
            validate_partition(values["partition"], self.cases[self.currentIndex], self.store.assets, complete=True)
        except ValueError as exc:
            self.showError(str(exc))
            return False
        if not self.features.prepare_leave():
            return False
        self.markups.finish()
        self.currentRecord["status"] = "complete"
        if not self.flushSave():
            self.currentRecord["status"] = "draft"
            return False
        if self.currentIndex + 1 < len(self.cases):
            return self.selectCase(self.currentIndex + 1)
        self.setSaveStatus("最后一例已完成并保存，可以导出结果。")
        return True

    def chooseExport(self):
        if self.store is None or not self.prepareLeave():
            return
        directory = choose_directory(slicer.util.mainWindow(), "选择交付包的导出位置（胸片另行交付）",
                                     self.store.directory.parent, "PneumoDeliveryDirectoryDialog", create=True)
        if directory:
            try:
                bundle = self.exportResults(directory)
                self.setSaveStatus("项目已保存 · 交付包已导出。胸片请另行交付。")
                qt.QDesktopServices.openUrl(qt.QUrl.fromLocalFile(str(bundle)))
            except Exception as exc:
                self.showError("导出失败：" + str(exc))

    @blocking("正在生成交付包…")
    def exportResults(self, directory):
        if not self.prepareLeave():
            raise RuntimeError("保存失败，已停止导出。")
        return self.store.export(directory, [c["case_id"] for c in self.cases])

    def fitImage(self):
        if self.volume:
            slicer.app.layoutManager().sliceWidget("Red").sliceLogic().FitSliceToAll()

    def resetDisplay(self):
        if self.volume:
            display = self.volume.GetDisplayNode()
            display.AutoWindowLevelOff()
            display.SetWindowLevel(self.defaultDisplay["window"], self.defaultDisplay["level"])
            display.SetAndObserveColorNodeID(self.defaultDisplay["color"])

    def setSaveStatus(self, text, error=False):
        if error:
            self.saveError = text
        elif not self.dirty:
            self.saveError = None
        self.saveLabel.setText(self.saveError or text)
        self.saveLabel.setStyleSheet("color:#b43e3e;" if self.saveError else "color:#207544;")
        self.saveLabel.show()
        self.retryButton.setVisible(bool(self.saveError))
        self.updateCompletionControls()

    def showError(self, text):
        self.saveLabel.setText(text)
        self.saveLabel.setStyleSheet("color:#e57373; margin:6px 0;")
        self.saveLabel.show()

    def updateCompletionControls(self):
        active = self.currentRecord is not None and self.volume is not None
        self.caseStatusLabel.setVisible(active)
        if active:
            complete = self.currentRecord["status"] == "complete" and not self.saveError
            text = "本张已完成" if complete else "本张未完成"
            if self.caseStatusLabel.text != text:
                self.caseStatusLabel.setText(text)
                self.caseStatusLabel.style().unpolish(self.caseStatusLabel)
                self.caseStatusLabel.style().polish(self.caseStatusLabel)
        issues = {}
        partition = self.features.partition.state or self.features.partition_state
        zones = self._zonesFromUI()
        if active:
            quality = self.features.quality()
            issues = completion_issues(zones, quality,
                                       self.spatialState, partition, self.cases[self.currentIndex], self.features.diagnosis())
            if self.features.audio_stop_error:
                issues["audio"] = self.features.audio_stop_error
            if self.saveError:
                issues["save"] = self.saveError
        quality_title = "整片质量"
        if active and self.features.foreign_body_marked:
            quality_title += " · 已标注异物，仅可评差片或废片"
        for key, widget, title, optional in (
            ("diagnosis", self.features.diagnosisWidget, "最终诊断结果", False),
            ("quality", self.features.qualityWidget, quality_title, False),
            ("ratings", self.lungPanels["L"], "患者左肺", False),
            ("ratings", self.lungPanels["R"], "患者右肺", False),
            ("partition", self.features.partitionWidget, "肺野与六区", partition is None),
            ("spatial", self.spatialGroup, "小阴影与异物标注", not self.spatialState),
        ):
            issue = issues.get(key)
            if key == "ratings":
                side = "L" if widget == self.lungPanels["L"] else "R"
                count = sum(zone_is_assessed(zones[z]) for z in ZONES if z.startswith(side))
                issue = "请完成本侧三个肺区评分。" if active and count < 3 else None
            state = "missing" if issue else "ready" if active else "inactive"
            if widget.property("completionState") != state:
                widget.setProperty("completionState", state)
                style_group(widget, "completion_" + key)
            suffix = f" · 已评 {count}/3" if key == "ratings" and active else ""
            widget.setTitle(title + suffix)
            widget.setToolTip(issue or ("此项可不填写。" if optional else "已满足完成条件。") if active else "请选择胸片目录。")
            widget.setAccessibleDescription(widget.toolTip)
        for zone, control in self.gradeSliders.items():
            ready = zone_is_assessed(zones[zone])
            control.set_completion_state(active, ready)
        state = "missing" if issues else "ready" if active else "inactive"
        if self.completeButton.property("completionState") != state:
            self.completeButton.setProperty("completionState", state)
            color, background = "#ffffff", "#365f86"
            self.completeButton.setStyleSheet(
                f"QPushButton {{color:{color}; background-color:{background}; border:1px solid {color};"
                "border-radius:4px; padding:4px 7px; font-weight:600;}" if active else "font-weight:600;")
        hint = "\n".join(issues.values()) if issues else "已满足完成条件，点击后保存并进入下一例。"
        missing = []
        if "ratings" in issues:
            missing.extend(ZONE_NAMES[z] + "区" for z in ZONES if not zone_is_assessed(zones[z]))
        names = {"quality": "整片质量", "diagnosis": "最终诊断", "partition": "肺野分区确认", "spatial": "小阴影与异物标注", "audio": "语音备注"}
        missing.extend(name for key, name in names.items() if key in issues)
        self.missingLabel.setText("待完成：" + "、".join(missing))
        self.missingLabel.setVisible(bool(missing) and not self.saveError)
        self.completeButton.setToolTip(hint if active else "请选择胸片目录。")
        self.completeButton.setAccessibleDescription(self.completeButton.toolTip)
        return issues

    def updateControls(self):
        active = self.currentIndex >= 0 and self.volume is not None
        source = str(self.sourceDirectory) if self.sourceDirectory else "尚未选择"
        project = str(self.store.directory) if self.store else "尚未打开"
        self.projectInfo.setToolTip(f"胸片文件夹：{source}\n标注项目：{project}")
        self.labelmeExport.update_controls()
        for control in [self.exportButton, self.caseCombo, self.readerCombo, self.completeButton, *self.lungPanels.values()]:
            control.setEnabled(active)
        self.viewerToolbar.updateControls()
        self.previousButton.setEnabled(active and self.currentIndex > 0)
        self.nextButton.setEnabled(active and self.currentIndex + 1 < len(self.cases))
        self.updateSpatialControls()
        self.features.update_controls()
        if not active:
            self.caseCombo.setEnabled(self.store is not None)
            self.completedLabel.clear()
            self.progressLabel.setText("请选择胸片" if self.sourceDirectory is None else f"共 {len(self.cases)} 张")
            return
        statuses = self.store.completion([c["case_id"] for c in self.cases], self.currentReader)
        count = sum(value == "complete" for value in statuses.values())
        self.progressLabel.setText(f"第 {self.currentIndex + 1} 张  /  共 {len(self.cases)} 张胸片")
        self.completedLabel.setText(f"已完成 {count} 张")
        self.updating = True
        for i, case in enumerate(self.cases):
            status = "已完成" if statuses.get(case["case_id"]) == "complete" else "未完成"
            self.caseCombo.setItemText(i, f"病例 {i + 1:03d} · {case['case_id'][-6:]} · {status}")
        self.updating = False
