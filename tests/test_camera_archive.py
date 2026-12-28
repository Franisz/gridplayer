from datetime import date, datetime, time
from os import SEEK_END
from struct import pack
from unittest.mock import call

from gridplayer.models.media_list import ListItem, MediaList
from gridplayer.models.playlist import Playlist
from gridplayer.models.video import Video
from gridplayer.playlist_settings import (
    overrides_from_playlist,
    playlist_kwargs_from_overrides,
)
from gridplayer.utils.archive_playlist import open_latest_archive_day
from gridplayer.utils.camera_archive import (
    adjacent_recording_day,
    archive_dates,
    archive_items,
    archive_list_day,
    day_intervals,
    motion_neighbors,
    playback_at,
    recordings_for_day,
)
from gridplayer.widgets.video_block_archive import (
    PREFETCH_BYTES,
    PREFETCH_TAIL_BYTES,
    _warm_neighbors,
)


def test_dahua_archive_uses_camera_dates_and_recording_times(tmp_path):
    paths = [
        "Front/2025-12-01/001/dav/23/23.57.00-00.03.00[M].dav",
        "Front/2025-12-02/001/dav/00/00.05.00-00.08.00[m].DAV",
        "Front/2025-12-02/001/dav/00/00.09.00-00.12.00[R].dav",
        "Front/2025-12-02/001/dav/00/00.05.00-00.08.00[R].idx",
        "Front/2025-12-02/001/dav/00/25.00.00-25.05.00[R].dav",
        "Front/2025-12-02/001/dav/00/00.15.00-00.15.00[R].dav",
        "Front/2025-12-02/001/JPG/00/00.15.00-00.17.00.dav",
        "Back/2025-12-02/001/dav/00/00.00.00-00.08.00[R].dav",
        "Front/unknown/00.00.00-00.05.00.dav",
    ]
    for name in paths:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()

    cameras = archive_dates(tmp_path)
    day = date(2025, 12, 2)
    assert set(cameras) == {"Front", "Back"}
    assert sorted(cameras["Front"]) == [date(2025, 12, 1), day]

    recordings = recordings_for_day(cameras["Front"], day)
    assert [clip.path for clip in recordings] == [tmp_path / name for name in paths[:3]]
    assert playback_at(recordings, datetime.combine(day, time(0, 1))) == (0, 240_000)
    assert playback_at(recordings, datetime.combine(day, time(0, 4))) == (1, 0)
    assert playback_at(recordings, datetime.combine(day, time(0, 5, 38))) == (1, 38_000)
    assert playback_at(recordings, datetime.combine(day, time(0, 12))) is None
    assert day_intervals(recordings, day) == [
        (0, 180, True),
        (300, 480, True),
        (540, 720, False),
    ]
    assert motion_neighbors(recordings, datetime.combine(day, time(0, 1))) == (None, 1)
    assert motion_neighbors(recordings, datetime.combine(day, time(0, 4))) == (0, 1)
    assert motion_neighbors(recordings, datetime.combine(day, time(0, 6))) == (0, None)
    assert motion_neighbors(recordings, datetime.combine(day, time(0, 8))) == (1, None)


def test_archive_folder_round_trips_in_a_playlist():
    settings = {"playlist/archive_folder": r"\\NAS\share\cameras"}
    playlist = Playlist(videos=[], **playlist_kwargs_from_overrides(settings))

    assert overrides_from_playlist(Playlist.parse(playlist.dumps())) == settings


def test_active_recording_uses_complete_frames_and_keeps_its_place_at_rollover(
    tmp_path,
):
    day = date(2025, 12, 2)
    folder = tmp_path / "Front" / day.isoformat() / "dav"
    folder.mkdir(parents=True)
    active = folder / "08.00.00-08.00.00[M].dav_"
    completed = folder / "08.00.00-08.00.09[M].dav"

    def frame(second):
        stamp = (25 << 26) | (12 << 22) | (2 << 17) | (8 << 12) | second
        return pack("<4sB3xIII4x4sI", b"DHAV", 0xFD, 0, 32, stamp, b"dhav", 32)

    active.write_bytes(frame(0) + frame(4) + frame(8)[:-3])
    recordings = recordings_for_day({day: folder.parent}, day)
    assert len(recordings) == 1
    assert recordings[0].is_active
    assert recordings[0].duration_ms == 4_000
    assert playback_at(recordings, datetime.combine(day, time(8, 0, 3))) == (0, 3_000)
    assert playback_at(recordings, datetime.combine(day, time(8, 0, 5))) is None

    items = archive_items(recordings)
    assert archive_list_day(items, day)[2][0][1] == recordings[0]
    completed.touch()
    recordings = recordings_for_day({day: folder.parent}, day)
    assert [clip.path for clip in recordings] == [completed]
    finished = archive_items(recordings, items)
    assert finished[0].uri == completed
    assert finished[0].key == items[0].key


def test_prefetch_reads_only_the_neighbor_edges(mocker):
    following, previous = mocker.MagicMock(), mocker.MagicMock()
    next_file = following.open.return_value.__enter__.return_value
    previous_file = previous.open.return_value.__enter__.return_value
    previous_file.seek.return_value = 10 * PREFETCH_BYTES

    _warm_neighbors(following, previous)

    next_file.read.assert_called_once_with(PREFETCH_BYTES)
    next_file.seek.assert_not_called()
    assert previous_file.method_calls == [
        call.read(PREFETCH_BYTES),
        call.seek(0, SEEK_END),
        call.seek(10 * PREFETCH_BYTES - PREFETCH_TAIL_BYTES),
        call.read(PREFETCH_TAIL_BYTES),
    ]


def test_saved_day_preserves_item_indexes_and_accepts_only_the_midnight_overlap(
    tmp_path,
):
    current = tmp_path / "Front/2025-12-02/001/dav/00.05.00-00.08.00[R].dav"
    overlap = tmp_path / "Front/2025-12-01/001/dav/23.57.00-00.03.00[M].dav"
    old = overlap.with_name("23.50.00-23.55.00[R].dav")
    other_camera = tmp_path / "Back/2025-12-02/001/dav/00.05.00-00.08.00[M].dav"

    camera, day, clips = archive_list_day([current, overlap])
    assert camera == tmp_path / "Front"
    assert day == date(2025, 12, 2)
    assert [(index, clip.path) for index, clip in clips] == [(1, overlap), (0, current)]
    assert archive_list_day([current, old]) is None
    assert archive_list_day([current, other_camera]) is None

    playlist = Playlist(
        lists=[MediaList(archive_day=day, items=(ListItem(uri=overlap),))]
    )
    saved = Playlist.parse(playlist.dumps()).lists[0]
    assert archive_list_day([saved.items[0].uri], saved.archive_day)[1] == day


def test_adjacent_recording_day_skips_empty_and_missing_dates(tmp_path):
    first = date(2025, 12, 1)
    last = date(2025, 12, 4)
    for day in (first, date(2025, 12, 2), last):
        (tmp_path / day.isoformat()).mkdir()
    for day in (first, last):
        (tmp_path / day.isoformat() / "08.00.00-08.00.20[M].dav").touch()

    assert adjacent_recording_day(tmp_path, first, True)[0] == last
    assert adjacent_recording_day(tmp_path, last, False)[0] == first
    assert adjacent_recording_day(tmp_path, first, False) is None
    assert adjacent_recording_day(tmp_path, last, True) is None


def test_latest_archive_start_uses_newest_shared_day_and_keeps_other_tiles(tmp_path):
    def clip(camera, day, name):
        path = tmp_path / camera / day / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
        return path

    front = clip("Front", "2025-12-01", "08.00.00-08.10.00[R].dav")
    back = clip("Back", "2025-12-01", "08.00.00-08.10.00[R].dav")
    clip("Front", "2025-12-04", "09.00.00-09.10.00[R].dav")
    latest_front = clip("Front", "2025-12-04", "11.00.01-11.10.00[M].dav")
    latest_back = clip("Back", "2025-12-04", "11.00.05-11.10.00[R].dav")
    clip("Front", "2025-12-05", "08.00.00-08.10.00[R].dav")
    (tmp_path / "Back" / "2025-12-05").mkdir()
    cameras = [MediaList(items=(ListItem(uri=path),)) for path in (front, back)]
    live = Video(uri="rtsp://camera.example/live")
    videos = [
        live,
        Video(list_id=cameras[0].id, uri=front),
        Video(list_id=cameras[1].id, uri=back),
    ]
    saved = Playlist(lists=cameras, videos=videos, archive_latest_on_open=True)

    refreshed = open_latest_archive_day(Playlist.parse(saved.dumps()))

    assert refreshed.archive_latest_on_open is True
    assert refreshed.videos[0] == live
    assert [media.id for media in refreshed.lists] == [media.id for media in cameras]
    assert {media.archive_day for media in refreshed.lists} == {date(2025, 12, 4)}
    assert [
        (video.uri, video.current_position, video.list_index)
        for video in refreshed.videos[1:]
    ] == [
        (latest_front, 4000, 1),
        (latest_back, 0, 0),
    ]
