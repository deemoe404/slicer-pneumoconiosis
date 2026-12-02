"""Case-bound quality, audio and clinician-reviewed lung partition controls."""
from __future__ import annotations

import copy
from pathlib import Path
import time
import uuid

import numpy as np
import ctk
import qt
import slicer

from .assets import resolve_asset
from .core import GRADE_34_DEFECTS, QUALITY_DEFECT_COLUMNS, QUALITY_DEFECTS, QUALITY_GRADES, has_foreign_body, utc_now
from .partition import validate_partition
from .partition_view import ImagePartition
from .workers import Worker
from .radio_choices import RadioChoices


class CaseFeatures:
    def __init__(self, widget, root):
        self.w, self.root = widget, Path(root)
        self.restoring = False
        self.partition_state = None
        self.audio = []
        self.model_worker = self.audio_worker = self.player = None
        self.jobs = {}
        self.segmenting = False
        self.audio_job = None
        self.recording_started = None
        self.last_audio_error = None
        self.audio_stop_error = None
        self.qualityWidget = qt.QGroupBox("整片质量")
        layout = qt.QVBoxLayout(self.qualityWidget)
        layout.setSpacing(3)
        options = [(grade, f"{grade} {name}") for grade, name in QUALITY_GRADES.items()]
        self.qualityChoices = RadioChoices(self.qualityWidget, options, self.grade_changed)
        row = qt.QHBoxLayout()
        row.setSpacing(4)
        for value, label in options:
            button = self.qualityChoices.buttons[value]
            button.setAccessibleName("整片质量 · " + label)
            row.addWidget(button)
        layout.addLayout(row)

        self.defects = {}
        self.foreign_body_marked = False
        self.quality_detail_group = None
        self.quality_detail_drafts = {}
        self.defectGrid = qt.QGridLayout()
        for name in QUALITY_DEFECTS:
            box = qt.QCheckBox(name, self.qualityWidget)
            box.connect("clicked(bool)", lambda checked, name=name: self.defect_changed(name, checked))
            self.defects[name] = box
        self.columnHeadings = []
        for column, (title, names) in enumerate(QUALITY_DEFECT_COLUMNS):
            heading = qt.QLabel(title)
            heading.setStyleSheet("QLabel {font-weight:600;} QLabel:enabled {color:#465563;}")
            self.columnHeadings.append(heading)
            self.defectGrid.addWidget(heading, 0, column)
            self.defectGrid.setColumnStretch(column, 1)
            for row, name in enumerate(names, 1):
                self.defectGrid.addWidget(self.defects[name], row, column)
        layout.addLayout(self.defectGrid)
        self.legacyHeading = qt.QLabel("既往已选")
        layout.addWidget(self.legacyHeading)
        for name, box in self.defects.items():
            if name not in GRADE_34_DEFECTS:
                layout.addWidget(box)
        self.reason = qt.QLineEdit()
        self.reason.setMaxLength(2000)
        self.reason.connect("textEdited(QString)", self.changed)
        layout.addWidget(self.reason)
        self.show_defects(None)

        self.diagnosisWidget = qt.QGroupBox("最终诊断结果")
        layout = qt.QVBoxLayout(self.diagnosisWidget)
        options = [(stage, stage) for stage in ("无尘肺", "壹期", "贰期", "叁期")]
        self.stage = RadioChoices(self.diagnosisWidget, options, self.changed)
        choices = qt.QHBoxLayout()
        for value, label in options:
            button = self.stage.buttons[value]
            button.setAccessibleName("最终诊断结果 · " + label)
            choices.addWidget(button, 1)
        layout.addLayout(choices)
        self.note = qt.QLineEdit()
        self.note.setPlaceholderText("诊断备注（选填）")
        self.note.connect("textEdited(QString)", self.changed)
        layout.addWidget(self.note)
        self.saved_diagnosis = {}

        self.partitionWidget = qt.QGroupBox("肺野与六区")
        layout = qt.QVBoxLayout(self.partitionWidget)
        layout.setSpacing(3)
        row = qt.QHBoxLayout()
        self.autoButton = qt.QPushButton("自动肺野 / 六区")
        self.autoButton.connect("clicked()", self.segment)
        self.editLungsButton = qt.QPushButton("修正肺野")
        self.editLungsButton.connect("clicked()", self.edit_lungs)
        self.editPointsButton = qt.QPushButton("调整分界")
        self.editPointsButton.setToolTip("拖动 R-A / L-A 肺尖、R-D / L-D 膈顶，六区会重新计算。")
        self.editPointsButton.setCheckable(True)
        self.editPointsButton.connect("toggled(bool)", self.edit_landmarks)
        for button in (self.autoButton, self.editLungsButton, self.editPointsButton):
            row.addWidget(button)
        layout.addLayout(row)
        row = qt.QHBoxLayout()
        self.partition = ImagePartition(self.partition_edited, self.w.showError)
        self.outlineCheck = qt.QCheckBox("肺轮廓线")
        self.dividerCheck = qt.QCheckBox("肺区分割线")
        self.outlineCheck.setToolTip("显示左右肺野的外轮廓。")
        self.dividerCheck.setToolTip("显示上、中、下肺区的分割线及定位点。")
        self.dividerCheck.setChecked(self.partition.show_dividers)
        for box in (self.outlineCheck, self.dividerCheck):
            box.connect("toggled(bool)", self.set_partition_visibility)
            row.addWidget(box)
        self.confirmButton = qt.QPushButton("确认分区")
        self.confirmButton.connect("clicked()", self.confirm_partition)
        row.addWidget(self.confirmButton)
        self.clearButton = qt.QPushButton("清除分区")
        self.clearButton.connect("clicked()", self.clear_partition)
        row.addWidget(self.clearButton)
        layout.addLayout(row)

        self.audioWidget = ctk.ctkCollapsibleButton()
        self.audioWidget.text = "语音备注"
        self.audioWidget.collapsed = True
        layout = qt.QVBoxLayout(self.audioWidget)
        layout.setSpacing(3)
        row = qt.QHBoxLayout()
        self.recordButton = qt.QPushButton("● 开始录音")
        self.recordButton.setToolTip("使用系统默认麦克风；录音随当前病例和读者保存。")
        self.recordButton.connect("clicked()", self.toggle_recording)
        row.addWidget(self.recordButton)
        self.audioCombo = qt.QComboBox()
        self.audioCombo.setMinimumContentsLength(8)
        row.addWidget(self.audioCombo, 1)
        self.playButton = qt.QPushButton("回放")
        self.playButton.connect("clicked()", self.play_audio)
        row.addWidget(self.playButton)
        self.removeAudioButton = qt.QPushButton("移除")
        self.removeAudioButton.setToolTip("从当前记录移除；历史版本仍保留原始录音。")
        self.removeAudioButton.connect("clicked()", self.remove_audio)
        row.addWidget(self.removeAudioButton)
        layout.addLayout(row)
        self.audioTimer = qt.QTimer()
        self.audioTimer.setInterval(250)
        self.audioTimer.connect("timeout()", self.recording_time)

    def show_defects(self, grade):
        editable = grade in (3, 4)
        for heading in self.columnHeadings:
            heading.setEnabled(editable)
        for name, box in self.defects.items():
            box.setVisible(name in GRADE_34_DEFECTS or box.isChecked())
            box.setEnabled(editable and not (name == "异物" and self.foreign_body_marked))
        self.legacyHeading.setVisible(any(box.isChecked() for name, box in self.defects.items() if name not in GRADE_34_DEFECTS))
        self.legacyHeading.setEnabled(editable)
        for value in (1, 2):
            self.qualityChoices.buttons[value].setEnabled(not self.foreign_body_marked)
        self.reason.setEnabled(editable)
        other_required = editable and self.defects["其他"].isChecked()
        self.reason.setPlaceholderText("质量缺陷说明（选择其他时必填）" if other_required else "质量缺陷说明（选填）")

    def detail_group(self, grade):
        return 3 if grade == 4 or (grade is None and self.foreign_body_marked) else grade

    def sync_foreign_body(self, annotations):
        marked = has_foreign_body(annotations)
        if self.foreign_body_marked == marked:
            return
        details = self.quality_details()
        self.quality_detail_drafts[self.quality_detail_group] = details
        self.foreign_body_marked = marked
        if marked and self.qualityChoices.value in (1, 2):
            self.qualityChoices.set_value(None)
            details = self.quality_detail_drafts.get(3, details)
        self.set_quality_details(self.qualityChoices.value, details)

    def grade_changed(self):
        if self.restoring or not hasattr(self, "defects") or self.w.updating:
            return
        grade = self.qualityChoices.value
        # Poor and unusable share the same checklist. Keep other grades' details
        # available if the reader switches back while editing this assessment.
        group = self.detail_group(grade)
        if group != self.quality_detail_group:
            previous = self.quality_details()
            self.quality_detail_drafts[self.quality_detail_group] = previous
            self.set_quality_details(grade, self.quality_detail_drafts.get(group, {}))
        else:
            self.show_defects(grade)
        self.changed()

    def defect_changed(self, name, checked):
        if checked:
            for other, box in self.defects.items():
                if other != name and "无明显缺陷" in (other, name):
                    box.setChecked(False)
        self.show_defects(self.qualityChoices.value)
        self.changed()

    def quality(self):
        return {"grade": self.qualityChoices.value, **self.quality_details()}

    def quality_details(self):
        return {"reason": self.reason.text, "defects": [name for name, box in self.defects.items() if box.isChecked()]}

    def diagnosis(self):
        return {"stage": self.stage.value or self.saved_diagnosis.get("stage"),
                "note": self.note.text}

    def set_quality_details(self, grade, quality):
        self.quality_detail_group = self.detail_group(grade)
        for name, box in self.defects.items():
            box.setChecked(name in quality.get("defects", []))
        if self.foreign_body_marked:
            self.defects["异物"].setChecked(True)
            self.defects["无明显缺陷"].setChecked(False)
        self.reason.setText(quality.get("reason", ""))
        self.show_defects(grade)

    def restore_reading(self, quality, diagnosis):
        self.foreign_body_marked = has_foreign_body(self.w.spatialState)
        grade = quality.get("grade")
        self.qualityChoices.set_value(grade)
        self.quality_detail_drafts.clear()
        self.set_quality_details(grade, quality)
        missing = quality.get("grade") in (3, 4) and not quality.get("defects")
        if missing:
            self.reason.setPlaceholderText("缺陷未记录 · 可勾选上方标签")
        self.stage.set_value(diagnosis.get("stage"))
        self.saved_diagnosis = dict(diagnosis)
        self.note.setText(diagnosis.get("note", ""))

    def changed(self, *_):
        if self.restoring or self.w.updating or self.w.currentRecord is None:
            return
        self.w.currentRecord["status"] = "draft"
        self.w.dirty = True
        self.w.setSaveStatus("正在保存…")
        self.w.saveTimer.start()
        self.update_controls()

    def restore(self):
        self.restoring = True
        record = self.w.currentRecord
        self.partition_state = copy.deepcopy(record["partition"])
        cached = None
        if self.partition_state is None:
            cached = self.w.store.preference("model:" + record["case_id"])
            if cached and cached["source_sha256"] == self.w.cases[self.w.currentIndex]["source_sha256"]:
                self.partition_state = copy.deepcopy(cached)
        try:
            self.restore_reading(record["quality"], record["diagnosis"])
            self.audio = copy.deepcopy(record["audio"])
            self.editPointsButton.setChecked(False)
            self.partition.restore(self.w.volume, self.partition_state, self.w.store.assets)
        except Exception as exc:
            self.partition.clear()
            self.w.showError("分区恢复失败：" + str(exc) + "；可清除损坏分区后重新生成。")
        finally:
            self.restoring = False
        self.update_audio_list()
        if cached is not None and self.partition.state is not None:
            self.changed()
        self.update_controls()
        if self.partition_state is None:
            volume = self.w.volume
            reader = self.w.currentReader

            def start_after_load():
                if self.w.volume is not volume or self.w.currentReader != reader or self.partition_state is not None or self.segmenting:
                    return
                if self.w.busy.nesting:
                    qt.QTimer.singleShot(50, start_after_load)
                else:
                    self.segment()

            qt.QTimer.singleShot(0, start_after_load)

    def capture(self):
        if self.partition.state is not None:
            self.partition_state = self.partition.capture()
        return {"quality": self.quality(), "diagnosis": self.diagnosis(),
                "partition": self.partition_state, "audio": self.audio}

    def prepare_leave(self):
        if self.segmenting:
            return False
        if not self.stop_recording():
            return False
        if self.player:
            self.player.close()
            self.player = None
        self.partition.close_editor()
        self.partition.timer.stop()
        self.editPointsButton.setChecked(False)
        return True

    def clear(self, preserve=False):
        if preserve and self.partition.state is not None:
            self.partition_state = self.partition.capture()
        self.partition.clear()
        if not preserve:
            self.partition_state = None
            self.audio = []
        self.update_audio_list()

    def close(self):
        self.prepare_leave()
        self.partition.clear()
        self.jobs.clear()
        for worker in (self.model_worker, self.audio_worker, self.player):
            if worker:
                worker.close()
        self.model_worker = self.audio_worker = self.player = None
        self.end_segmentation()
        self.audioTimer.stop()

    def segment(self):
        if self.w.currentRecord is None or self.partition_state is not None or self.segmenting or self.w.busy.nesting:
            return False
        if not self.w.prepareLeave():
            return False
        self.segmenting = True
        try:
            self.w.busy.begin("正在分割肺野与六区…")
            self.w.markups.finish()
            if self.model_worker is None or self.model_worker.process.state() == qt.QProcess.NotRunning:
                self.model_worker = Worker(self.root, "model", self.model_event, self.model_ended)
            case = self.w.cases[self.w.currentIndex]
            key = uuid.uuid4().hex
            directory = self.w.store.directory / "model-inputs"
            directory.mkdir(parents=True, exist_ok=True)
            path = directory / (case["case_id"] + ".npy")
            image = slicer.util.arrayFromVolume(self.w.volume)[0].astype(np.float32)
            if self.w.defaultDisplay["color"] == "vtkMRMLColorTableNodeInvertedGrey":
                image = image.min() + image.max() - image
            np.save(path, image)
            job = {"id": key, "case_id": case["case_id"], "reader_id": self.w.currentReader,
                   "source_sha256": case["source_sha256"], "project": str(self.w.store.directory), "input": str(path)}
            self.jobs[key] = job
            self.model_worker.send(job)
            self.update_controls()
            return True
        except Exception as exc:
            self.end_segmentation()
            self.w.showError("自动分割未启动：" + str(exc))
            self.update_controls()
            return False

    def model_event(self, value):
        job = self.jobs.get(value.get("job"))
        if not job:
            return
        if value["event"] == "progress":
            self.autoButton.setText("加载模型…" if "加载" in value["text"] else "分割中…")
            self.autoButton.setToolTip(value["text"])
            self.w.busy.set_text("正在分割肺野与六区…\n" + value["text"])
            return
        try:
            if value["event"] == "error":
                self.w.showError("自动分割失败：" + value["message"])
                return
            if self.w.store is None or str(self.w.store.directory) != job["project"]:
                return
            self.w.busy.set_text("正在分割肺野与六区…\n正在显示并保存结果…")
            partition = value["partition"]
            case = next(c for c in self.w.cases if c["case_id"] == job["case_id"])
            validate_partition(partition, case, self.w.store.assets)
            if partition["source_sha256"] != case["source_sha256"]:
                raise ValueError("模型结果不对应原始胸片。")
            self.w.store.set_preference("model:" + job["case_id"], partition)
            if self.w.currentRecord and self.w.currentRecord["case_id"] == job["case_id"] and self.w.currentReader == job["reader_id"] and self.partition_state is None:
                self.partition_state = partition
                self.partition.restore(self.w.volume, partition, self.w.store.assets)
                self.changed()
                self.w.flushSave()
        except Exception as exc:
            self.w.showError("分割结果未应用：" + str(exc))
        finally:
            self.end_segmentation()
            self.update_controls()

    def end_segmentation(self):
        self.jobs.clear()
        if self.segmenting:
            self.segmenting = False
            self.w.busy.end()

    def model_ended(self, code, _errors):
        if self.segmenting:
            self.end_segmentation()
            self.w.showError(f"分割进程已停止（{code}），当前评分仍保留，可重试。")
            self.update_controls()

    def partition_edited(self):
        self.changed()

    def set_partition_visibility(self, *_):
        self.partition.set_visibility(self.outlineCheck.isChecked(), self.dividerCheck.isChecked())

    def edit_lungs(self):
        self.w.markups.finish()
        self.editPointsButton.setChecked(False)
        self.partition.open_editor()

    def edit_landmarks(self, enabled):
        if not self.restoring:
            self.w.markups.finish()
        self.partition.edit_landmarks(enabled)

    def confirm_partition(self):
        try:
            self.partition.close_editor()
            value = self.partition.capture()
            if value is None:
                return False
            value["state"], value["confirmed_at"] = "confirmed", utc_now()
            value["confirmed_by"] = self.w.currentReader
            validate_partition(value, self.w.cases[self.w.currentIndex], self.w.store.assets, complete=True)
            self.partition.state = value
            self.partition_state = value
            self.editPointsButton.setChecked(False)
            self.changed()
            return self.w.flushSave()
        except Exception as exc:
            self.w.showError("分区尚不能确认：" + str(exc))
            return False

    def clear_partition(self):
        self.partition.clear()
        self.partition_state = None
        self.editPointsButton.setChecked(False)
        if self.w.store and self.w.currentRecord:
            self.w.store.set_preference("model:" + self.w.currentRecord["case_id"], None)
        self.changed()
        self.w.flushSave()

    def toggle_recording(self):
        if self.audio_worker and self.audio_worker.process.state() != qt.QProcess.NotRunning:
            return self.stop_recording()
        try:
            if self.player:
                self.player.close()
                self.player = None
            job = {"id": uuid.uuid4().hex, "project": str(self.w.store.directory),
                   "case_id": self.w.currentRecord["case_id"], "reader_id": self.w.currentReader}
            self.audio_job = job
            self.last_audio_error = None
            self.audio_worker = Worker(self.root, "record", self.audio_event, self.audio_ended, job)
            self.update_controls()
            return True
        except Exception as exc:
            self.w.showError("录音未启动：" + str(exc))
            return False

    def audio_event(self, value):
        if value["event"] == "recording":
            self.recording_started = time.monotonic()
            self.audioTimer.start()
            self.recording_time()
        elif value["event"] == "recorded":
            self.audioTimer.stop()
            recording = value.get("recording")
            job = self.audio_job
            if recording and self.w.currentRecord and self.w.currentRecord["case_id"] == job["case_id"] and self.w.currentReader == job["reader_id"] and str(self.w.store.directory) == job["project"]:
                if not any(a["id"] == recording["id"] for a in self.audio):
                    self.audio.append(recording)
                    self.changed()
            self.update_audio_list()
            if not recording:
                self.w.showError("未录入音频，请重试。")
            if value.get("warning"):
                self.w.showError(value["warning"] + " 已录入的部分已保存。")
        elif value["event"] == "error":
            self.last_audio_error = value["message"]
            self.audioTimer.stop()
            self.w.showError("录音失败：" + value["message"])

    def audio_ended(self, code, _errors):
        self.audioTimer.stop()
        self.recording_started = None
        self.audio_stop_error = None
        if code and self.last_audio_error is None:
            self.last_audio_error = "录音进程意外结束。"
            self.w.showError("录音进程意外结束；已写入文件会在重开项目时检查恢复。")
        self.update_controls()

    def recording_time(self):
        if self.recording_started is not None:
            seconds = int(time.monotonic() - self.recording_started)
            self.recordButton.setText(f"■ 停止 {seconds // 60:02d}:{seconds % 60:02d}")

    def stop_recording(self):
        if self.audio_worker:
            if not self.audio_worker.stop_recording():
                self.audio_stop_error = "录音仍在保存，请稍后重试；暂不能切换病例。"
                self.w.showError(self.audio_stop_error)
                self.update_controls()
                return False
            self.audioTimer.stop()
            self.recording_started = None
        self.audio_stop_error = None
        self.update_controls()
        return True

    def update_audio_list(self):
        self.audioWidget.text = f"语音备注 · {len(self.audio)} 条" if self.audio else "语音备注"
        selected = self.audioCombo.currentData
        self.audioCombo.clear()
        for index, recording in enumerate(self.audio):
            seconds = round(recording["duration_seconds"])
            suffix = " · 中断恢复" if recording.get("interrupted") else ""
            self.audioCombo.addItem(f"录音 {index + 1} · {seconds // 60:02d}:{seconds % 60:02d}{suffix}", recording["id"])
        found = self.audioCombo.findData(selected)
        self.audioCombo.setCurrentIndex(found if found >= 0 else self.audioCombo.count - 1)

    def play_audio(self):
        if self.player and self.player.process.state() != qt.QProcess.NotRunning:
            self.player.close()
            self.player = None
            self.update_controls()
            return
        selected = next((a for a in self.audio if a["id"] == self.audioCombo.currentData), None)
        if selected:
            try:
                path = resolve_asset(self.w.store.directory, selected["path"])
                self.w.store.assets.read(selected)
                self.player = Worker(self.root, "play", self.play_event, lambda *_: self.update_controls(), {"path": str(path)})
                self.update_controls()
            except Exception as exc:
                self.w.showError("无法回放：" + str(exc))

    def play_event(self, value):
        if value["event"] == "error":
            self.w.showError("回放失败：" + value["message"])

    def remove_audio(self):
        selected = self.audioCombo.currentData
        self.audio = [a for a in self.audio if a["id"] != selected]
        self.update_audio_list()
        self.changed()
        self.w.flushSave()

    def update_controls(self):
        active = self.w.currentRecord is not None and self.w.volume is not None
        present = self.partition_state is not None
        editable = self.partition.state is not None
        recording = self.audio_worker is not None and self.audio_worker.process.state() != qt.QProcess.NotRunning
        playing = self.player is not None and self.player.process.state() != qt.QProcess.NotRunning
        for control in (self.qualityWidget, self.diagnosisWidget, self.recordButton):
            control.setEnabled(active)
        self.autoButton.setEnabled(active and not present and not self.jobs)
        self.editLungsButton.setEnabled(active and editable)
        self.editPointsButton.setEnabled(active and editable)
        self.confirmButton.setEnabled(active and editable)
        self.outlineCheck.setEnabled(active and editable)
        self.dividerCheck.setEnabled(active and editable)
        self.clearButton.setEnabled(active and present)
        self.audioCombo.setEnabled(active and bool(self.audio) and not recording)
        self.playButton.setEnabled(active and bool(self.audio) and not recording)
        self.removeAudioButton.setEnabled(active and bool(self.audio) and not recording and not playing)
        if recording and self.recording_started is not None:
            self.recording_time()
        else:
            self.recordButton.setText("启动录音…" if recording else "● 开始录音")
        self.playButton.setText("停止" if playing else "回放")
        self.recordButton.setStyleSheet("color:#d96767; font-weight:600;" if recording else "")
        if self.jobs:
            self.autoButton.setText("分割中…")
        else:
            self.autoButton.setText("已生成分区" if present else "自动肺野 / 六区")
            self.autoButton.setToolTip("肺野与六区已生成。" if present else "自动生成左右肺野与六个读片区域。")
        state = self.partition.state["state"] if editable else None
        labels = {"pending_review": "待确认", "edited": "已修正，待重新确认", "confirmed": "分区已确认"}
        self.confirmButton.setText("已确认" if state == "confirmed" else "确认分区")
        self.confirmButton.setToolTip(labels.get(state, "确认当前肺野与六区分界。"))
        background, foreground, border = ("#2f8750", "#ffffff", "#24703f") if state == "confirmed" else ("#f5c84b", "#4a3600", "#c99b20")
        self.confirmButton.setStyleSheet(
            f"QPushButton {{background-color:{background}; color:{foreground}; border:1px solid {border};"
            "border-radius:4px; padding:4px 8px; font-weight:600;}"
            "QPushButton:disabled {background-color:#eeeeee; color:#989898; border-color:#c8c8c8;}")
        self.w.updateCompletionControls()
