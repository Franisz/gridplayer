"""Switch days in one tile of a saved two-camera archive."""

from shutil import copyfile

from PyQt6.QtCore import Qt
from PyQt6.QtTest import QTest

from gridplayer.models.media_list import ListItem, MediaList
from gridplayer.models.playlist import Playlist
from gridplayer.models.video import Video
from gridplayer.widgets.archive_timeline import MOTION_COLOR

SETTINGS = {"playlist/overlay_hide_on_timeout": False}


def scenario(d):
    cameras = d.out.absolute() / "cameras"
    front, back = cameras / "Front", cameras / "Back"
    first_day, start_day, last_day = "2025-12-01", "2025-12-03", "2025-12-06"
    for day in ("2025-12-02", "2025-12-04"):
        (front / day).mkdir(parents=True)

    def clip(camera, day, name):
        path = camera / day / "001" / "dav" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        copyfile(d.media.folder / "a.mp4", path)
        return path

    first = clip(front, first_day, "06.00.00-06.00.20[R].dav")
    start = clip(front, start_day, "08.00.00-08.00.20[R].dav")
    last = clip(front, last_day, "08.00.02-08.00.22[M].dav")
    other = clip(back, start_day, "08.00.00-08.00.20[R].dav")
    latest_other = clip(back, last_day, "08.00.05-08.00.25[R].dav")
    lists = [MediaList(items=(ListItem(uri=path),)) for path in (start, other)]
    videos = [
        Video(
            uri=path,
            title=camera.name,
            list_id=media.id,
            list_index=0,
            current_position=6_000,
        )
        for path, camera, media in zip(
            (start, other), (front, back), lists, strict=True
        )
    ]
    preset = d.out / "Playback.gpls"
    saved = Playlist(lists=lists, videos=videos, save_position=True)
    saved.save(preset)
    d.open(preset)
    d.player.resize(1300, 620)
    if not d.wait_until(
        lambda: (
            len(d.cells) == 2
            and all(tile.is_playable and tile.time >= 6_000 for tile in d.cells)
        ),
        "both cameras play the saved day",
    ):
        return

    tile, other_tile = d.cells
    d.shot("day-buttons")
    d.check(
        "both day buttons and the current date are visible",
        (
            tile.overlay.previous_day_button.isVisible()
            and tile.overlay.next_day_button.isVisible()
            and tile.overlay.archive_day_label.text == start_day
        ),
    )

    def click(button, uri):
        QTest.mouseClick(button, Qt.MouseButton.LeftButton, pos=button.rect().center())
        return d.wait_until(
            lambda: tile.is_playable and tile.video_params.uri == uri,
            f"the day button loads {uri.parts[-4]}",
        )

    if not click(tile.overlay.next_day_button, last):
        return
    d.wait_until(
        lambda: 4_000 <= tile.time < 8_000, "Next Day preserves the time of day"
    )
    d.check(
        "the new day label and motion marks are displayed",
        (
            tile.overlay.archive_day_label.text == last_day
            and any(
                mark.color == MOTION_COLOR.name()
                for mark in tile.overlay.progress_bar.marks
            )
        ),
    )
    if not click(tile.overlay.previous_day_button, start):
        return
    if not click(tile.overlay.previous_day_button, first):
        return
    d.check(
        "a day ending before the requested time starts at its first clip",
        tile.time < 4_000,
    )
    d.check(
        "the other camera stays on its original day",
        other_tile.video_params.uri == other,
    )

    d.act(tile, "Close Playlist")
    latest = d.out / "Latest.gpls"
    saved.model_copy(update={"archive_latest_on_open": True}).save(latest)
    d.open(latest)
    if not d.wait_until(
        lambda: (
            len(d.cells) == 2
            and all(
                cell.is_playable and cell.overlay.archive_day_label.text == last_day
                for cell in d.cells
            )
        ),
        "opening a latest-day preset refreshes both saved cameras",
    ):
        return
    tile, other_tile = d.cells
    d.check(
        "both latest clips are from the same date",
        (tile.video_params.uri == last and other_tile.video_params.uri == latest_other),
    )
    d.wait_until(
        lambda: abs((tile.time + 2000) - (other_tile.time + 5000)) <= 1000,
        "both recordings start at the shared time of day",
    )
    d.check(
        "day navigation still works after a refresh",
        tile.overlay.previous_day_button.isVisible(),
    )
