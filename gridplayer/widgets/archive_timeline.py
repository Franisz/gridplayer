from PyQt6.QtCore import QRectF, QSignalBlocker, Qt, pyqtSignal
from PyQt6.QtGui import QColor
from PyQt6.QtWidgets import QSlider, QStyle, QStyleOptionSlider, QStylePainter

from gridplayer.utils.camera_archive import DAY_SECONDS

RECORDING_COLOR = QColor("#37828b")
MOTION_COLOR = QColor("#e69b35")


class ArchiveTimeline(QSlider):
    seek_requested = pyqtSignal(int)

    def __init__(self, parent=None):
        super().__init__(Qt.Orientation.Horizontal, parent)
        self.setLayoutDirection(Qt.LayoutDirection.LeftToRight)
        self.setRange(0, DAY_SECONDS - 1)
        self.setPageStep(60 * 60)
        self.setTracking(False)
        self.setMinimumHeight(26)
        self.valueChanged.connect(self.seek_requested)
        self._intervals = []

    def set_intervals(self, intervals):
        # Motion remains visible where a regular clip covers the same time.
        self._intervals = sorted(intervals, key=lambda span: span[2])
        self.update()

    def _track(self, option):
        handle = self.style().pixelMetric(QStyle.PixelMetric.PM_SliderLength, option)
        radius = handle / 2
        return QRectF(
            radius, (self.height() - 10) / 2, max(1, self.width() - handle), 10
        )

    def paintEvent(self, event):
        option = QStyleOptionSlider()
        self.initStyleOption(option)
        track = self._track(option)
        painter = QStylePainter(self)
        painter.fillRect(track, self.palette().midlight())
        painter.save()
        painter.setClipRect(track)
        for start, end, is_motion in self._intervals:
            left = track.left() + track.width() * start / DAY_SECONDS
            width = max(1, track.width() * (end - start) / DAY_SECONDS)
            painter.fillRect(
                QRectF(left, track.top(), width, track.height()),
                MOTION_COLOR if is_motion else RECORDING_COLOR,
            )
        painter.restore()
        option.subControls = QStyle.SubControl.SC_SliderHandle
        painter.drawComplexControl(QStyle.ComplexControl.CC_Slider, option)

    def _second_at(self, x):
        option = QStyleOptionSlider()
        self.initStyleOption(option)
        track = self._track(option)
        return max(
            0,
            min(self.maximum(), int((x - track.left()) * DAY_SECONDS / track.width())),
        )

    def mousePressEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton:
            super().mousePressEvent(event)
            return
        self.setSliderDown(True)
        self.setSliderPosition(self._second_at(event.position().x()))
        event.accept()

    def mouseMoveEvent(self, event):
        if self.isSliderDown():
            self.setSliderPosition(self._second_at(event.position().x()))
            event.accept()
        else:
            super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton or not self.isSliderDown():
            super().mouseReleaseEvent(event)
            return
        second = self._second_at(event.position().x())
        with QSignalBlocker(self):
            self.setSliderPosition(second)
            self.setSliderDown(False)
            self.setValue(second)
        self.seek_requested.emit(second)
        event.accept()
