"""Compact twelve-step native slider with explicit zone rating states."""
import qt

from .core import GRADES

GROUP_COLORS = ("#60768c", "#467ca7", "#596fa6", "#7a62a4")
GROUP_BACKGROUNDS = ("#eef3f7", "#eaf3fb", "#edf0fa", "#f2edf9")

RULER_TINTS = ("#ffffff", "#e5ebf2")
GROUP_GAP = 6


def grade_span(width, start, stop):
    """Visible edges of grades [start, stop) on the slider's native 12-step grid."""
    left = round(width * start / len(GRADES))
    right = round(width * stop / len(GRADES))
    if start and start % 3 == 0:
        left += GROUP_GAP // 2
    if stop < len(GRADES) and stop % 3 == 0:
        right -= GROUP_GAP // 2
    return left, right


class ClickToSetStyle(qt.QProxyStyle):
    """Use Qt's native absolute click and drag handling for the rating sliders."""
    def styleHint(self, hint, option=None, widget=None, returnData=None):
        if hint == qt.QStyle.SH_Slider_AbsoluteSetButtons:
            return qt.Qt.LeftButton
        return self.baseStyle().styleHint(hint, option, widget, returnData)


class GradeRuler(qt.QWidget):
    """One labelled ruler aligned to the native handle centres of all six sliders."""
    def __init__(self, slider, parent=None):
        super().__init__(parent)
        self.slider = slider
        font = self.font
        font.setPixelSize(15)
        self.setFont(font)
        self.setFixedHeight(48)
        self.bands, self.headings = [], []
        for group in range(4):
            band = qt.QFrame(self)
            band.setStyleSheet(f"background:{RULER_TINTS[group % 2]}; border:1px solid #9eacbd; border-radius:2px;")
            heading = qt.QLabel(str(group), self)
            heading.setAlignment(qt.Qt.AlignCenter)
            heading.setStyleSheet("color:#35475e; font-size:12px; font-weight:600; background:transparent;")
            self.bands.append(band)
            self.headings.append(heading)
        self.labels = []
        for index, grade in enumerate(GRADES):
            label = qt.QLabel(grade.split("/")[1].replace("-", "−"), self)
            label.setToolTip(grade)
            label.setAccessibleName(grade)
            label.setFont(font)
            label.setAlignment(qt.Qt.AlignCenter)
            label.setStyleSheet(f"color:#394d65; background:{RULER_TINTS[(index // 3) % 2]}; border:1px solid #b9c4d1;")
            self.labels.append(label)
        self.timer = qt.QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.connect("timeout()", self.align)
        self.installEventFilter(self)
        self.slider.installEventFilter(self)

    def eventFilter(self, obj, event):
        if event.type() in (qt.QEvent.Resize, qt.QEvent.Move, qt.QEvent.Show, qt.QEvent.StyleChange):
            self.timer.start(0)
        return False

    def align(self):
        origin = self.mapFromGlobal(self.slider.mapToGlobal(qt.QPoint(0, 0))).x()
        for group, (band, heading) in enumerate(zip(self.bands, self.headings)):
            left, right = grade_span(self.slider.width, group * 3, (group + 1) * 3)
            band.setGeometry(origin + left, 0, right - left, 23)
            heading.setGeometry(origin + left, 1, right - left, 21)
        for index, label in enumerate(self.labels):
            left, right = grade_span(self.slider.width, index, index + 1)
            label.setGeometry(origin + left, 25, right - left, 23)


class GradeSlider(qt.QWidget):
    def __init__(self, zone_name, changed, parent=None):
        super().__init__(parent)
        self.changed = changed
        self._value = "unread"
        self.restoring = False
        layout = qt.QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        self.setMinimumHeight(26)
        self.nameLabel = qt.QLabel(zone_name)
        self.nameLabel.setMinimumWidth(28)
        self.nameLabel.setStyleSheet("color:#334155; font-weight:600;")
        layout.addWidget(self.nameLabel)
        self.slider = qt.QSlider(qt.Qt.Horizontal)
        # Keep a separate, slider-owned style; never take ownership of the app's style.
        self.clickStyle = ClickToSetStyle("Fusion")
        self.clickStyle.setParent(self.slider)
        self.slider.setStyle(self.clickStyle)
        self.slider.setLayoutDirection(qt.Qt.LeftToRight)
        self.slider.setMinimumWidth(216)
        self.slider.setFixedHeight(26)
        self.selectionMark = qt.QLabel("✓", self.slider)
        self.selectionMark.setAttribute(qt.Qt.WA_TransparentForMouseEvents)
        self.selectionMark.setAlignment(qt.Qt.AlignCenter)
        self.selectionMark.setStyleSheet("background:#365f86; color:white; border-radius:3px; font-size:15px; font-weight:bold;")
        self.selectionMark.hide()
        self._track_width = None
        self.style_track()
        self.slider.setRange(0, len(GRADES) - 1)
        self.slider.setSingleStep(1)
        self.slider.setPageStep(1)
        self.slider.setTickInterval(1)
        self.slider.setTickPosition(qt.QSlider.NoTicks)
        self.slider.setTracking(False)
        self.slider.setAccessibleName(zone_name + "小阴影密集度")
        self.slider.setToolTip("12 档：" + "、".join(GRADES) + "；点击滑轨直接选档，也可拖动或用左右方向键调整。")
        self.slider.installEventFilter(self)
        layout.addWidget(self.slider, 1)
        self.valueLabel = qt.QLabel()
        self.valueLabel.setFixedSize(46, 24)
        self.valueLabel.setAlignment(qt.Qt.AlignCenter)
        layout.addWidget(self.valueLabel)
        self.largeOpacityCheck = qt.QCheckBox("大阴影")
        self.largeOpacityCheck.setAccessibleName(zone_name + "肺区大阴影")
        self.largeOpacityCheck.setToolTip(f"单独标记{zone_name}肺区的大阴影，可同时记录小阴影密集度。")
        self.largeOpacityCheck.connect("clicked(bool)", self.changed)
        layout.addWidget(self.largeOpacityCheck)
        self.slider.connect("sliderMoved(int)", self.preview)
        self.slider.connect("valueChanged(int)", self.commit)
        self.slider.connect("sliderReleased()", lambda: self.commit(self.slider.sliderPosition))
        self.slider.connect("actionTriggered(int)", self.action)
        self.set_value("unread")

    def style_track(self):
        """Keep twelve visible cells and the native handle on the same grid."""
        width = max(1, self.slider.width)
        if width == self._track_width:
            return
        self._track_width = width
        # Expose the panel through the group gaps while keeping one keyboard and drag target.
        track = qt.QRegion()
        for start in range(0, len(GRADES), 3):
            left, right = grade_span(width, start, start + 3)
            track = track.united(qt.QRegion(left, 0, right - left, self.slider.height))
        self.slider.setMask(track)
        stops = [f"stop:0 {RULER_TINTS[0]}"]
        for cell in range(1, len(GRADES)):
            boundary = round(width * cell / len(GRADES))
            inset = GROUP_GAP // 2 if cell % 3 == 0 else 0
            start = (boundary - inset - 1) / width
            end = (boundary + inset + (1 if inset else 0)) / width
            previous = RULER_TINTS[((cell - 1) // 3) % 2]
            background = RULER_TINTS[(cell // 3) % 2]
            stops.extend((f"stop:{start - .00001:.6f} {previous}", f"stop:{start:.6f} #aebbc9",
                          f"stop:{end:.6f} #aebbc9", f"stop:{end + .00001:.6f} {background}"))
        # A one-cell-wide handle puts each integer value at its cell's centre.
        handle_width = max(12, round(width / len(GRADES)))
        self.slider.setStyleSheet("""
            QSlider::groove:horizontal {height:18px; border:1px solid #aebbc9; border-radius:2px;
                background:qlineargradient(x1:0,y1:0,x2:1,y2:0, %s);}
            QSlider::handle:horizontal {width:%dpx; margin:-2px 0; border-radius:3px;
                background:#dce8f4; border:2px solid #4f7298;}
            QSlider::handle:horizontal:hover {background:#cadff2; border-color:#346795;}
            QSlider::handle:horizontal:pressed {background:#b8d3ed; border-color:#346795;}
            QSlider::groove:horizontal:disabled {background:#e4e8ee;}
            QSlider::handle:horizontal:disabled {border-color:#bac5d2; background:#f7f9fb;}
        """ % (", ".join(stops), handle_width - 4))

    @property
    def value(self):
        return self._value

    def set_value(self, value):
        self.restoring = True
        try:
            self._value = value
            self.slider.setValue(GRADES.index(value) if value in GRADES else 0)
            self.show_value(self._value)
        finally:
            self.restoring = False

    def show_value(self, value):
        self.selectionMark.setVisible(value in GRADES)
        if value in GRADES:
            index = GRADES.index(value)
            left, right = grade_span(self.slider.width, index, index + 1)
            self.selectionMark.setGeometry(left, (self.slider.height - 22) // 2,
                                           right - left, 22)
            group = index // 3
            color, background = GROUP_COLORS[group], GROUP_BACKGROUNDS[group]
        else:
            color, background = ("#aa5555", "#fbefef") if value == "unread" else ("#68788c", "#edf1f5")
        self.valueLabel.setText({"unread": "未评", "not_scorable": "不可评"}.get(value, value))
        self.valueLabel.setStyleSheet(f"color:{color}; background:{background}; border:1px solid #ccd4de; border-radius:3px; font-weight:600;")

    def preview(self, position):
        self.show_value(GRADES[position])

    def set_completion_state(self, active, ready):
        self.setProperty("completionState", "ready" if active and ready else "missing" if active else "inactive")
        self.nameLabel.setStyleSheet("font-weight:600; color:" + ("#334155" if active else "#9daaba") + ";")
        self.show_value(self._value)

    def commit(self, position):
        if self.restoring:
            return
        value = GRADES[position]
        previous, self._value = self._value, value
        self.show_value(self._value)
        if value != previous:
            self.changed()

    def action(self, _action):
        if not self.slider.isSliderDown():
            self.commit(self.slider.sliderPosition)

    def choose_state(self, value):
        previous = self._value
        self.set_value(value)
        if value != previous:
            self.changed()

    def eventFilter(self, obj, event):
        if obj == self.slider and event.type() == qt.QEvent.Resize:
            self.style_track()
            self.show_value(GRADES[self.slider.sliderPosition] if self.slider.isSliderDown() else self._value)
        if obj == self.slider and event.type() == qt.QEvent.Wheel:
            event.ignore()
            return True
        return False
