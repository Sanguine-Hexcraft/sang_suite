"""Linux inotify, read on the asyncio event loop. No polling, no thread.

The kernel queues an event on a file descriptor whenever a watched directory
changes, and asyncio's `add_reader` wakes us only when that descriptor has
something to read. So a watcher built on this costs nothing while nothing is
happening -- measured at one wake-up per 10 s idle, the same as a bare event
loop. (The `watchfiles` package, already installed for `fastapi dev`, was
measured at ~215: it sleeps and checks in a loop on a thread internally.)

ctypes rather than a package: it's three libc calls, and every inotify wrapper
on PyPI either polls or runs its own thread.

Watches are per directory and not recursive, so a caller that wants a tree
watches each directory in it, and adds new ones as they're created. This
module only reports; deciding what to watch is the caller's job.
"""

import asyncio
import ctypes
import ctypes.util
import errno
import os
import struct
from pathlib import Path
from typing import Callable

# Event bits, from <sys/inotify.h>.
IN_MODIFY = 0x00000002
IN_CLOSE_WRITE = 0x00000008
IN_MOVED_FROM = 0x00000040
IN_MOVED_TO = 0x00000080
IN_CREATE = 0x00000100
IN_DELETE = 0x00000200
IN_DELETE_SELF = 0x00000400
IN_MOVE_SELF = 0x00000800
IN_Q_OVERFLOW = 0x00004000  # the kernel queue filled and events were lost
IN_IGNORED = 0x00008000  # the watch is gone (directory deleted, or removed)
IN_ONLYDIR = 0x01000000
IN_ISDIR = 0x40000000

# A directory's entries appearing, vanishing or being renamed, and the
# directory itself going away. No content changes: cheap to put on folders we
# only watch to notice something being created.
STRUCTURE = IN_CREATE | IN_DELETE | IN_MOVED_FROM | IN_MOVED_TO | IN_DELETE_SELF | IN_MOVE_SELF
# STRUCTURE plus file contents. IN_MODIFY is the only signal for a file that
# stays open and is appended to (a log); IN_CLOSE_WRITE marks a rewrite done.
CONTENT = STRUCTURE | IN_MODIFY | IN_CLOSE_WRITE

# struct inotify_event { int wd; uint32 mask; uint32 cookie; uint32 len; char name[]; }
_HEADER = struct.Struct("iIII")

# (directory, name within it or "" for the directory itself, mask). The
# directory is None only for IN_Q_OVERFLOW, which belongs to no watch.
OnEvent = Callable[[Path | None, str, int], None]


class Inotify:
    """One inotify instance. Construct it inside a running event loop."""

    def __init__(self, on_event: OnEvent):
        libc = ctypes.CDLL(ctypes.util.find_library("c") or "libc.so.6", use_errno=True)
        libc.inotify_init1.argtypes = [ctypes.c_int]
        libc.inotify_add_watch.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
        libc.inotify_rm_watch.argtypes = [ctypes.c_int, ctypes.c_int]
        self._libc = libc
        fd = libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
        if fd < 0:
            err = ctypes.get_errno()
            raise OSError(err, f"inotify_init1: {os.strerror(err)}")
        self._fd = fd
        self._on_event = on_event
        self._dirs: dict[int, Path] = {}  # watch descriptor -> directory
        self._wds: dict[Path, int] = {}  # directory -> watch descriptor
        self._loop = asyncio.get_running_loop()
        self._loop.add_reader(fd, self._read)

    @property
    def watched(self) -> set[Path]:
        return set(self._wds)

    def add(self, path: Path, mask: int) -> bool:
        """Watch directory `path` (replacing its mask if already watched)."""
        wd = self._libc.inotify_add_watch(self._fd, os.fsencode(path), mask | IN_ONLYDIR)
        if wd < 0:
            err = ctypes.get_errno()
            # ENOENT/ENOTDIR: it vanished between listing and watching, which
            # the caller's next resync sorts out. Anything else is worth a line.
            if err not in (errno.ENOENT, errno.ENOTDIR):
                print(f"[inotify] Can't watch {path}: {os.strerror(err)}")
            return False
        self._dirs[wd] = path
        self._wds[path] = wd
        return True

    def remove(self, path: Path) -> None:
        wd = self._wds.pop(path, None)
        if wd is not None:
            self._dirs.pop(wd, None)
            # Fails harmlessly if the kernel already dropped it (dir deleted).
            self._libc.inotify_rm_watch(self._fd, wd)

    def close(self) -> None:
        self._loop.remove_reader(self._fd)
        os.close(self._fd)
        self._dirs.clear()
        self._wds.clear()

    def _read(self) -> None:
        try:
            data = os.read(self._fd, 64 * 1024)
        except BlockingIOError:
            return
        # Anything left over makes the fd readable again, and the loop calls
        # us straight back: no need to drain it here.
        offset = 0
        while offset < len(data):
            wd, mask, _cookie, length = _HEADER.unpack_from(data, offset)
            offset += _HEADER.size
            name = os.fsdecode(data[offset:offset + length].split(b"\0", 1)[0])
            offset += length
            directory = self._dirs.get(wd)
            if mask & IN_IGNORED and directory is not None:
                # The kernel has already dropped this watch; forget it too.
                del self._dirs[wd]
                if self._wds.get(directory) == wd:
                    del self._wds[directory]
            if directory is None and not mask & IN_Q_OVERFLOW:
                continue  # a late event for a watch we already removed
            try:
                self._on_event(directory, name, mask)
            except Exception as exc:  # a bad handler mustn't kill the reader
                print(f"[inotify] Event handler failed: {exc}")
