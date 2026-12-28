import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from os import scandir
from pathlib import Path

from gridplayer.models.media_list import ListItem
from gridplayer.utils.active_dav import active_dav_end
from gridplayer.utils.next_file import ScanRules, scan_folder

_TIMES = re.compile(r"^(\d{2}\.\d{2}\.\d{2})-(\d{2}\.\d{2}\.\d{2})(?=\[|$)")
_ARCHIVE_SCAN = ScanRules(
    excluded_folders=frozenset({"jpg"}), extra_suffixes=frozenset({".dav_"})
)
DAY_SECONDS = 24 * 60 * 60
DAY_MILLISECONDS = DAY_SECONDS * 1000


@dataclass(frozen=True)
class Recording:
    path: Path
    start: datetime
    end: datetime
    is_motion: bool = False

    @property
    def is_active(self):
        return self.path.suffix.lower() == ".dav_"

    @property
    def duration_ms(self):
        return int((self.end - self.start) / timedelta(milliseconds=1))

    @property
    def segment(self):
        return self.path.parent, self.start, self.is_motion


def archive_items(recordings, existing=()):
    by_path = {item.uri: item for item in existing}
    active = {
        clip.segment: item
        for item in existing
        if isinstance(item.uri, Path) and item.uri.suffix.lower() == ".dav_"
        if (clip := _list_recording(item)) is not None and clip.is_active
    }
    items = []
    for clip in recordings:
        old = by_path.get(clip.path) or active.get(clip.segment)
        if clip.is_active or (old is not None and old.uri != clip.path):
            fields = {"uri": clip.path, "duration_ms": clip.duration_ms}
            item = ListItem(**fields) if old is None else old.model_copy(update=fields)
        else:
            item = old or ListItem(uri=clip.path)
        items.append(item)
    return tuple(items)


def finalized_recording(clip):
    for path in clip.path.parent.glob(f"{clip.start:%H.%M.%S}-*"):
        finished = _recording(path, clip.start.date())
        if (
            finished is not None
            and not finished.is_active
            and finished.segment == clip.segment
        ):
            return finished
    return None


def archive_dates(root: Path) -> dict[str, dict[date, Path]]:
    cameras = {}
    for camera in sorted(root.iterdir()):
        if camera.is_dir() and (days := _camera_dates(camera)):
            cameras[camera.name] = days
    return cameras


def _camera_dates(camera: Path) -> dict[date, Path]:
    days = {}
    for folder in camera.iterdir():
        try:
            day = date.fromisoformat(folder.name)
        except ValueError:
            continue
        if folder.name == day.isoformat() and folder.is_dir():
            days[day] = folder
    return days


def adjacent_recording_day(
    camera: Path, day: date, forward: bool
) -> tuple[date, list[Recording]] | None:
    days = _camera_dates(camera)
    for candidate in sorted(days, reverse=not forward):
        if (forward and candidate <= day) or (not forward and candidate >= day):
            continue
        if recordings := recordings_for_day(days, candidate):
            return candidate, recordings
    return None


def latest_shared_recording_day(
    cameras: Iterable[Path],
) -> tuple[date, dict[Path, list[Recording]]] | None:
    archives = {camera: _camera_dates(camera) for camera in cameras}
    if not archives:
        return None

    common = set.intersection(*(set(days) for days in archives.values()))
    for day in sorted(common, reverse=True):
        recordings = {
            camera: recordings_for_day(days, day) for camera, days in archives.items()
        }
        if all(recordings.values()):
            return day, recordings
    return None


def latest_recording_day(camera: Path) -> tuple[date, list[Recording]] | None:
    if latest := latest_shared_recording_day((camera,)):
        day, recordings = latest
        return day, recordings[camera]
    return None


def shared_playback_start(
    recordings: Iterable[Sequence[Recording]], day: date
) -> datetime:
    midnight = datetime.combine(day, time.min)
    readers = [iter(clips) for clips in recordings]
    clips = [next(reader, None) for reader in readers]
    while clips and all(clip is not None for clip in clips):
        first_end = min(range(len(clips)), key=lambda index: clips[index].end)
        start = max(midnight, max(clip.start for clip in clips))
        if start < clips[first_end].end:
            return start
        clips[first_end] = next(readers[first_end], None)
    return midnight


def recordings_for_day(days: dict[date, Path], day: date) -> list[Recording]:
    recordings = []
    # Dahua filenames use the camera's local clock.
    now = datetime.now(UTC).astimezone().replace(tzinfo=None)
    day_start = datetime.combine(day, time.min)
    prior = day - timedelta(days=1) if day > date.min else None
    for recorded_day in (prior, day):
        if recorded_day not in days:
            continue
        folder = days[recorded_day]
        scan = scan_folder(folder, is_recursive=True, rules=_ARCHIVE_SCAN)
        if not scan.files:
            # The shared folder scanner skips unreadable directories.
            with scandir(folder):
                pass
        for path in scan.files:
            clip = _recording(path, recorded_day)
            if clip is not None and clip.is_active:
                end = active_dav_end(path, clip.start)
                clip = None if end is None else replace(clip, end=end)
            if clip is not None and day_start < clip.end <= now:
                recordings.append(clip)
    completed = {clip.segment for clip in recordings if not clip.is_active}
    return sorted(
        (
            clip
            for clip in recordings
            if not clip.is_active or clip.segment not in completed
        ),
        key=lambda clip: (clip.start, clip.path),
    )


def _recording(path: Path, day: date) -> Recording | None:
    suffix = path.suffix.lower()
    match = _TIMES.match(path.stem) if suffix in {".dav", ".dav_"} else None
    if match is None:
        return None
    try:
        start, end = (
            datetime.combine(day, time.fromisoformat(part.replace(".", ":")))
            for part in match.groups()
        )
    except ValueError:
        return None
    if (end == start) != (suffix == ".dav_"):
        return None
    if end < start:
        if day == date.max:
            return None
        end += timedelta(days=1)
    return Recording(
        path, start, end, path.stem[match.end() :].upper().startswith("[M]")
    )


def _list_recording(item: ListItem | Path | str) -> Recording | None:
    path = item.uri if isinstance(item, ListItem) else item
    if not isinstance(path, Path):
        return None
    for folder in path.parents:
        try:
            day = date.fromisoformat(folder.name)
        except ValueError:
            continue
        if folder.name == day.isoformat():
            clip = _recording(path, day)
            if clip is None or not clip.is_active:
                return clip
            if (
                isinstance(item, ListItem)
                and 0 < (item.duration_ms or 0) <= DAY_MILLISECONDS
            ):
                return replace(
                    clip, end=clip.start + timedelta(milliseconds=item.duration_ms)
                )
            return None
    return None


def archive_list_day(
    paths: Iterable[ListItem | Path | str],
    day: date | None = None,
) -> tuple[Path, date, list[tuple[int, Recording]]] | None:
    """Recognize a saved list for one camera and day without reading the NAS."""

    indexed = []
    cameras = set()
    dates = set()
    for index, item in enumerate(paths):
        clip = _list_recording(item)
        if clip is None:
            return None
        recorded_day = clip.start.date()
        folder = next(
            p for p in clip.path.parents if p.name == recorded_day.isoformat()
        )
        cameras.add(folder.parent)
        dates.add(recorded_day)
        indexed.append((index, clip))

    if len(cameras) != 1:
        return None
    day = day or max(dates)
    midnight = datetime.combine(day, time.min)
    if any(clip.end <= midnight or clip.start.date() > day for _, clip in indexed):
        return None
    return (
        cameras.pop(),
        day,
        sorted(indexed, key=lambda entry: (entry[1].start, entry[1].path)),
    )


def playback_at(
    recordings: Sequence[Recording], requested: datetime
) -> tuple[int, int] | None:
    """The latest recording covering this time, or the next one after a gap."""
    covering = None
    for index, clip in enumerate(recordings):
        if requested < clip.start:
            return covering if covering is not None else (index, 0)
        if requested < clip.end:
            offset = int((requested - clip.start) / timedelta(milliseconds=1))
            covering = index, offset
    return covering


def day_intervals(
    recordings: Sequence[Recording], day: date
) -> list[tuple[int, int, bool]]:
    midnight = datetime.combine(day, time.min)
    return [
        (
            max(0, int((clip.start - midnight).total_seconds())),
            min(DAY_SECONDS, int((clip.end - midnight).total_seconds())),
            clip.is_motion,
        )
        for clip in recordings
    ]


def motion_neighbors(
    recordings: list[Recording], requested: datetime
) -> tuple[int | None, int | None]:
    previous = None
    for index, clip in enumerate(recordings):
        if not clip.is_motion:
            continue
        if clip.start > requested:
            return previous, index
        if clip.end <= requested:
            previous = index
    return previous, None
