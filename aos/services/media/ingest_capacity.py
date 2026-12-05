"""Host-local admission for expensive, synchronous format verification.

The advisory locks bound resource use across web worker processes of the same
service UID. They do not participate in business correctness or DB locking.
"""
from __future__ import annotations

import fcntl
import os
import stat
import tempfile
from contextlib import contextmanager
from pathlib import Path

from aos.services.media.video_container_probe import ProbeUnavailable


@contextmanager
def format_ingest_slot():
    directory = Path(tempfile.gettempdir()) / f"aos-format-ingest-{os.getuid()}"
    fd = None
    try:
        directory.mkdir(mode=0o700, exist_ok=True)
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ProbeUnavailable("Media verification admission directory is unsafe.")
        for index in range(2):
            candidate = os.open(directory / f"slot-{index}", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            try:
                fcntl.flock(candidate, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                os.close(candidate)
                continue
            except OSError:
                os.close(candidate)
                raise
            fd = candidate
            break
    except OSError as exc:
        raise ProbeUnavailable("Media verification admission is unavailable.") from exc
    if fd is None:
        raise ProbeUnavailable("Media verification capacity is busy.")
    try:
        yield
    finally:
        os.close(fd)
