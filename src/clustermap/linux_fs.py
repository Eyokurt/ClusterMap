"""Read-only Linux helpers: ext4/XFS/btrfs mount discovery, device type, and FIEMAP queries.

Nothing here opens a block device or writes anything. File layouts come from the FIEMAP
ioctl on regular files opened read-only, which works for any file the user can read.
"""

from __future__ import annotations

import errno
import os
import struct
import sys
from dataclasses import dataclass, replace
from pathlib import Path

IS_LINUX = sys.platform.startswith("linux")

SUPPORTED_FILESYSTEMS = frozenset({"ext4", "xfs", "btrfs"})

# linux/fs.h: _IOWR('f', 11, struct fiemap)
FS_IOC_FIEMAP = 0xC020660B

FIEMAP_EXTENT_LAST = 0x0001
FIEMAP_EXTENT_UNKNOWN = 0x0002
FIEMAP_EXTENT_DELALLOC = 0x0004
FIEMAP_EXTENT_ENCODED = 0x0008  # compressed: the length is the uncompressed size
FIEMAP_EXTENT_NOT_ALIGNED = 0x0100
FIEMAP_EXTENT_DATA_INLINE = 0x0200
FIEMAP_EXTENT_DATA_TAIL = 0x0400
FIEMAP_EXTENT_SHARED = 0x2000  # also used by another file (snapshot, reflink)
# The physical address of these extents is not a real on-disk location
_NO_PHYSICAL = (
    FIEMAP_EXTENT_UNKNOWN
    | FIEMAP_EXTENT_DELALLOC
    | FIEMAP_EXTENT_NOT_ALIGNED
    | FIEMAP_EXTENT_DATA_INLINE
    | FIEMAP_EXTENT_DATA_TAIL
)
# Flags kept on a PhysicalExtent; extents are only merged when these match
_KEPT_FLAGS = FIEMAP_EXTENT_ENCODED | FIEMAP_EXTENT_SHARED

_FIEMAP_HEADER = struct.Struct("=QQIIII")  # fm_start, fm_length, fm_flags, fm_mapped_extents, fm_extent_count, fm_reserved
_FIEMAP_EXTENT = struct.Struct("=QQQQQIIII")  # fe_logical, fe_physical, fe_length, 2x reserved64, fe_flags, 3x reserved
_FIEMAP_BATCH = 128
_FIEMAP_MAX_LENGTH = 0xFFFFFFFFFFFFFFFF

_SYS_DEV_BLOCK = Path("/sys/dev/block")
_MOUNTINFO = Path("/proc/self/mountinfo")


@dataclass(frozen=True, slots=True)
class LinuxMount:
    """A supported filesystem, identified by its primary mountpoint.

    For btrfs, `extra_mountpoints` lists other subvolumes of the same filesystem that are
    mounted elsewhere (for example @home on /home); they are scanned together with the primary.
    """

    mountpoint: str
    device: str
    filesystem: str
    major: int  # block device numbers (for btrfs resolved from `device` by list_mounts)
    minor: int
    extra_mountpoints: tuple[str, ...] = ()
    # False for btrfs when only subvolumes (not the top-level subvolume 5) are mounted
    whole_filesystem: bool = True

    @property
    def scan_roots(self) -> tuple[str, ...]:
        return (self.mountpoint, *self.extra_mountpoints)


@dataclass(frozen=True, slots=True)
class PhysicalExtent:
    """One mapped run of a file, in bytes (for btrfs, `physical` is a btrfs logical address)."""

    logical: int
    physical: int
    length: int
    flags: int = 0

    @property
    def shared(self) -> bool:
        return bool(self.flags & FIEMAP_EXTENT_SHARED)

    @property
    def compressed(self) -> bool:
        return bool(self.flags & FIEMAP_EXTENT_ENCODED)


def _unescape_mountinfo(field: str) -> str:
    # mountinfo escapes space, tab, newline and backslash as \ooo octal
    out: list[str] = []
    i = 0
    while i < len(field):
        octal = field[i + 1 : i + 4]
        if field[i] == "\\" and len(octal) == 3 and octal.isdigit():
            out.append(chr(int(octal, 8)))
            i += 4
        else:
            out.append(field[i])
            i += 1
    return "".join(out)


def _mountinfo_rows(text: str):
    """Yield (major, minor, root, mountpoint, fstype, source) for each parsable mountinfo line."""
    for line in text.splitlines():
        left, sep, right = line.partition(" - ")
        if not sep:
            continue
        fields = left.split()
        tail = right.split()
        if len(fields) < 5 or len(tail) < 2:
            continue
        try:
            major, minor = (int(x) for x in fields[2].split(":"))
        except ValueError:
            continue
        yield (
            major,
            minor,
            _unescape_mountinfo(fields[3]),
            _unescape_mountinfo(fields[4]),
            tail[0],
            _unescape_mountinfo(tail[1]),
        )


def parse_mountinfo(text: str) -> list[LinuxMount]:
    """Return supported filesystems from /proc/self/mountinfo text, one per filesystem.

    ext4/XFS: bind mounts of a subdirectory are skipped (they show only part of the volume),
    and when a device is mounted more than once the shortest mountpoint is kept.

    btrfs: mounts are grouped by source device. A mount of the top-level subvolume (root "/")
    already contains every subvolume, so it is used alone; otherwise the shortest mountpoint is
    the primary and the other mounted subvolumes become `extra_mountpoints`.
    """
    by_device: dict[tuple[int, int], LinuxMount] = {}
    btrfs: dict[str, list[tuple[str, str, int, int]]] = {}
    for major, minor, root, mountpoint, fstype, source in _mountinfo_rows(text):
        if fstype not in SUPPORTED_FILESYSTEMS:
            continue
        if fstype == "btrfs":
            btrfs.setdefault(source, []).append((root, mountpoint, major, minor))
            continue
        if root != "/":
            continue
        mount = LinuxMount(mountpoint, source, fstype, major, minor)
        known = by_device.get((major, minor))
        if known is None or len(mount.mountpoint) < len(known.mountpoint):
            by_device[(major, minor)] = mount

    mounts = list(by_device.values())
    for source, rows in btrfs.items():
        by_root: dict[str, tuple[str, int, int]] = {}
        for root, mountpoint, major, minor in rows:
            known_row = by_root.get(root)
            if known_row is None or len(mountpoint) < len(known_row[0]):
                by_root[root] = (mountpoint, major, minor)
        if "/" in by_root:
            mountpoint, major, minor = by_root["/"]
            mounts.append(LinuxMount(mountpoint, source, "btrfs", major, minor))
            continue
        ordered = sorted(by_root.values(), key=lambda r: (len(r[0]), r[0]))
        primary = ordered[0]
        mounts.append(
            LinuxMount(
                primary[0],
                source,
                "btrfs",
                primary[1],
                primary[2],
                extra_mountpoints=tuple(r[0] for r in ordered[1:]),
                whole_filesystem=False,
            )
        )
    return sorted(mounts, key=lambda m: m.mountpoint)


def all_mountpoints() -> frozenset[str]:
    """Every mountpoint on the system, of any filesystem (used to stay inside one volume)."""
    if not IS_LINUX:
        return frozenset()
    try:
        text = _MOUNTINFO.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return frozenset()
    return frozenset(row[3] for row in _mountinfo_rows(text))


def _resolve_block_device(mount: LinuxMount) -> LinuxMount | None:
    """btrfs reports an anonymous device number in mountinfo: use the source device's instead."""
    if mount.filesystem != "btrfs":
        return mount
    try:
        rdev = os.stat(mount.device).st_rdev
    except OSError:
        return None
    if rdev == 0:
        return None
    return replace(mount, major=os.major(rdev), minor=os.minor(rdev))


def list_mounts() -> list[LinuxMount]:
    """Supported mounts on this system; empty when not on Linux or /proc is unavailable."""
    if not IS_LINUX:
        return []
    try:
        parsed = parse_mountinfo(_MOUNTINFO.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return []
    return [m for m in (_resolve_block_device(m) for m in parsed) if m is not None]


def _sys_block_dir(major: int, minor: int) -> Path | None:
    try:
        return (_SYS_DEV_BLOCK / f"{major}:{minor}").resolve(strict=True)
    except OSError:
        return None


def device_is_ssd(major: int, minor: int) -> bool | None:
    """True for a non-rotational device, False for a spinning disk, None when unknown.

    A partition has no queue/ directory of its own: its parent disk's is used.
    """
    base = _sys_block_dir(major, minor)
    if base is None:
        return None
    for candidate in (base / "queue" / "rotational", base.parent / "queue" / "rotational"):
        try:
            value = candidate.read_text().strip()
        except OSError:
            continue
        if value in ("0", "1"):
            return value == "0"
    return None


def device_size_bytes(major: int, minor: int) -> int | None:
    """Size of the block device in bytes (sysfs counts 512-byte sectors)."""
    base = _sys_block_dir(major, minor)
    if base is None:
        return None
    try:
        return int((base / "size").read_text().strip()) * 512
    except (OSError, ValueError):
        return None


def device_is_virtual(major: int, minor: int) -> bool:
    """True for device-mapper (LVM, LUKS), md RAID and loop devices.

    On these, a block address is a position in the virtual device, not on a platter.
    """
    base = _sys_block_dir(major, minor)
    if base is None:
        return False
    name = base.name if (base / "queue").exists() else base.parent.name
    return name.startswith(("dm-", "md", "loop"))


def fiemap_fd(fd: int) -> list[PhysicalExtent]:
    """Return the mapped extents of an open regular file, merged where physically contiguous.

    Extents without a real disk location (delayed allocation, inline data, tails) are left out.
    Does not pass FIEMAP_FLAG_SYNC, so no dirty data is flushed: the query changes nothing.
    """
    import fcntl  # Linux only; imported lazily so the module imports everywhere

    merged: list[PhysicalExtent] = []
    start = 0
    while True:
        buf = bytearray(_FIEMAP_HEADER.size + _FIEMAP_EXTENT.size * _FIEMAP_BATCH)
        _FIEMAP_HEADER.pack_into(buf, 0, start, _FIEMAP_MAX_LENGTH - start, 0, 0, _FIEMAP_BATCH, 0)
        fcntl.ioctl(fd, FS_IOC_FIEMAP, buf, True)
        mapped = _FIEMAP_HEADER.unpack_from(buf, 0)[3]
        if mapped == 0:
            return merged
        last_seen = False
        for i in range(mapped):
            logical, physical, length, _, _, flags, _, _, _ = _FIEMAP_EXTENT.unpack_from(
                buf, _FIEMAP_HEADER.size + i * _FIEMAP_EXTENT.size
            )
            start = logical + length
            last_seen = bool(flags & FIEMAP_EXTENT_LAST)
            if length == 0 or flags & _NO_PHYSICAL:
                continue
            kept = flags & _KEPT_FLAGS
            prev = merged[-1] if merged else None
            if (
                prev is not None
                and prev.flags == kept
                and not kept & FIEMAP_EXTENT_ENCODED  # compressed extents never form one run
                and prev.logical + prev.length == logical
                and prev.physical + prev.length == physical
            ):
                merged[-1] = PhysicalExtent(prev.logical, prev.physical, prev.length + length, kept)
            else:
                merged.append(PhysicalExtent(logical, physical, length, kept))
        if last_seen:
            return merged


def fiemap_path(path: str) -> list[PhysicalExtent]:
    """Open `path` read-only (never following a symlink) and return its FIEMAP extents."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    try:
        return fiemap_fd(fd)
    finally:
        os.close(fd)


def fiemap_supported_error(exc: OSError) -> bool:
    """True when the error means the filesystem itself does not support FIEMAP."""
    return exc.errno in (errno.EOPNOTSUPP, errno.ENOTTY)
