from contextlib import suppress
from datetime import datetime, time, timedelta
from os import SEEK_END
from uuid import uuid4

from gridplayer.models.media_list import ListItem, MediaList
from gridplayer.models.seek_mark import SeekMark, SeekMarkKind
from gridplayer.utils.camera_archive import (
    DAY_MILLISECONDS,
    adjacent_recording_day,
    archive_list_day,
    day_intervals,
    motion_neighbors,
    playback_at,
)
from gridplayer.utils.list_navigator import is_item_there, list_neighbour
from gridplayer.utils.off_thread import OffThread
from gridplayer.utils.qt import translate
from gridplayer.widgets.archive_timeline import MOTION_COLOR, RECORDING_COLOR
from gridplayer.widgets.video_block_guards import VideoBlockPart, only_initialized
from gridplayer.widgets.video_surface_sw import SoftwareVideoSurface

PREFETCH_BYTES = 1024 * 1024
PREFETCH_TAIL_BYTES = 2 * PREFETCH_BYTES
START_BEFORE_EOF_MS = 1_000
TRANSITION_FRAME_MS = 750


def _warm_recording(path, include_tail):
    # Let the filesystem cache keep the bytes for the player's own open.
    with suppress(OSError), path.open("rb") as recording:
        recording.read(PREFETCH_BYTES)
        if include_tail:
            end = recording.seek(0, SEEK_END)
            tail = max(PREFETCH_BYTES, end - PREFETCH_TAIL_BYTES)
            if tail < end:
                recording.seek(tail)
                recording.read(end - tail)


def _warm_neighbors(following, previous):
    if following is not None:
        _warm_recording(following, include_tail=False)
    if previous is not None:
        _warm_recording(previous, include_tail=True)


def _available_item(media_list, place):
    if is_item_there(media_list.items[place.index]):
        return place.index
    return list_neighbour(media_list, place, 1)[0]


class ArchivePlayback(VideoBlockPart):
    def __init__(self, block):
        super().__init__(block)
        self._list = None
        self._camera = None
        self._midnight = None
        self._indexes = ()
        self._recordings = ()
        self._positions = {}
        self._offsets = {}
        self._marks = ()
        self._day_reader = OffThread(block)
        self._day_reader.done.connect(self._day_loaded)
        self._pending_day = None
        self._file_reader = OffThread(block)
        self._file_reader.done.connect(self._file_checked)
        self._pending_file = None
        self._prefetch = OffThread(block)
        self._prefetch.done.connect(self._warm_finished)
        self._warming = False
        self._warmed_neighbors = None

    @property
    def is_current_recording(self):
        params = self._block.video_params
        return params is not None and params.uri in self._positions

    def check_file(self):
        block = self._block
        if not self.is_current_recording:
            return False
        place = block.navigation.place()
        if place is None or not place.is_found:
            return False

        request = uuid4().hex
        media = block.media_list
        self._pending_file = (request, media, place.index)
        block.status.show_opening()
        self._file_reader.run(request, _available_item, media, place)
        return True

    def cancel_file_check(self):
        self._pending_file = None

    def _file_checked(self, request, index, error):
        if self._pending_file is None or request != self._pending_file[0]:
            return
        _, media, current_index = self._pending_file
        self.cancel_file_check()

        block = self._block
        if block.is_closing or block.is_stopped:
            return
        if block.media_list is not media:
            block._start_load()
        elif error is not None or index is None:
            block.navigation.play_list_item(None)
        elif index == current_index:
            block._open_checked_video()
        else:
            block.navigation.play_list_item(index, keep_pause=True)

    def update_bar(self):
        media_list = self._block.media_list
        if media_list is not self._list:
            self._list = media_list
            self._read_list(media_list)
        offset = self._offsets.get(self._block.video_params.uri)
        day = None if offset is None else self._midnight.date()
        self._block.overlay.set_archive_day(day, offset, self._marks)
        self.update_motion(self._block.time)

    def _read_list(self, media_list):
        self._camera = None
        self._midnight = None
        self._indexes = ()
        self._recordings = ()
        self._positions = {}
        self._offsets = {}
        self._marks = ()
        if media_list is None:
            return
        archive = archive_list_day(
            (item.uri for item in media_list.items), media_list.archive_day
        )
        if archive is None:
            return

        self._camera, day, indexed = archive
        self._midnight = datetime.combine(day, time.min)
        self._indexes, self._recordings = zip(*indexed, strict=True)
        self._positions = {clip.path: i for i, clip in enumerate(self._recordings)}
        self._offsets = {
            clip.path: int((clip.start - self._midnight).total_seconds()) * 1000
            for clip in self._recordings
        }
        labels = (
            translate("Camera Archive", "Recording"),
            translate("Camera Archive", "Motion"),
        )
        colors = (RECORDING_COLOR.name(), MOTION_COLOR.name())
        intervals = day_intervals(self._recordings, day)
        self._marks = tuple(
            SeekMark(
                start * 1000,
                labels[motion],
                SeekMarkKind.SEGMENT,
                end_ms=end * 1000,
                color=colors[motion],
            )
            for start, end, motion in sorted(intervals, key=lambda span: span[2])
        )

    def warm_neighbors(self):
        block = self._block
        if self._warming or block.is_closing or not block.is_video_initialized:
            return
        index = self._positions.get(block.video_params.uri)
        if index is None:
            return
        neighbors = (
            self._recordings[index + 1].path
            if index + 1 < len(self._recordings)
            else None,
            self._recordings[index - 1].path if index else None,
        )
        if neighbors == self._warmed_neighbors or neighbors == (None, None):
            return
        self._warmed_neighbors = neighbors
        self._warming = True
        self._prefetch.run("archive-prefetch", _warm_neighbors, *neighbors)

    def _warm_finished(self, _what, _result, _error):
        self._warming = False
        self.warm_neighbors()

    def hold_frame_for(self, uri):
        block = self._block
        if uri not in self._positions or block.video_params.uri not in self._positions:
            return
        surface = getattr(block.video_driver, "video_surface", None)
        if isinstance(surface, SoftwareVideoSurface) and surface.has_frame():
            block.video_status.hold_frame(surface.grab(), TRANSITION_FRAME_MS)

    def _clip_bounds(self, index, length=None):
        clip = self._recordings[index]
        if length is None:
            item = self._list.items[self._indexes[index]]
            length = item.duration_ms or int(
                (clip.end - clip.start).total_seconds() * 1000
            )
        offset = self._offsets[clip.path]
        begin = max(0, -offset)
        return begin, max(begin, min(length, DAY_MILLISECONDS - offset))

    def seek_across_boundary(self, shift, aim):
        block = self._block
        params = block.video_params
        current = self._positions.get(params.uri)
        if (
            current is None
            or params.loop_start is not None
            or params.loop_end is not None
        ):
            return False

        target = block.time + shift
        begin, end = self._clip_bounds(current, block.video_driver.length)
        if begin <= target < end or begin == end:
            return False

        index = current
        if target < begin:
            while target < begin and index > 0:
                target -= begin
                index -= 1
                begin, end = self._clip_bounds(index)
                target += end
        else:
            while target >= end and index + 1 < len(self._recordings):
                target -= end
                index += 1
                begin, end = self._clip_bounds(index)
                target += begin

        target = max(begin, min(target, end - 1))
        if index == current:
            block.seek(target, aim=aim)
        else:
            # VLC can stall while opening a clip too close to its last frame.
            target = min(target, max(begin, end - START_BEFORE_EOF_MS))
            block.navigation.play_list_item(
                self._indexes[index], start_position=target, keep_pause=True
            )
        return True

    def _day_elapsed(self, position):
        offset = self._offsets.get(self._block.video_params.uri)
        if offset is None:
            return None
        return min(DAY_MILLISECONDS - 1, max(0, offset + max(0, position)))

    def _motion_targets(self, position):
        elapsed = self._day_elapsed(position)
        if elapsed is None:
            return None, None
        return motion_neighbors(
            self._recordings, self._midnight + timedelta(milliseconds=elapsed)
        )

    def update_motion(self, position, _length=None):
        if self._midnight is None:
            return
        previous, following = self._motion_targets(position)
        self._block.overlay.set_motion_navigation(
            previous is not None, following is not None
        )

    @only_initialized
    def jump_motion(self, forward):
        previous, following = self._motion_targets(self._block.arriving_time)
        index = following if forward else previous
        if index is not None:
            start = max(0, -self._offsets[self._recordings[index].path])
            self._block.navigation.play_list_item(
                self._indexes[index], start_position=start
            )

    @only_initialized
    def jump_day(self, forward):
        if self._pending_day is not None:
            return
        block = self._block
        elapsed = self._day_elapsed(block.arriving_time)
        if elapsed is None:
            return
        self._pending_day = (
            block.video_params.list_id,
            self._camera,
            self._midnight,
            elapsed,
        )
        block.overlay.set_day_navigation_available(False)
        self._day_reader.run(
            "archive-day",
            adjacent_recording_day,
            self._camera,
            self._midnight.date(),
            forward,
        )

    def _day_loaded(self, _what, result, error):
        list_id, camera, midnight_at_request, elapsed = self._pending_day
        self._pending_day = None
        block = self._block
        if block.is_closing:
            return
        block.overlay.set_day_navigation_available(True)
        if (
            block.video_params.list_id != list_id
            or self._camera != camera
            or self._midnight != midnight_at_request
            or block.video_params.is_stopped
        ):
            return
        if error is not None:
            block.info_change.emit(
                translate(
                    "Camera Archive",
                    "Could not read the archive. Check the folder and try again.",
                )
            )
            return
        if result is None:
            block.info_change.emit(
                translate(
                    "Camera Archive", "No recordings on another day in this direction."
                )
            )
            return

        day, recordings = result
        midnight = datetime.combine(day, time.min)
        requested = midnight + timedelta(milliseconds=elapsed)
        index, offset = playback_at(recordings, requested) or playback_at(
            recordings, midnight
        )
        title = block.video_params.title
        end_action = block.video_params.end_action
        media = block._ctx.lists.add(
            MediaList(
                name=f"{title or camera.name} · {day}",
                archive_day=day,
                items=tuple(ListItem(uri=clip.path) for clip in recordings),
            )
        )
        block.navigation.take_list(media.id, index)
        block.video_params.title = title
        block.video_params.end_action = end_action
        if title:
            block.title = title
        block.navigation.play_list_item(index, start_position=offset)

    @only_initialized
    def seek_from_bar(self, fraction):
        block = self._block
        if block.video_params.uri not in self._offsets:
            block.manual_seek("seek_percent", fraction)
            return

        position = min(DAY_MILLISECONDS - 1, max(0, int(fraction * DAY_MILLISECONDS)))
        requested = self._midnight + timedelta(milliseconds=position)
        choice = playback_at(self._recordings, requested)
        if choice is None:
            block.info_change.emit(
                translate("Camera Archive", "No recording at or after this time.")
            )
            return

        index, offset = choice
        if self._recordings[index].path == block.video_params.uri:
            block.seek(min(offset, max(0, block.video_driver.length - 1)))
        else:
            block.navigation.play_list_item(
                self._indexes[index], start_position=offset, keep_pause=True
            )
