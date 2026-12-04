"""Jump across a day and between motion clips without replacing a live feed."""

from shutil import copyfile

from PyQt6.QtCore import QPoint, Qt, QTime
from PyQt6.QtTest import QTest

from gridplayer.dialogs.camera_archive import CameraArchiveDialog


def scenario(d):
    root = (d.out / "cameras").absolute()
    folder = root / "Front" / "2025-12-01" / "001" / "dav"
    folder.mkdir(parents=True)
    names = (
        "08.00.00-08.00.20[R].dav",
        "11.00.00-11.00.20[M].dav",
        "14.30.00-14.30.20[R].dav",
        "20.00.00-20.00.20[M].dav",
    )
    for name in names:
        copyfile(d.media.folder / "a.mp4", folder / name)

    live = d.serve_live(d.media.hls / "v0")
    d.open(live.url)
    live_tile = d.wait_for_cell("live.m3u8")
    d.act(live_tile, "Archive")
    dialog = next(w for w in d.windows() if isinstance(w, CameraArchiveDialog))
    dialog.folder.setText(str(root))
    dialog.folder.returnPressed.emit()
    d.wait_until(lambda: dialog.clips.count() == 4, "archive shows four clips")
    d.check("motion clips are identified", dialog.clips.item(1).text().endswith("[M]"))
    d.shot("day-timeline", dialog)

    # 60% of the day falls in the gap before the 14:30 recording.
    timeline = dialog.timeline
    QTest.mouseClick(
        timeline,
        Qt.MouseButton.LeftButton,
        pos=QPoint(round(timeline.width() * 0.6), timeline.height() // 2),
    )
    tile = d.wait_for_cell(names[2])
    d.check("clicking the gap loaded the next clip in a new tile", len(d.cells) == 2)

    dialog.previous_motion.click()
    d.wait_until(
        lambda: tile.is_playable and tile.video_params.uri.name == names[1],
        "previous motion uses the same tile",
    )
    dialog.next_motion.click()
    d.wait_until(
        lambda: tile.is_playable and tile.video_params.uri.name == names[3],
        "next motion skips the regular clip",
    )
    dialog.time.setTime(QTime(20, 0, 7))
    dialog.play.click()
    d.wait_until(lambda: 7300 <= tile.time < 11_000, "seek inside the current clip")

    dialog.time.setTime(QTime(11, 0, 17))
    dialog.play.click()
    d.wait_until(
        lambda: (
            tile.is_playable
            and tile.video_params.uri.name == names[1]
            and 17_200 <= tile.time < 20_000
        ),
        "picking a different clip starts playback at its requested offset",
    )
    d.wait_until(
        lambda: tile.is_playable and tile.video_params.uri.name == names[2],
        "playback crosses the gap into the following clip",
    )
    d.wait_until(
        lambda: timeline.value() >= 14 * 3600 + 30 * 60,
        "day playhead followed playback",
    )
    d.check("live and archive tile are still present", d.cells == [live_tile, tile])
    d.check("the original live tile remains playable", live_tile.is_playable)
    dialog.close()
