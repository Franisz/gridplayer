from gridplayer.models.media_list import ListItem
from gridplayer.models.playlist import Playlist
from gridplayer.utils.camera_archive import (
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
            archive := archive_list_day(
                (item.uri for item in media.items), media.archive_day
            )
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
            if day == previous_day:
                same_day_indexes[media.id] = {
                    clip.path: index for index, clip in enumerate(clips)
                }
            index, offset = playback_at(clips, requested)
            starts[media.id] = {
                "uri": clips[index].path,
                "list_index": index,
                "current_position": offset,
                "loop_start": None,
                "loop_end": None,
            }
            existing = {item.uri: item for item in media.items}
            name = media.name
            old_suffix = f" · {previous_day}"
            if name.endswith(old_suffix):
                name = f"{name.removesuffix(old_suffix)} · {day}"
            media = media.model_copy(
                update={
                    "name": name,
                    "archive_day": day,
                    "items": tuple(
                        existing.get(clip.path) or ListItem(uri=clip.path)
                        for clip in clips
                    ),
                    "sort": None,
                    "is_reversed": False,
                }
            )
        lists.append(media)

    videos = []
    for video in playlist.videos or ():
        resume_index = same_day_indexes.get(video.list_id, {}).get(video.uri)
        if resume_index is not None and "current_position" in video.model_fields_set:
            video = video.model_copy(update={"list_index": resume_index})
        elif video.list_id in starts:
            video = video.model_copy(update=starts[video.list_id])
        videos.append(video)
    return playlist.model_copy(update={"lists": lists, "videos": videos})
