from contextlib import suppress
from datetime import UTC, date, datetime, time, timedelta
from os import SEEK_END
from uuid import uuid4

from PyQt6.QtCore import QTimer

from gridplayer.models.media_list import MediaList
from gridplayer.models.seek_mark import SeekMark, SeekMarkKind
from gridplayer.params.static import VideoEndAction, VideoInitialState
from gridplayer.utils.active_dav import ActiveDav
from gridplayer.utils.camera_archive import (
    DAY_MILLISECONDS,
    adjacent_recording_day,
    archive_items,
    archive_list_day,
    day_intervals,
    finalized_recording,
    latest_recording_day,
    motion_neighbors,
    playback_at,
    recordings_for_day,
)
from gridplayer.utils.list_navigator import is_item_there, list_neighbour
from gridplayer.utils.off_thread import OffThread
from gridplayer.utils.qt import translate
from gridplayer.widgets.archive_timeline import MOTION_COLOR, RECORDING_COLOR
from gridplayer.widgets.video_block_guards import VideoBlockPart, only_initialized

PREFETCH_BYTES = 1024 * 1024
PREFETCH_TAIL_BYTES = 2 * PREFETCH_BYTES
START_BEFORE_EOF_MS = 1_000
TAIL_REFRESH_MS = 3_000
TAIL_END_MARGIN_MS = 350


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


def _available_item(media_list, place, clip):
    if clip.is_active:
        try:
            return place.index, ActiveDav(clip.path, clip.start), None
        except OSError:
            if finished := finalized_recording(clip):
                return place.index, None, finished
            raise
    if is_item_there(media_list.items[place.index]):
        return place.index, None, None
    return list_neighbour(media_list, place, 1)[0], None, None


def _read_archive_tail(camera, day):
    days = {day: camera / day.isoformat()}
    if day > date.min:
        prior = day - timedelta(days=1)
        days[prior] = camera / prior.isoformat()
    return recordings_for_day(
        {key: path for key, path in days.items() if path.is_dir()}, day
    )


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
        self._snapshot = None
        self._tail_reader = OffThread(block)
        self._tail_reader.done.connect(self._tail_loaded)
        self._pending_tail = None
        self._tail_timer = QTimer(block)
        self._tail_timer.setInterval(TAIL_REFRESH_MS)
        self._tail_timer.timeout.connect(self._resume_tail)
        self._tail_timer.timeout.connect(self._refresh_tail)
        self._waiting_at_tail = None
        # A finalized file may reach its end before the next DAV has readable frames.
        self._tail_continuation = None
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
        clip = self._recordings[self._positions[block.video_params.uri]]
        self._file_reader.run(request, _available_item, media, place, clip)
        return True

    def cancel_file_check(self):
        self._pending_file = None
        self._waiting_at_tail = None
        params = self._block.video_params
        if params is None or params.uri != self._tail_continuation:
            self._tail_continuation = None
        if self._snapshot is not None:
            self._snapshot.close()
            self._snapshot = None

    def _file_checked(self, request, result, _error):
        index, snapshot, finished = result if result is not None else (None, None, None)
        if self._pending_file is None or request != self._pending_file[0]:
            if snapshot is not None:
                snapshot.close()
            return
        _, media, current_index = self._pending_file
        self._pending_file = None

        block = self._block
        if block.is_closing or block.is_stopped:
            if snapshot is not None:
                snapshot.close()
            return
        if block.media_list is not media and (
            index != current_index
            or media.items[current_index].uri != block.video_params.uri
            or not self.is_current_recording
        ):
            if snapshot is not None:
                snapshot.close()
            block._start_load()
        elif index is None:
            block.navigation.play_list_item(None)
        elif finished is not None:
            recordings = [
                finished if clip.path == block.video_params.uri else clip
                for clip in self._recordings
            ]
            media = block.media_list
            block._ctx.lists.put_archive_refresh(
                media.model_copy(
                    update={"items": archive_items(recordings, media.items)}
                )
            )
            block._start_load()
        elif index == current_index:
            self._snapshot = snapshot
            if snapshot is None:
                block._open_checked_video()
            else:
                try:
                    url = snapshot.url()
                except OSError:
                    block.navigation.play_list_item(None)
                    return
                block.video_params.current_position = min(
                    block.time, max(0, snapshot.duration_ms - START_BEFORE_EOF_MS)
                )
                block._open_checked_video(url)
        else:
            block.navigation.play_list_item(index, keep_pause=True)

    def _refresh_tail(self):
        block = self._block
        if self._pending_tail or self._camera is None or block.is_closing:
            return
        day = self._midnight.date()
        self._pending_tail = (self._list.id, self._camera, day)
        self._tail_reader.run("archive-tail", _read_archive_tail, self._camera, day)

    def _tail_loaded(self, _what, recordings, error):
        pending, self._pending_tail = self._pending_tail, None
        block = self._block
        media = block.media_list
        if (
            block.is_closing
            or media is None
            or self._midnight is None
            or pending != (media.id, self._camera, self._midnight.date())
        ):
            return

        if error is None and recordings:
            finished = {clip.segment for clip in recordings if not clip.is_active}
            clips = {clip.path: clip for clip in recordings}
            for clip in self._recordings:
                if clip.is_active and clip.segment in finished:
                    continue
                known = clips.get(clip.path)
                if known is None or (clip.is_active and clip.end > known.end):
                    clips[clip.path] = clip
            items = archive_items(
                sorted(clips.values(), key=lambda clip: (clip.start, clip.path)),
                media.items,
            )
            if items != media.items:
                block._ctx.lists.put_archive_refresh(
                    media.model_copy(update={"items": items})
                )

        if self._waiting_at_tail is not None:
            self._resume_tail()

    def wait_at_tail(self, position=None):
        block = self._block
        params = block.video_params
        if (
            params.end_action != VideoEndAction.NEXT_FILE
            or params.loop_start is not None
            or params.loop_end is not None
        ):
            return False
        current = self._positions.get(params.uri)
        if current is None or (
            self._snapshot is None
            and (
                params.uri != self._tail_continuation
                or current + 1 < len(self._recordings)
            )
            and self._waiting_at_tail is None
        ):
            return False
        if position is not None and (
            params.is_paused
            or position < block.video_driver.length - TAIL_END_MARGIN_MS
        ):
            return False
        if self._waiting_at_tail is None:
            self._waiting_at_tail = (
                block.video_driver.length if position is None else position
            )
            block.set_pause(True)
            QTimer.singleShot(0, self._tail_timer.timeout)
        return True

    def _resume_tail(self):
        block = self._block
        position = self._waiting_at_tail
        if position is None or not block.is_video_initialized or block.is_closing:
            return
        current = self._positions.get(block.video_params.uri)
        if current is None:
            return
        clip = self._recordings[current]
        if (
            self._snapshot is not None
            and not clip.is_active
            and position < clip.duration_ms
        ):
            self._tail_continuation = clip.path
            self._reload_at(
                min(position, max(0, clip.duration_ms - START_BEFORE_EOF_MS)),
                keep_pause=False,
            )
        elif (
            clip.is_active
            and self._snapshot is not None
            and clip.duration_ms >= self._snapshot.duration_ms + 2_000
        ):
            self._reload_at(position, keep_pause=False)
        elif not clip.is_active and current + 1 < len(self._recordings):
            if self._snapshot is None and position < block.video_driver.length:
                if block.video_params.is_paused:
                    self._waiting_at_tail = None
                    block.set_pause(False)
                return
            following = self._recordings[current + 1]
            remaining = clip.end - following.start
            offset = max(0, int(remaining / timedelta(milliseconds=1)))
            block.navigation.play_list_item(
                self._indexes[current + 1],
                start_position=min(
                    offset, max(0, following.duration_ms - START_BEFORE_EOF_MS)
                ),
            )

    def _reload_at(self, position, *, keep_pause):
        block = self._block
        block.video_params.current_position = position
        if not keep_pause:
            block.video_params.playback_state = VideoInitialState.PLAYING
        block.set_video(block.video_params)

    def seek_past_snapshot(self, position, *, keep_pause):
        if (
            self._snapshot is None
            or position < self._snapshot.duration_ms - TAIL_END_MARGIN_MS
        ):
            return False
        self._reload_at(position, keep_pause=keep_pause)
        return True

    def update_bar(self):
        media_list = self._block.media_list
        if media_list is not self._list:
            self._list = media_list
            self._read_list(media_list)
            if self._midnight is None or (
                self._midnight.date() != datetime.now(UTC).astimezone().date()
                and self._snapshot is None
                and self._tail_continuation is None
                and not any(clip.is_active for clip in self._recordings)
            ):
                self._tail_timer.stop()
            elif not self._tail_timer.isActive():
                self._tail_timer.start()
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
        archive = archive_list_day(media_list.items, media_list.archive_day)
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
        neighbors = tuple(
            path if path is not None and path.suffix.lower() == ".dav" else None
            for path in neighbors
        )
        if neighbors == self._warmed_neighbors or neighbors == (None, None):
            return
        self._warmed_neighbors = neighbors
        self._warming = True
        self._prefetch.run("archive-prefetch", _warm_neighbors, *neighbors)

    def _warm_finished(self, _what, _result, _error):
        self._warming = False
        self.warm_neighbors()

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

    @only_initialized
    def jump_latest(self):
        if self._midnight is None or self._pending_day is not None:
            return
        block = self._block
        self._pending_day = (
            block.video_params.list_id,
            self._camera,
            self._midnight,
            None,
        )
        block.overlay.set_day_navigation_available(False)
        self._day_reader.run("archive-latest", latest_recording_day, self._camera)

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
            message = (
                translate("Camera Archive", "No recordings found.")
                if elapsed is None
                else translate(
                    "Camera Archive", "No recordings on another day in this direction."
                )
            )
            block.info_change.emit(message)
            return

        day, recordings = result
        midnight = datetime.combine(day, time.min)
        latest = elapsed is None
        if latest:
            index = max(
                range(len(recordings)), key=lambda index: (recordings[index].end, index)
            )
            clip = recordings[index]
            floor = max(0, int((midnight - clip.start) / timedelta(milliseconds=1)))
            offset = max(floor, clip.duration_ms - START_BEFORE_EOF_MS)
            self._waiting_at_tail = None
            self._tail_continuation = None if clip.is_active else clip.path
            media = block.media_list
            old_day = midnight_at_request.date()
            if day == old_day or not any(
                other is not block and other.media_list is media
                for other in block._ctx.video_blocks
            ):
                items = archive_items(recordings, media.items)
                if day == old_day:
                    refreshed = {item.key: item for item in items}
                    items = tuple(
                        refreshed.pop(item.key, item) for item in media.items
                    ) + tuple(refreshed.values())
                    index = next(
                        i for i, item in enumerate(items) if item.uri == clip.path
                    )
                if items != media.items or day != media.archive_day:
                    name = media.name
                    suffix = f" · {old_day}"
                    if name.endswith(suffix):
                        name = f"{name.removesuffix(suffix)} · {day}"
                    block._ctx.lists.put_archive_refresh(
                        media.model_copy(
                            update={"items": items, "archive_day": day, "name": name}
                        )
                    )
                if clip.path == block.video_params.uri:
                    block.loop.reset()
                    if self.seek_past_snapshot(offset, keep_pause=False):
                        return
                block.navigation.play_list_item(index, start_position=offset)
                return
        else:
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
                items=archive_items(recordings),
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
            self._refresh_tail()
            block.info_change.emit(
                translate("Camera Archive", "No recording at or after this time.")
            )
            return

        index, offset = choice
        self._waiting_at_tail = None
        if self._recordings[index].path == block.video_params.uri:
            if not self.seek_past_snapshot(offset, keep_pause=True):
                block.seek(min(offset, max(0, block.video_driver.length - 1)))
        else:
            block.navigation.play_list_item(
                self._indexes[index], start_position=offset, keep_pause=True
            )
