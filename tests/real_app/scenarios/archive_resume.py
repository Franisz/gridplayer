"""Resume a saved position and scrub while paused, even with a slow archive."""

from datetime import date
from pathlib import Path
from shutil import copyfile
from threading import Event, get_ident
from unittest.mock import patch

from PyQt6.QtCore import Qt
from PyQt6.QtTest import QTest

from gridplayer.models.media_list import ListItem, MediaList
from gridplayer.models.playlist import Playlist
from gridplayer.models.video import Video
from gridplayer.params.static import VideoInitialState

SETTINGS = {"playlist/overlay_hide_on_timeout": False}


def scenario(d):
    day = date(2025, 12, 1)
    folder = d.out.absolute() / "Front" / day.isoformat() / "001" / "dav"
    folder.mkdir(parents=True)
    first = folder / "08.00.00-08.00.20[R].dav"
    second = folder / "14.00.00-14.00.20[M].dav"
    for path in (first, second):
        copyfile(d.media.folder / "a.mp4", path)
    media = MediaList(
        items=tuple(ListItem(uri=path) for path in (second, first)), archive_day=day
    )
    preset = d.out / "Playback.gpls"
    video = Video(
        uri=second,
        list_id=media.id,
        list_index=0,
        current_position=7_000,
        playback_state=VideoInitialState.PAUSED,
    )
    saved = Playlist(
        lists=[media],
        videos=[video],
        save_position=True,
        save_state=True,
        archive_latest_on_open=True,
    )
    saved.save(preset)

    ui_thread = get_ident()
    checks_on_ui_thread = []
    check_started, release_check = Event(), Event()
    is_file = Path.is_file

    def check_file(path, *args, **kwargs):
        if path.suffix == ".dav":
            if get_ident() == ui_thread:
                checks_on_ui_thread.append(path.name)
            elif not check_started.is_set():
                check_started.set()
                release_check.wait(timeout=5)
        return is_file(path, *args, **kwargs)

    with patch.object(Path, "is_file", check_file):
        try:
            d.open(preset)
            if not d.wait_until(
                check_started.is_set, "the recording check runs in the background"
            ):
                return
            d.check(
                "the UI remains responsive while the recording check waits",
                not any(tile.is_playable for tile in d.cells),
            )
        finally:
            release_check.set()

        if not d.wait_until(
            lambda: bool(d.cells) and d.cells[0].is_playable, "saved preset loads"
        ):
            return
        d.check(
            "all recording checks during open ran off the UI thread",
            not checks_on_ui_thread,
            checks_on_ui_thread,
        )

    tile = d.cells[0]
    d.check(
        "same-day refresh resumes the saved clip and time while paused",
        tile.video_params.uri == second
        and tile.video_params.list_index == 1
        and 6_500 <= tile.time <= 7_500
        and tile.video_params.is_paused,
    )
    tile.navigation.play_list_item(0, start_position=0, keep_pause=True)
    if not d.wait_until(
        lambda: (
            tile.is_playable
            and tile.video_params.uri == first
            and tile.video_params.is_paused
        ),
        "the morning clip is paused",
    ):
        return
    bar = tile.overlay.progress_bar
    QTest.mouseClick(bar, Qt.MouseButton.LeftButton, pos=bar.rect().center())
    if d.wait_until(
        lambda: tile.is_playable and tile.video_params.uri == second,
        "the day timeline jumps to the afternoon clip",
    ):
        d.check("the timeline jump keeps playback paused", tile.video_params.is_paused)

    missing = folder / "06.00.00-06.00.20[R].dav"
    missing_media = media.model_copy(
        update={"items": (ListItem(uri=missing), *reversed(media.items))}
    )
    missing_video = video.model_copy(update={"uri": missing, "list_index": 0})
    fixed = d.out / "Fixed day.gpls"
    saved.model_copy(
        update={
            "lists": [missing_media],
            "videos": [missing_video],
            "archive_latest_on_open": False,
        },
    ).save(fixed)
    d.open(fixed)
    d.wait_until(
        lambda: (
            bool(d.cells)
            and d.cells[0].is_playable
            and d.cells[0].video_params.uri == first
        ),
        "a missing saved recording falls back to the next available one",
    )
