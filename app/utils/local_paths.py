"""Confinement of server-local paths to the configured host mount points.

Every check resolves symlinks and ``..`` with ``os.path.realpath`` first, so a
link inside a mount that points elsewhere is judged by where it lands.
"""

import logging
import os
import re
import sys
from typing import Iterable, List, Optional, Set

from app.config import settings

logger = logging.getLogger(__name__)

# Never a restore target, even when a mount point covers them.
_APP_DIR = "/app"


def _is_within(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip("/") + "/")


# Linux lists every mount of the process here: the filesystem's device, the
# directory of that filesystem that is mounted, and where.
_MOUNT_TABLE = "/proc/self/mountinfo"
_ESCAPED = re.compile(r"\\([0-7]{3})")


def _mounts(table: str) -> List[tuple]:
    """(filesystem, mounted directory of the filesystem, mount point) per
    line. A filesystem is its device and its source: mounts of two exports of
    one network share have the same device and both name "/" as directory."""
    mounts = []
    for line in table.split("\n"):
        before, separator, after = line.partition(" - ")
        fields = before.split(" ")
        source = after.split(" ")[1:2]
        if not separator or len(fields) < 5 or not source:
            continue
        root, point = (
            _ESCAPED.sub(lambda m: chr(int(m.group(1), 8)), field)
            for field in fields[3:5]
        )
        mounts.append(((fields[2], source[0]), root, point))
    return mounts


def other_paths_to(path: str, table: str) -> List[str]:
    """The other paths that lead into the directory at ``path`` because a
    filesystem is mounted more than once: a volume at /data whose host
    directory is also inside the tree mounted at /local. Covers the mount that
    holds ``path``, the mounts inside it, and mounts of a part of either.
    ``table`` is the content of the mount table."""
    mounts = _mounts(table)
    # What `path` consists of: (device, directory of that filesystem).
    parts = []
    holding = None
    for mount in mounts:
        # The longest mount point wins; of equals, the later one is on top.
        if _is_within(path, mount[2]) and (
            holding is None or len(mount[2]) >= len(holding[2])
        ):
            holding = mount
        if mount[2] != path and _is_within(mount[2], path):
            parts.append((mount[0], mount[1]))
    if holding is not None:
        device, root, point = holding
        parts.insert(
            0,
            (
                device,
                os.path.normpath(os.path.join(root, os.path.relpath(path, point))),
            ),
        )
    found = []
    for device, directory in parts:
        for index, (other_device, other_root, other_point) in enumerate(mounts):
            if other_device != device:
                continue
            if _is_within(directory, other_root):
                other = os.path.normpath(
                    os.path.join(other_point, os.path.relpath(directory, other_root))
                )
            elif _is_within(other_root, directory):
                # A part of the directory, mounted on its own.
                other = other_point
            else:
                continue
            # A later mount at or above it, below this one's mount point, is
            # what the path shows; if that leads here too, it has its own turn.
            hidden = any(
                _is_within(other, point) and _is_within(point, other_point)
                for _, _, point in mounts[index + 1 :]
            )
            if not hidden and not _is_within(other, path) and other not in found:
                found.append(other)
    return found


def _own_reserved_dirs() -> List[str]:
    return [os.path.realpath(_APP_DIR), os.path.realpath(settings.data_dir)]


def _reserved_dirs() -> List[str]:
    """The application and its data directory, by every path that leads to
    them. Without a mount table (not Linux) only their own paths are known."""
    reserved = _own_reserved_dirs()
    try:
        with open(_MOUNT_TABLE, encoding="utf-8", errors="surrogateescape") as file:
            table = file.read()
    except OSError as exc:
        if sys.platform.startswith("linux"):
            logger.warning(
                "Cannot read %s (%s): the data directory is only recognised "
                "by its own path",
                _MOUNT_TABLE,
                exc,
            )
        return reserved
    return reserved + [
        other for path in list(reserved) for other in other_paths_to(path, table)
    ]


def local_mount_roots() -> List[str]:
    return [os.path.realpath(mp) for mp in settings.get_local_mount_points()]


def is_within_local_mount(path: str) -> bool:
    resolved = os.path.realpath(path)
    return any(_is_within(resolved, root) for root in local_mount_roots())


def mount_entries_below(path: str) -> Set[str]:
    """Names of the children of ``path`` that lead down to a mount point.

    Lets a browser start at ``/`` and walk to ``/local`` without seeing the
    rest of the container's filesystem.
    """
    resolved = os.path.realpath(path)
    entries = set()
    for root in local_mount_roots():
        if root != resolved and _is_within(root, resolved):
            relative = root[len(resolved) :].lstrip("/")
            entries.add(relative.split("/", 1)[0])
    return entries


def is_inside_reserved_dir(path: str) -> bool:
    """True when ``path`` is the application or its data directory, or inside
    one of them, by any path the mount table gives for them."""
    resolved = os.path.realpath(path)
    return any(_is_within(resolved, reserved) for reserved in _reserved_dirs())


def _restore_targets(
    destination: str, paths: Optional[Iterable[str]], restore_layout: str
) -> List[str]:
    # preserve_path recreates each archive path under the destination, so a
    # restore to "/" (original location) lands on the paths themselves.
    # contents_only strips them, so everything lands under the destination.
    paths = [p for p in (paths or []) if p]
    if restore_layout == "preserve_path" and paths:
        return [os.path.join(destination, p.lstrip("/")) for p in paths]
    return [destination]


def is_restore_destination_allowed(
    destination: str,
    paths: Optional[Iterable[str]] = None,
    restore_layout: str = "preserve_path",
    confine_to_mounts: bool = True,
) -> bool:
    """True when a server-local restore never writes into the application or
    its data directory and, when ``confine_to_mounts``, only inside a mount
    point."""
    if not destination:
        return False
    # Administrators set up the mounts themselves: for them only the
    # directories' own paths are reserved, so a restore over a whole host
    # mount that also holds the data volume keeps working.
    if confine_to_mounts:
        reserved = _reserved_dirs()
    else:
        reserved = _own_reserved_dirs()
    for target in _restore_targets(destination, paths, restore_layout):
        resolved = os.path.realpath(target)
        if confine_to_mounts and not is_within_local_mount(resolved):
            return False
        # Reject a target inside a reserved directory, and one that contains
        # it (restoring a whole tree over "/" would reach it too).
        if any(_is_within(resolved, r) or _is_within(r, resolved) for r in reserved):
            return False
    return True


def open_restore_destination(
    destination: str,
    paths: Optional[Iterable[str]] = None,
    restore_layout: str = "preserve_path",
) -> Optional[int]:
    """Check a non-admin's restore destination again and open it, creating what
    is missing. Returns a directory descriptor to start Borg in, or None when
    the destination is not allowed. The caller closes it.

    The path is resolved once and then walked from "/" without following a
    link, so a directory swapped for a link after the check makes this raise
    OSError instead of leading Borg somewhere else. A new directory gets the
    owner of the one it is made in, as the server may run as root."""
    resolved = os.path.realpath(destination)
    if not destination or not is_restore_destination_allowed(
        resolved, paths, restore_layout, confine_to_mounts=True
    ):
        return None
    # O_PATH (Linux) needs no right to list the directories on the way.
    access = getattr(os, "O_PATH", os.O_RDONLY)
    flags = access | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    current = os.open("/", flags)
    try:
        for name in resolved.strip("/").split("/") if resolved != "/" else []:
            try:
                child = os.open(name, flags, dir_fd=current)
            except FileNotFoundError:
                os.mkdir(name, dir_fd=current)
                if os.geteuid() == 0:
                    parent = os.fstat(current)
                    try:
                        os.chown(
                            name,
                            parent.st_uid,
                            parent.st_gid,
                            dir_fd=current,
                            follow_symlinks=False,
                        )
                    except OSError as exc:
                        logger.warning(
                            "Could not set the owner of %s in the restore "
                            "destination: %s",
                            name,
                            exc,
                        )
                child = os.open(name, flags, dir_fd=current)
            os.close(current)
            current = child
    except BaseException:
        os.close(current)
        raise
    return current


def is_operator_metadata_path_allowed(path: str) -> bool:
    """True when a non-admin may set ``path`` as a backup location's dump,
    export or snapshot staging directory: absolute, without a ".." segment, and
    neither inside nor containing the application or its data directory. The
    app writes and, through the discovery scripts, deletes these directories,
    so a reserved-directory target is refused; the mount points do not confine
    them (the defaults live under /var/tmp/borg-ui)."""
    if not path or not os.path.isabs(path) or ".." in path.split("/"):
        return False
    try:
        resolved = os.path.realpath(path)
    except ValueError:  # an embedded NUL byte
        return False
    reserved = _reserved_dirs()
    return not any(_is_within(resolved, r) or _is_within(r, resolved) for r in reserved)


def is_operator_source_allowed(path: str) -> bool:
    """True when a non-admin may add ``path`` as a server-local backup source:
    absolute and without a ".." segment, inside a mount point, and neither
    inside nor containing the application or its data directory (a backup of
    "/" would read them too). Borg drops ".." before the path is resolved, so a
    ".." behind a symlink would name another directory than the one checked
    here; a relative path depends on the directory Borg runs in."""
    if not path or not os.path.isabs(path) or ".." in path.split("/"):
        return False
    try:
        resolved = os.path.realpath(path)
    except ValueError:  # an embedded NUL byte
        return False
    if not is_within_local_mount(resolved):
        return False
    reserved = _reserved_dirs()
    return not any(_is_within(resolved, r) or _is_within(r, resolved) for r in reserved)
