from datetime import datetime, time, timedelta
from pathlib import Path

from PyQt6.QtCore import QSignalBlocker, Qt, QTime, pyqtSignal
from PyQt6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QPushButton,
    QTimeEdit,
    QVBoxLayout,
)

from gridplayer.utils.camera_archive import (
    archive_dates,
    archive_list_day,
    day_intervals,
    motion_neighbors,
    playback_at,
    recordings_for_day,
)
from gridplayer.utils.off_thread import OffThread
from gridplayer.utils.qt import translate
from gridplayer.widgets.archive_timeline import (
    MOTION_COLOR,
    RECORDING_COLOR,
    ArchiveTimeline,
)


class CameraArchiveDialog(QDialog):
    folder_loaded = pyqtSignal(str)
    play_requested = pyqtSignal(str, object, object, int, int)

    def __init__(self, folder: str, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setWindowTitle(translate("Camera Archive", "Camera Archive"))
        self.resize(600, 440)
        self._cameras = {}
        self._recordings = []
        self._recording_rows = {}
        self._choice = None
        self._motion_choices = (None, None)
        self._block = None
        self._following = False
        self._request = 0
        self._reading_folder = ""
        self._reader = OffThread(self)
        self._reader.done.connect(self._read)

        self.folder = QLineEdit(folder, self)
        browse = QPushButton(translate("Camera Archive", "Browse…"), self)
        load = QPushButton(translate("Camera Archive", "Load"), self)
        browse.clicked.connect(self._browse)
        load.clicked.connect(self._load)
        self.folder.returnPressed.connect(self._load)
        folder_row = QHBoxLayout()
        folder_row.addWidget(self.folder, 1)
        folder_row.addWidget(browse)
        folder_row.addWidget(load)

        self.camera = QComboBox(self)
        self.day = QComboBox(self)
        self.time = QTimeEdit(self)
        self.time.setDisplayFormat("HH:mm:ss")
        self.camera.currentIndexChanged.connect(self._select_camera)
        self.day.currentIndexChanged.connect(self._select_day)
        self.time.timeChanged.connect(self._select_time)

        self.timeline = ArchiveTimeline(self)
        self.timeline.setAccessibleName(translate("Camera Archive", "24-hour timeline"))
        self.timeline.seek_requested.connect(self._seek_day)
        self.previous_motion = QPushButton(
            translate("Camera Archive", "Previous Motion"), self
        )
        self.next_motion = QPushButton(translate("Camera Archive", "Next Motion"), self)
        self.previous_motion.clicked.connect(lambda: self._jump_to_motion(0))
        self.next_motion.clicked.connect(lambda: self._jump_to_motion(1))

        self.clips = QListWidget(self)
        self.clips.setAccessibleName(translate("Camera Archive", "Recordings"))
        self.clips.currentRowChanged.connect(self._select_clip)
        self.clips.itemDoubleClicked.connect(self._play)
        self.status = QLabel(self)
        self.status.setWordWrap(True)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, self)
        self.play = buttons.addButton(
            translate("Camera Archive", "Play in New Tile"),
            QDialogButtonBox.ButtonRole.ActionRole,
        )
        self.play.clicked.connect(self._play)
        buttons.rejected.connect(self.reject)

        form = QFormLayout()
        form.addRow(translate("Camera Archive", "Archive folder"), folder_row)
        form.addRow(translate("Camera Archive", "Camera"), self.camera)
        form.addRow(translate("Camera Archive", "Date"), self.day)
        form.addRow(translate("Camera Archive", "Time"), self.time)
        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(self.timeline)
        layout.addLayout(self._hour_labels())
        layout.addLayout(self._timeline_controls())
        layout.addWidget(self.clips, 1)
        layout.addWidget(self.status)
        layout.addWidget(buttons)
        self._load()

    def _hour_labels(self):
        labels = QHBoxLayout()
        for hour in (0, 6, 12, 18, 24):
            if hour:
                labels.addStretch()
            labels.addWidget(QLabel(f"{hour:02}:00", self))
        return labels

    def _timeline_controls(self):
        controls = QHBoxLayout()
        for color, name in (
            (RECORDING_COLOR, translate("Camera Archive", "Recording")),
            (MOTION_COLOR, translate("Camera Archive", "Motion")),
        ):
            swatch = QLabel(self)
            swatch.setFixedSize(10, 10)
            swatch.setStyleSheet(f"background-color: {color.name()}")
            controls.addWidget(swatch)
            controls.addWidget(QLabel(name, self))
        controls.addStretch()
        controls.addWidget(self.previous_motion)
        controls.addWidget(self.next_motion)
        return controls

    def _browse(self):
        folder = QFileDialog.getExistingDirectory(
            self, translate("Camera Archive", "Select the camera archive folder")
        )
        if folder:
            self.folder.setText(folder)
            self._load()

    def _start_read(self, operation, function, *args):
        self._request += 1
        self.status.setText(translate("Camera Archive", "Reading the archive…"))
        self._reader.run(f"{self._request}:{operation}", function, *args)

    def _load(self):
        with QSignalBlocker(self.camera), QSignalBlocker(self.day):
            self.camera.clear()
            self.day.clear()
        self._clear_clips()
        self._cameras = {}
        typed = self.folder.text().strip()
        if not typed:
            self._request += 1
            self.status.setText(
                translate(
                    "Camera Archive", "Choose the folder containing your cameras."
                )
            )
            return
        try:
            folder = Path(typed).expanduser().absolute()
        except (OSError, RuntimeError, ValueError):
            self._request += 1
            self.show_unavailable()
            return
        self._reading_folder = str(folder)
        self._start_read("dates", archive_dates, folder)
        self.folder.setText(self._reading_folder)

    def _read(self, request, result, error):
        number, operation = request.split(":")
        if int(number) != self._request:
            return
        if error is not None:
            self.show_unavailable()
        elif operation == "dates":
            self.folder_loaded.emit(self._reading_folder)
            self._cameras = result
            with QSignalBlocker(self.camera):
                self.camera.addItems(result)
            if result:
                self._select_camera()
            else:
                self.status.setText(
                    translate(
                        "Camera Archive",
                        "No camera folders with recording dates found.",
                    )
                )
        else:
            self._show_clips(result)

    def _select_camera(self):
        with QSignalBlocker(self.day):
            self.day.clear()
            for day in sorted(self._cameras[self.camera.currentText()], reverse=True):
                self.day.addItem(day.isoformat(), day)
        self._select_day()

    def _select_day(self):
        self._clear_clips()
        day = self.day.currentData()
        if day is not None:
            self._start_read(
                "clips",
                recordings_for_day,
                self._cameras[self.camera.currentText()],
                day,
            )

    def _clear_clips(self):
        self._recordings = []
        self._recording_rows = {}
        self._choice = None
        self._following = False
        self.clips.clear()
        self.timeline.set_intervals([])
        with QSignalBlocker(self.timeline):
            self.timeline.setValue(0)
        self.timeline.setEnabled(False)
        self._update_motion(None)
        self.time.setEnabled(False)
        self.play.setEnabled(False)

    def _show_clips(self, recordings, requested=None):
        self._recordings = recordings
        if not recordings:
            self.status.setText(
                translate("Camera Archive", "No recordings on this date.")
            )
            return
        self._recording_rows = {clip.path: row for row, clip in enumerate(recordings)}
        with QSignalBlocker(self.clips):
            self.clips.clear()
            self.clips.addItems(
                [
                    f"{clip.start:%H:%M:%S} - {clip.end:%H:%M:%S}"
                    + ("  [M]" if clip.is_motion else "")
                    for clip in recordings
                ]
            )
        self.timeline.set_intervals(day_intervals(recordings, self.day.currentData()))
        self.timeline.setEnabled(True)
        self.time.setEnabled(True)
        if requested is None:
            self._select_clip(0)
        else:
            self._show_choice(requested, playback_at(recordings, requested))

    def _select_clip(self, row):
        if row >= 0:
            self._following = False
            clip = self._recordings[row]
            start = max(clip.start, datetime.combine(self.day.currentData(), time.min))
            offset = int((start - clip.start) / timedelta(milliseconds=1))
            self._show_choice(start, (row, offset))

    def _select_time(self):
        day = self.day.currentData()
        if day is None or not self._recordings:
            return
        self._following = False
        requested = datetime.combine(day, self.time.time().toPyTime())
        self._show_choice(requested, playback_at(self._recordings, requested))

    def _show_choice(self, requested, choice):
        self._choice = choice
        clock = QTime(requested.hour, requested.minute, requested.second)
        second = requested.hour * 3600 + requested.minute * 60 + requested.second
        with QSignalBlocker(self.time), QSignalBlocker(self.timeline):
            self.time.setTime(clock)
            if not self.timeline.isSliderDown():
                self.timeline.setValue(second)
        self.play.setEnabled(self._choice is not None)
        with QSignalBlocker(self.clips):
            self.clips.setCurrentRow(self._choice[0] if self._choice else -1)
        self._update_motion(requested)
        if self._choice is None:
            message = translate("Camera Archive", "No recording at or after this time.")
        elif self._recordings[self._choice[0]].start > requested:
            message = translate(
                "Camera Archive",
                "No recording at this time. Play starts at the next clip.",
            )
        else:
            message = ""
        self.status.setText(message)

    def _seek_day(self, second):
        self._following = False
        day = self.day.currentData()
        if day is not None and self._recordings:
            requested = datetime.combine(day, time.min) + timedelta(seconds=second)
            self._show_choice(requested, playback_at(self._recordings, requested))
            self._play()

    def _update_motion(self, requested):
        self._motion_choices = (
            motion_neighbors(self._recordings, requested)
            if requested is not None
            else (None, None)
        )
        self.previous_motion.setEnabled(self._motion_choices[0] is not None)
        self.next_motion.setEnabled(self._motion_choices[1] is not None)

    def _jump_to_motion(self, direction):
        row = self._motion_choices[direction]
        if row is not None:
            self._select_clip(row)
            self._play()

    def _play(self):
        if self._choice is not None:
            name = f"{self.camera.currentText()} · {self.day.currentText()}"
            self.play_requested.emit(
                name, self.day.currentData(), self._recordings, *self._choice
            )

    def follow_playback(self, block):
        if self._block is not block:
            self._detach_block()
            self._block = block
            block.time_change.connect(self._show_playback_time)
            block.list_place_change.connect(self._follow_recordings)
            block.closing.connect(self._detach_block)
        self._following = True
        self.play.setText(translate("Camera Archive", "Play from Time"))

    def _detach_block(self):
        if self._block is not None:
            self._block.time_change.disconnect(self._show_playback_time)
            self._block.list_place_change.disconnect(self._follow_recordings)
            self._block.closing.disconnect(self._detach_block)
            self._block = None
        self._following = False
        self.play.setText(translate("Camera Archive", "Play in New Tile"))

    def _follow_recordings(self, _place):
        day = self.day.currentData()
        media = self._block.media_list
        folder = self._cameras.get(self.camera.currentText(), {}).get(day)
        if media is None or folder is None:
            return
        archive = archive_list_day(media.items, media.archive_day)
        if archive is None or archive[:2] != (folder.parent, day):
            return
        recordings = [clip for _, clip in archive[2]]
        if recordings != self._recordings:
            requested = datetime.combine(day, self.time.time().toPyTime())
            self._show_clips(recordings, requested)
            self._show_playback_time(self._block.time, 0)

    def _show_playback_time(self, position, _length):
        if (
            not self._following
            or self.time.hasFocus()
            or not self._block.is_video_initialized
            or self._block.video_params.is_stopped
            or position < 0
        ):
            return
        row = self._recording_rows.get(self._block.video_params.uri)
        if row is None:
            return
        clip = self._recordings[row]
        requested = clip.start + timedelta(milliseconds=position)
        if requested.date() == self.day.currentData():
            second = requested.hour * 3600 + requested.minute * 60 + requested.second
            if row != self.clips.currentRow() or second != self.timeline.value():
                self._show_choice(requested, (row, position))

    def show_unavailable(self):
        self._following = False
        self.status.setText(
            translate(
                "Camera Archive",
                "Could not read the archive. Check the folder and try again.",
            )
        )
