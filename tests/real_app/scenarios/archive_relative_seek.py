"""Keyboard and wheel seeks across a camera's recording boundaries."""

from shutil import copyfile

from PyQt6.QtCore import QPoint, QPointF, Qt
from PyQt6.QtGui import QWheelEvent
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication

from gridplayer.models.media_list import ListItem, MediaList
from gridplayer.models.playlist import Playlist
from gridplayer.models.video import Video
from gridplayer.params.static import VideoInitialState


def scenario(d):
    folder = d.out.absolute() / "Front" / "2025-12-01" / "001" / "dav"
    folder.mkdir(parents=True)
    first, second = (
        folder / "08.00.00-08.00.20[R].dav",
        folder / "08.01.00-08.01.20[M].dav",
    )
    for path in (first, second):
        copyfile(d.media.folder / "a.mp4", path)
    media = MediaList(items=tuple(ListItem(uri=path) for path in (first, second)))
    preset = d.out / "Playback.gpls"
    Playlist(
        lists=[media],
        videos=[
            Video(
                uri=second,
                list_id=media.id,
                list_index=1,
                current_position=2_000,
                playback_state=VideoInitialState.PAUSED,
            )
        ],
        save_position=True,
        save_state=True,
    ).save(preset)
    d.open(preset)
    tile = d.wait_for_cell(second.name)
    d.ctx.active_block = tile

    QTest.keyClick(d.player, Qt.Key.Key_Left, Qt.KeyboardModifier.ControlModifier)
    d.check(
        "the last frame covers the loading screen during the clip change",
        tile.video_status.isVisible() and not tile.video_status._held_frame.isNull(),
    )
    d.shot("switching-clips")
    if not d.wait_until(
        lambda: (
            tile.is_playable and tile.video_params.uri == first and tile.time > 16_000
        ),
        "backwards seek carries into the previous clip across a recording gap",
        timeout=5,
    ):
        d.note("after backwards seek", tile)
        return
    d.check(
        "the old frame is released as soon as the new clip is shown",
        tile.video_status.isHidden() and tile.video_status._held_frame.isNull(),
    )
    d.check(
        "crossing into another clip keeps playback paused", tile.video_params.is_paused
    )

    QTest.keyClick(d.player, Qt.Key.Key_Right, Qt.KeyboardModifier.ControlModifier)
    if not d.wait_until(
        lambda: (
            tile.is_playable
            and tile.video_params.uri == second
            and 0 < tile.time < 4_000
        ),
        "forwards seek carries into the next clip",
        timeout=5,
    ):
        return

    tile.seek(100)
    d.wait_until(lambda: tile.time < 200, "the playhead is near the start of the clip")
    pos = tile.rect().center()
    event = QWheelEvent(
        QPointF(pos),
        QPointF(tile.mapToGlobal(pos)),
        QPoint(),
        QPoint(0, 120),
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
        Qt.ScrollPhase.NoScrollPhase,
        False,
    )
    QApplication.sendEvent(tile, event)
    if not d.wait_until(
        lambda: (
            tile.is_playable and tile.video_params.uri == first and tile.time >= 18_500
        ),
        "scrolling backwards crosses the clip boundary too",
        timeout=5,
    ):
        d.note("after wheel seek", tile)
        return

    tile.seek(100)
    QTest.keyClick(d.player, Qt.Key.Key_Left)
    d.check(
        "seeking before the first clip stays at the start of the archive",
        tile.video_params.uri == first and tile.time == 0,
    )

    tile.seek(19_900)
    QTest.keyClick(d.player, Qt.Key.Key_Right)
    d.wait_until(
        lambda: (
            tile.is_playable and tile.video_params.uri == second and tile.time < 1_000
        ),
        "the right arrow crosses the boundary from the end of the clip",
        timeout=5,
    )
