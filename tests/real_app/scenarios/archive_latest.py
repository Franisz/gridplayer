"""Refresh a saved camera preset and jump to the end of its newest footage."""

from shutil import copyfile

from PyQt6.QtCore import Qt
from PyQt6.QtTest import QTest

from gridplayer.models.media_list import ListItem, MediaList
from gridplayer.models.playlist import Playlist
from gridplayer.models.video import Video
from gridplayer.params.static import VideoInitialState

SETTINGS = {"playlist/overlay_show": "always"}


def scenario(d):
    root = d.out.absolute() / "Camera"

    def clip(day, name):
        path = root / day / "001" / "dav" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        copyfile(d.media.clips[0], path)
        return path

    original = clip("2025-12-01", "08.00.00-08.00.20[R].dav")
    current = clip("2025-12-02", "09.00.00-09.00.20[R].dav")
    media = MediaList(items=(ListItem(uri=original),))
    live = d.serve_live(d.media.hls / "v0")
    path = d.out.absolute() / "Playback.gpls"
    Playlist(
        videos=[
            Video(uri=live.url),
            Video(
                uri=original,
                list_id=media.id,
                list_index=0,
                playback_state=VideoInitialState.PAUSED,
            ),
        ],
        lists=[media],
        archive_latest_on_open=True,
        save_position=True,
        save_state=True,
    ).save(path)
    saved = path.read_bytes()
    d.open(path)
    tile = d.wait_for_cell(current.name)
    if tile is None:
        return
    if not d.wait_until(
        lambda: len(d.cells) == 2 and all(cell.is_playable for cell in d.cells),
        "the live preview and archive tile both finish opening",
    ):
        return
    manager = d.player._managers_inst["playlist"]
    d.check(
        "opening the newer archive keeps the preset clean",
        not manager._is_playlist_changed(),
    )

    def click_latest(destination):
        tile.set_pause(True)
        if not d.wait_until(
            lambda: tile.video_params.is_paused,
            "the tile is paused before pressing Latest",
        ):
            return False
        button = tile.overlay.latest_archive_button
        if not d.check("Latest is visible on the camera overlay", button.isVisible()):
            return False
        QTest.mouseClick(button, Qt.MouseButton.LeftButton, pos=button.rect().center())
        return d.wait_until(
            lambda: (
                tile.is_playable
                and tile.video_params.uri == destination
                and not tile.video_params.is_paused
                and 18_000 <= tile.time < 20_000
            ),
            "Latest starts playing near the end of the newest recording",
            timeout=6,
        )

    later = clip("2025-12-02", "09.01.00-09.01.20[R].dav")
    if not click_latest(later):
        return
    current.rename(current.with_suffix(".offline"))
    if not click_latest(later):
        return
    d.check(
        "a same-day jump keeps a recording missed by the scan on the list",
        any(item.uri == current for item in tile.media_list.items),
    )
    d.check(
        "discovering and seeking within the same day keeps the preset clean",
        not manager._is_playlist_changed(),
    )
    d.check("the preset on disk was not rewritten", path.read_bytes() == saved)

    next_day = clip("2025-12-03", "10.00.00-10.00.20[R].dav")
    if click_latest(next_day):
        d.check(
            "the timeline switches to the newest day",
            tile.overlay.archive_day_label.text == "2025-12-03",
        )
        d.check(
            "jumping to a new day keeps the preset clean",
            not manager._is_playlist_changed(),
        )
        tile.video_params.title = "My edited camera"
        d.check(
            "an explicit camera edit still marks the preset as modified",
            manager._is_playlist_changed(),
        )
        if manager.cmd_save_playlist():
            saved_video = Playlist.parse(path.read_text(encoding="utf-8")).videos[1]
            d.check(
                "explicit save writes the current clip, title and playback position",
                saved_video.uri == next_day
                and saved_video.title == "My edited camera"
                and 18_000 <= saved_video.current_position < 20_000,
            )
        else:
            d.check("the preset can still be saved explicitly", False)
        d.shot("latest-camera-playback")
