from gridplayer.models.playlist import Playlist
from gridplayer.utils.camera_archive import (
    archive_items,
    archive_list_day,
    latest_shared_recording_day,
    playback_at,
    shared_playback_start,
)


def open_latest_archive_day(playlist: Playlist) -> Playlist:
    """Refresh the saved camera lists and their tiles together, before opening."""

    in_use = {video.list_id for video in playlist.videos or ()}
    cameras = {}
    for media in playlist.lists or ():
        if media.id in in_use and (
            archive := archive_list_day(media.items, media.archive_day)
        ):
            cameras[media.id] = archive[:2]

    latest = latest_shared_recording_day(camera for camera, _ in cameras.values())
    if latest is None:
        return playlist

    day, recordings = latest
    requested = shared_playback_start(recordings.values(), day)
    starts = {}
    same_day_indexes = {}
    lists = []
    for media in playlist.lists or ():
        if media.id in cameras:
            camera, previous_day = cameras[media.id]
            clips = recordings[camera]
            items = archive_items(clips, media.items)
            if day == previous_day:
                existing = {item.key: item.uri for item in media.items}
                same_day_indexes[media.id] = {
                    existing[item.key]: (index, item.uri)
                    for index, item in enumerate(items)
                    if item.key in existing
                }
            index, offset = playback_at(clips, requested)
            starts[media.id] = {
                "uri": clips[index].path,
                "list_index": index,
                "current_position": offset,
                "loop_start": None,
                "loop_end": None,
            }
            name = media.name
            old_suffix = f" · {previous_day}"
            if name.endswith(old_suffix):
                name = f"{name.removesuffix(old_suffix)} · {day}"
            media = media.model_copy(
                update={
                    "name": name,
                    "archive_day": day,
                    "items": items,
                    "sort": None,
                    "is_reversed": False,
                }
            )
        lists.append(media)

    videos = []
    for video in playlist.videos or ():
        resume = same_day_indexes.get(video.list_id, {}).get(video.uri)
        if resume is not None and "current_position" in video.model_fields_set:
            index, uri = resume
            video = video.model_copy(update={"list_index": index, "uri": uri})
        elif video.list_id in starts:
            video = video.model_copy(update=starts[video.list_id])
        videos.append(video)
    return playlist.model_copy(update={"lists": lists, "videos": videos})
