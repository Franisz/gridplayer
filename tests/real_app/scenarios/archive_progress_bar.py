"""A saved two-camera day uses the seek bars in the playback tiles."""

from shutil import copyfile

from PyQt6.QtCore import QPoint, Qt
from PyQt6.QtTest import QTest

from gridplayer.models.media_list import ListItem, MediaList
from gridplayer.models.playlist import Playlist
from gridplayer.models.video import Video
from gridplayer.params.static import VideoEndAction
from gridplayer.utils.camera_archive import DAY_SECONDS
from gridplayer.widgets.archive_timeline import MOTION_COLOR

SETTINGS = {"playlist/overlay_hide_on_timeout": False}


def scenario(d):
    root = d.out.absolute() / "cameras"
    videos, lists = [], []
    names = (
        "08.00.00-08.00.20[R].dav",
        "14.00.00-14.00.20[M].dav",
        "16.00.00-16.00.20[R].dav",
        "20.00.00-20.00.20[M].dav",
    )
    for camera in ("Front", "Back"):
        folder = root / camera / "2025-12-01" / "001" / "dav"
        folder.mkdir(parents=True)
        for name in names:
            copyfile(d.media.folder / "a.mp4", folder / name)
        media = MediaList(items=tuple(ListItem(uri=folder / name) for name in names))
        lists.append(media)
        videos.append(
            Video(
                uri=folder / names[0],
                list_id=media.id,
                list_index=0,
                end_action=VideoEndAction.NEXT_FILE,
            )
        )
    path = d.out / "Playback.gpls"
    Playlist(videos=videos, lists=lists, archive_folder=str(root)).save(path)
    d.open(path)
    if not d.wait_until(
        lambda: len(d.cells) == 2 and all(tile.is_playable for tile in d.cells),
        "both cameras play the preset",
    ):
        return

    front, back = d.cells
    bar = front.overlay.progress_bar
    d.shot("playback-bars")
    if not d.check(
        "both players have a 24-hour seek bar",
        all(tile.overlay.progress_bar.length == DAY_SECONDS * 1000 for tile in d.cells),
    ):
        return

    image = bar.grab().toImage()
    d.check(
        "motion is painted on the same bar",
        any(
            image.pixelColor(x, image.height() // 2).rgb() == MOTION_COLOR.rgb()
            for x in range(image.width())
        ),
    )
    QTest.mouseClick(
        bar, Qt.MouseButton.LeftButton, pos=QPoint(bar.width() // 2, bar.height() // 2)
    )
    d.wait_until(
        lambda: front.is_playable and front.video_params.uri.name == names[1],
        "a click in the noon gap plays the next clip in the same tile",
    )
    d.check(
        "the other camera stays on its clip", back.video_params.uri.name == names[0]
    )
    d.wait_until(
        lambda: 14 / 24 <= bar.position < 15 / 24,
        "the playhead follows the new clip's time of day",
    )
    previous = front.overlay.previous_motion_button
    following = front.overlay.next_motion_button
    d.check(
        "motion buttons are shown, with Previous unavailable on the first motion clip",
        previous.isVisible()
        and following.isVisible()
        and not previous.is_available
        and following.is_available,
    )
    QTest.mouseClick(
        following, Qt.MouseButton.LeftButton, pos=following.rect().center()
    )
    d.wait_until(
        lambda: front.is_playable and front.video_params.uri.name == names[3],
        "Next Motion skips the regular recording",
    )
    d.check("Next is unavailable at the last motion clip", not following.is_available)
    QTest.mouseClick(previous, Qt.MouseButton.LeftButton, pos=previous.rect().center())
    d.wait_until(
        lambda: front.is_playable and front.video_params.uri.name == names[1],
        "Previous Motion skips the regular recording",
    )
    d.check(
        "motion buttons only seek their own camera",
        back.video_params.uri.name == names[0],
    )
    front.navigation.leave_list()
    d.check(
        "after leaving the archive the bar shows the file duration", bar.length < 60_000
    )
    d.check(
        "motion buttons are hidden outside the archive",
        previous.isHidden() and following.isHidden(),
    )
