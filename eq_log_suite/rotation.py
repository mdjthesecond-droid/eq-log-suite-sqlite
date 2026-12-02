"""Log rotation: `mv <log> <log>.<YYYYmmdd-HHMMSS>; touch <log>`, and
finding where a reader goes next after the file it had open was rotated.

Readers (the tailer, the Live window) keep their handle / file id on the
file they were reading, so a rename never loses what's still unread in it.
Once they've read it to the end they move to the next file in the chain:
the next archive if it was rotated again meanwhile (two rotations close
together -- a double click, a click right as a scheduled one fires), else
the live path. Archives are ordered by their names' timestamp, then the
-2/-3 suffix that rotations in the same second get.
"""

import os
import re
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROTATION_TZ = ZoneInfo("America/New_York")
_SUFFIX = re.compile(r"^(\d{8}-\d{6})(?:-(\d+))?$")


def rotate_log_file(path: str) -> str:
    """Renames `path` aside with a timestamp suffix and starts an empty file
    in its place -- back to back, to keep the window where the path doesn't
    exist as close to zero as possible. Never overwrites an existing
    archive. Returns the archive's path."""
    base = f"{path}.{datetime.now(ROTATION_TZ):%Y%m%d-%H%M%S}"
    archive_path, n = base, 1
    while os.path.exists(archive_path):
        n += 1
        archive_path = f"{base}-{n}"
    os.rename(path, archive_path)
    open(path, "ab").close()  # append: never truncate a file EQ already recreated
    print(f"[rotation] rotated {path} -> {archive_path}")
    return archive_path


def _archives(path: str) -> list[tuple[tuple, str, tuple]]:
    """(sort key, archive path, (dev, ino)) for each rotated copy of `path`
    in its folder, oldest first."""
    p = Path(path)
    out = []
    try:
        entries = list(os.scandir(p.parent))
    except OSError:
        return []
    for e in entries:
        if not e.name.startswith(p.name + "."):
            continue
        m = _SUFFIX.match(e.name[len(p.name) + 1:])
        if not m:
            continue
        try:
            if not e.is_file():
                continue
            st = e.stat()
        except OSError:
            continue
        out.append(((m.group(1), int(m.group(2) or 1)), e.path, (st.st_dev, st.st_ino)))
    out.sort()
    return out


def archives(path: str) -> list[str]:
    """Paths of `path`'s rotated copies in its folder, oldest first."""
    return [a for _, a, _ in _archives(path)]


def rotated_copy(path: str, file_id) -> str | None:
    """The archive of `path` that is the file `file_id` ((dev, ino)), if any."""
    file_id = tuple(file_id)
    for _, archive, fid in _archives(path):
        if fid == file_id:
            return archive
    return None


def next_file(path: str, file_id) -> str | None:
    """Where a reader that has finished the file `file_id` goes next: the
    archive rotated right after it, if `file_id` is an archive with a later
    one, else `path` itself. None if `file_id` isn't a rotated copy of
    `path` at all (moved elsewhere, deleted) -- the caller decides."""
    file_id = tuple(file_id)
    chain = _archives(path)
    for i, (_, _, fid) in enumerate(chain):
        if fid == file_id:
            return chain[i + 1][1] if i + 1 < len(chain) else path
    return None
