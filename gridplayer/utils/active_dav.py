import re
import sys
from contextlib import suppress
from datetime import datetime
from functools import cache
from http.server import BaseHTTPRequestHandler
from os import SEEK_END
from threading import Lock, Thread
from uuid import uuid4

from gridplayer.utils.local_server import LocalHTTPServer

_TAIL_BYTES = 1024 * 1024
_RANGE = re.compile(r"bytes=(\d{0,20})-(\d{0,20})")
_snapshots = {}


def _open_shared(path):
    if sys.platform != "win32":
        return path.open("rb")

    import ctypes
    import msvcrt
    import os
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = (
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    )
    create.restype = wintypes.HANDLE
    # Read access with read, write and delete sharing, so the recorder can rename it.
    handle = create(str(path), 0x80000000, 7, None, 3, 0x80, None)
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except OSError:
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel.CloseHandle(handle)
        raise
    return os.fdopen(fd, "rb")


def _complete_video_end(recording, start):
    size = recording.seek(0, SEEK_END)
    offset = max(0, size - _TAIL_BYTES)
    recording.seek(offset)
    tail = recording.read(size - offset)
    # Each DHAV packet repeats its size in an eight-byte footer. The last
    # packet may still be getting written, so look back for a complete frame.
    footer = len(tail) - 4
    while (footer := tail.rfind(b"dhav", 0, footer)) >= 0:
        length = int.from_bytes(tail[footer + 4 : footer + 8], "little")
        header = footer + 8 - length
        if length < 32 or header < 0 or tail[header : header + 4] != b"DHAV":
            continue
        if tail[header + 4] not in {0xFC, 0xFD}:
            continue
        if int.from_bytes(tail[header + 12 : header + 16], "little") != length:
            continue
        stamp = int.from_bytes(tail[header + 16 : header + 20], "little")
        try:
            end = datetime(  # noqa: DTZ001 - the camera stores local wall time
                (stamp >> 26) + 2000,
                (stamp >> 22) & 15,
                (stamp >> 17) & 31,
                (stamp >> 12) & 31,
                (stamp >> 6) & 63,
                stamp & 63,
            )
        except ValueError:
            continue
        if end > start:
            return end, offset + footer + 8
    return None


def active_dav_end(path, start):
    with suppress(OSError), _open_shared(path) as recording:
        if extent := _complete_video_end(recording, start):
            return extent[0]
    return None


class ActiveDav:
    """A seekable view ending at the last complete video packet when opened."""

    def __init__(self, path, start):
        self._file = _open_shared(path)
        try:
            extent = _complete_video_end(self._file, start)
        except OSError:
            self._file.close()
            raise
        if extent is None:
            self._file.close()
            raise OSError("No complete video extent in active recording")
        end, self.size = extent
        self.duration_ms = int((end - start).total_seconds() * 1000)
        self._lock = Lock()
        self._route = f"/{uuid4().hex}.dav"

    def url(self):
        server = _server()
        _snapshots[self._route] = self
        return f"http://127.0.0.1:{server.server_port}{self._route}"

    def read(self, offset, size):
        with self._lock:
            if self._file.closed:
                return b""
            self._file.seek(offset)
            return self._file.read(size)

    def close(self):
        _snapshots.pop(self._route, None)
        if self._lock.acquire(blocking=False):
            try:
                self._file.close()
            finally:
                self._lock.release()
        else:
            Thread(target=self._close, name="active-dav-close", daemon=True).start()

    def _close(self):
        with self._lock:
            self._file.close()


class _DavRequest(BaseHTTPRequestHandler):
    timeout = 15

    def do_GET(self):
        self._serve(body=True)

    def do_HEAD(self):
        self._serve(body=False)

    def log_message(self, _format, *_args):
        pass

    def _serve(self, body):
        recording = _snapshots.get(self.path)
        if recording is None:
            self.send_error(404)
            return
        size = recording.size
        start, end = 0, size - 1
        interval = self.headers.get("Range")
        if interval is not None:
            match = _RANGE.fullmatch(interval)
            if match is None or not any(match.groups()):
                self.send_error(416)
                return
            first, last = match.groups()
            if first:
                start = int(first)
                if last:
                    end = min(end, int(last))
            else:
                start = max(0, size - int(last))
            if start > end:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.end_headers()
                return
        with suppress(OSError):
            self.send_response(206 if interval is not None else 200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(end - start + 1))
            if interval is not None:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.end_headers()
            while body and start <= end:
                data = recording.read(start, min(256 * 1024, end - start + 1))
                if not data:
                    break
                self.wfile.write(data)
                start += len(data)


@cache
def _server():
    server = LocalHTTPServer(("127.0.0.1", 0), _DavRequest)
    Thread(target=server.serve_forever, name="active-dav", daemon=True).start()
    return server
