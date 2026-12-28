"""Seek on the camera timeline while file data is still being written."""

import subprocess
from datetime import UTC, datetime, time, timedelta
from shutil import copyfile
from struct import pack

from PyQt6.QtCore import Qt
from PyQt6.QtTest import QTest

from gridplayer.models.media_list import ListItem, MediaList
from gridplayer.models.playlist import Playlist
from gridplayer.models.video import Video
from gridplayer.params.static import VideoEndAction
from gridplayer.utils.camera_archive import (
    DAY_SECONDS,
    archive_items,
    recordings_for_day,
)

SETTINGS = {"playlist/overlay_show": "always"}
FPS = 5


def _dhav_frames(source, start):
    video = subprocess.check_output(
        [
            "ffmpeg",
            "-nostdin",
            "-loglevel",
            "error",
            "-i",
            str(source),
            "-an",
            "-vf",
            f"fps={FPS},scale=160:96",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-preset",
            "ultrafast",
            "-g",
            str(FPS),
            "-x264-params",
            "aud=1",
            "-f",
            "h264",
            "pipe:1",
        ]
    )
    delimiter = b"\x00\x00\x00\x01\x09"
    extra = bytes((0x80, 0, 20, 12, 0x81, 0, 0x08, FPS))
    for frame, payload in enumerate(video.split(delimiter)[1:]):
        keyframe = frame % FPS == 0
        at = start + timedelta(seconds=frame // FPS)
        stamp = (
            ((at.year - 2000) << 26)
            | (at.month << 22)
            | (at.day << 17)
            | (at.hour << 12)
            | (at.minute << 6)
            | at.second
        )
        length = 32 + len(extra) + len(delimiter) + len(payload)
        yield (
            pack(
                "<4sB3xIIIHBB",
                b"DHAV",
                0xFD if keyframe else 0xFC,
                frame,
                length,
                stamp,
                frame * 1000 // FPS,
                len(extra),
                0,
            )
            + extra
            + delimiter
            + payload
            + pack("<4sI", b"dhav", length)
        )


def scenario(d):
    now = datetime.now(UTC).astimezone().replace(tzinfo=None, microsecond=0)
    start = now - timedelta(seconds=42)
    if start.date() != now.date():
        start = datetime.combine(now.date(), time.min) - timedelta(seconds=42)
    day = start.date()
    folder = d.out.absolute() / "cameras" / "Front" / day.isoformat() / "001" / "dav"
    folder.mkdir(parents=True)
    prior = start - timedelta(seconds=20)
    if prior.date() != day:
        prior_folder = folder.parents[2] / prior.date().isoformat() / "001" / "dav"
        prior_folder.mkdir(parents=True)
    else:
        prior_folder = folder
    before = prior_folder / f"{prior:%H.%M.%S}-{start:%H.%M.%S}[R].dav"
    active = folder / f"{start:%H.%M.%S}-{start:%H.%M.%S}[R].dav_"
    end = start + timedelta(seconds=16)
    finalized = folder / f"{start:%H.%M.%S}-{end:%H.%M.%S}[R].dav"
    next_folder = (
        folder
        if end.date() == day
        else folder.parents[2] / end.date().isoformat() / "001" / "dav"
    )
    next_folder.mkdir(parents=True, exist_ok=True)
    following = next_folder / f"{end:%H.%M.%S}-{end:%H.%M.%S}[R].dav_"
    copyfile(d.media.clips[0], before)
    frames = list(_dhav_frames(d.media.clips[0], start))
    active.write_bytes(b"".join(frames[: 10 * FPS]))

    items = (ListItem(uri=before),)
    if day != now.date():
        items = archive_items(recordings_for_day({day: folder.parents[1]}, day))
    media = MediaList(archive_day=day, items=items)
    preset = d.out / "Playback.gpls"
    Playlist(
        lists=[media],
        videos=[
            Video(
                uri=before,
                list_id=media.id,
                list_index=0,
                end_action=VideoEndAction.NEXT_FILE,
            )
        ],
    ).save(preset)
    d.open(preset)
    tile = d.wait_for_cell(before.name)
    if tile is None:
        return
    tile.set_pause(True)
    if not d.wait_until(
        lambda: (
            tile.video_params.is_paused
            and any(item.uri == active for item in tile.media_list.items)
        ),
        "the playback timeline discovers the unfinished recording",
    ):
        return

    def seek(seconds):
        midnight = datetime.combine(day, time.min)
        elapsed = (start - midnight).total_seconds() + seconds
        tile.overlay.set_vid_pos.emit(elapsed / DAY_SECONDS)

    seek(4)
    if not d.wait_until(
        lambda: (
            tile.is_playable
            and tile.video_params.uri == active
            and 3_250 <= tile.time <= 4_750
        ),
        "seek four seconds into the unfinished file while paused",
    ):
        return

    with active.open("ab") as recording:
        recording.write(b"".join(frames[10 * FPS : 13 * FPS]))
    if not d.wait_until(
        lambda: tile.list_item.duration_ms >= 12_000,
        "the timeline extends as the camera appends data",
    ):
        return
    tile.loop.set_end_time(7_000)
    latest = tile.overlay.latest_archive_button
    QTest.mouseClick(latest, Qt.MouseButton.LeftButton, pos=latest.rect().center())
    if not d.wait_until(
        lambda: (
            tile.is_playable
            and tile.video_params.uri == active
            and not tile.video_params.is_paused
            and 10_400 <= tile.time <= 11_600
        ),
        "Latest starts playing the freshly appended footage",
    ):
        return
    d.check(
        "Latest clears the old loop when reopening the growing clip",
        tile.video_params.loop_end is None,
    )
    tile.set_pause(True)
    if not d.wait_until(
        lambda: tile.video_params.is_paused, "pause after Latest starts playback"
    ):
        return
    seek(10)
    if not d.wait_until(
        lambda: (
            tile.is_playable
            and tile.video_params.is_paused
            and 9_250 <= tile.time <= 10_750
        ),
        "the same tile can seek into the newly written footage",
    ):
        return

    # Rename while the player still holds the old file open, as the camera does.
    with active.open("ab") as recording:
        recording.write(b"".join(frames[13 * FPS : 16 * FPS]))
    active.rename(finalized)
    if not d.wait_until(
        lambda: tile.is_playable and tile.video_params.uri == finalized,
        "the camera can finalize the file during playback",
    ):
        return
    d.check("finalizing preserves the paused position", 9_250 <= tile.time <= 10_750)
    old_driver = tile.video_driver
    tile.set_pause(False)
    if not d.wait_until(
        lambda: (
            tile.video_driver is not old_driver
            and tile.is_playable
            and tile.video_params.uri == finalized
            and 11_250 <= tile.time <= 14_500
        ),
        "playback continues into the finalized tail without starting over",
    ):
        return
    if not d.wait_until(
        lambda: (
            tile.is_playable and tile.video_params.is_paused and tile.time >= 14_500
        ),
        "the tile holds at the end of the finalized clip while the next file is unavailable",
    ):
        return
    following.write_bytes(b"".join(_dhav_frames(d.media.clips[1], end)))
    d.wait_until(
        lambda: (
            tile.is_playable
            and tile.video_params.uri == following
            and 100 <= tile.time <= 3_000
        ),
        "playback advances into the next growing file in the same tile",
    )
    d.check(
        "the finalized file replaced its unfinished name",
        all(item.uri != active for item in tile.media_list.items),
    )
