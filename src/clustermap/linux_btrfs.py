"""btrfs chunk map: translate btrfs logical addresses (what FIEMAP returns) to device offsets.

btrfs stores data in chunks: each covers a range of the filesystem's logical address space
and is placed at one or more offsets on the devices (two for DUP). The mapping lives in the
chunk tree, which only root can read. It is read once per scan with
`pkexec btrfs inspect-internal dump-tree -t chunk <device>`, which only reads the device,
and cached until the filesystem allocates or frees a chunk.
"""

from __future__ import annotations

import bisect
import contextlib
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

_SYS_FS_BTRFS = Path("/sys/fs/btrfs")

_CHUNK_KEY = re.compile(r"key \(FIRST_CHUNK_TREE CHUNK_ITEM (\d+)\)")
_CHUNK_BODY = re.compile(r"length (\d+) owner \d+ stripe_len \d+ type ([A-Za-z0-9|]+)")
_STRIPE = re.compile(r"stripe \d+ devid (\d+) offset (\d+)")

# Profiles whose first stripe holds the whole chunk contiguously
_CONTIGUOUS_PROFILES = frozenset({"single", "DUP", "RAID1", "RAID1C3", "RAID1C4"})

PKEXEC_TIMEOUT_S = 300

# fs/btrfs/ctree.h BTRFS_MAX_EXTENT_SIZE and fs/btrfs/compression.h BTRFS_MAX_UNCOMPRESSED:
# btrfs never writes a longer extent, so a large file always spans several of them.
BTRFS_MAX_EXTENT_SIZE = 128 * 1024 * 1024
BTRFS_MAX_UNCOMPRESSED = 128 * 1024


@dataclass(frozen=True, slots=True)
class Chunk:
    logical: int
    length: int
    kind: str  # DATA, METADATA, SYSTEM (or a combination such as DATA+METADATA for mixed groups)
    profile: str
    stripes: tuple[tuple[int, int], ...]  # (devid, device offset)


def parse_chunk_tree(text: str) -> list[Chunk]:
    """Parse `btrfs inspect-internal dump-tree -t chunk` output into chunks, by logical start."""
    chunks: list[Chunk] = []
    current: dict | None = None

    def flush() -> None:
        if current and current.get("length"):
            chunks.append(
                Chunk(
                    logical=current["logical"],
                    length=current["length"],
                    kind=current["kind"],
                    profile=current["profile"],
                    stripes=tuple(current["stripes"]),
                )
            )

    for line in text.splitlines():
        key = _CHUNK_KEY.search(line)
        if key:
            flush()
            current = {"logical": int(key.group(1)), "length": 0, "stripes": []}
            continue
        if current is None:
            continue
        if line.lstrip().startswith("item "):
            flush()
            current = None
            continue
        body = _CHUNK_BODY.search(line)
        if body:
            current["length"] = int(body.group(1))
            parts = body.group(2).split("|")
            current["kind"] = "+".join(p for p in parts if p in ("DATA", "METADATA", "SYSTEM")) or "DATA"
            profiles = [p for p in parts if p not in ("DATA", "METADATA", "SYSTEM")]
            current["profile"] = profiles[0] if profiles else "single"
            continue
        stripe = _STRIPE.search(line)
        if stripe:
            current["stripes"].append((int(stripe.group(1)), int(stripe.group(2))))
    flush()
    return sorted(chunks, key=lambda c: c.logical)


class ChunkMap:
    """Logical-to-device translation for a single-device btrfs filesystem."""

    def __init__(self, chunks: list[Chunk]) -> None:
        devids = {devid for c in chunks for devid, _ in c.stripes}
        if len(devids) > 1:
            raise ValueError("btrfs dosya sistemi birden fazla aygıta yayılıyor; desteklenmiyor.")
        striped = sorted({c.profile for c in chunks if c.profile not in _CONTIGUOUS_PROFILES})
        if striped:
            raise ValueError(f"btrfs {', '.join(striped)} profili (şeritli) desteklenmiyor.")
        self.chunks = sorted(chunks, key=lambda c: c.logical)
        self._starts = [c.logical for c in self.chunks]

    def map_range(self, logical: int, length: int) -> list[tuple[int, int]]:
        """Device (offset, length) runs for a logical range; parts outside known chunks are dropped.

        Mirrored profiles (DUP, RAID1) keep two or more copies: the first stripe is used.
        """
        out: list[tuple[int, int]] = []
        pos, end = logical, logical + length
        i = bisect.bisect_right(self._starts, pos) - 1
        if i < 0:
            i = 0
        while pos < end and i < len(self.chunks):
            c = self.chunks[i]
            c_end = c.logical + c.length
            if pos < c.logical:
                pos = c.logical
                continue
            if pos >= c_end:
                i += 1
                continue
            run_end = min(end, c_end)
            out.append((c.stripes[0][1] + (pos - c.logical), run_end - pos))
            pos = run_end
            i += 1
        return out

    def metadata_stripes(self) -> list[tuple[str, int, int]]:
        """(kind, device offset, length) for every copy of every metadata and system chunk."""
        return [
            (c.kind, offset, c.length)
            for c in self.chunks
            if c.kind != "DATA"
            for _, offset in c.stripes
        ]


@dataclass(frozen=True, slots=True)
class BtrfsDeviceInfo:
    uuid: str
    device_count: int
    allocated_bytes: int  # sum of chunk allocations; changes when chunks are added or removed


def device_info(device: str) -> BtrfsDeviceInfo | None:
    """Filesystem UUID, member count and allocation total from sysfs (no privileges needed)."""
    try:
        kname = Path(device).resolve().name
    except OSError:
        return None
    try:
        fs_dirs = list(_SYS_FS_BTRFS.iterdir())
    except OSError:
        return None
    for fs_dir in fs_dirs:
        devices = fs_dir / "devices"
        if not (devices / kname).exists():
            continue
        try:
            count = sum(1 for _ in devices.iterdir())
        except OSError:
            count = 1
        allocated = 0
        for kind in ("data", "metadata", "system", "mixed"):
            with contextlib.suppress(OSError, ValueError):
                allocated += int((fs_dir / "allocation" / kind / "total_bytes").read_text().strip())
        return BtrfsDeviceInfo(uuid=fs_dir.name, device_count=count, allocated_bytes=allocated)
    return None


_cache: dict[tuple[str, int], ChunkMap] = {}


def read_chunk_map(device: str) -> ChunkMap:
    """Read the chunk tree of `device` through pkexec (a polkit password prompt may appear).

    Cached per device until sysfs reports a different allocation total.
    """
    info = device_info(device)
    key = (device, info.allocated_bytes if info else -1)
    cached = _cache.get(key)
    if cached is not None:
        return cached

    btrfs = shutil.which("btrfs")
    pkexec = shutil.which("pkexec")
    if btrfs is None:
        raise OSError("btrfs-progs kurulu değil: 'btrfs' komutu bulunamadı.")
    if pkexec is None:
        raise OSError("pkexec bulunamadı: btrfs chunk tablosu yetki olmadan okunamaz.")
    result = subprocess.run(
        [pkexec, btrfs, "inspect-internal", "dump-tree", "-t", "chunk", device],
        capture_output=True,
        text=True,
        timeout=PKEXEC_TIMEOUT_S,
        check=False,
    )
    if result.returncode in (126, 127):
        raise PermissionError("btrfs chunk tablosunu okuma yetkisi verilmedi (parola penceresi kapatıldı).")
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip().splitlines()
        raise OSError(f"btrfs chunk tablosu okunamadı: {detail[-1] if detail else result.returncode}")
    chunk_map = ChunkMap(parse_chunk_tree(result.stdout))
    if not chunk_map.chunks:
        raise OSError("btrfs chunk tablosu boş döndü.")
    for stale in [k for k in _cache if k[0] == device]:
        del _cache[stale]
    _cache[key] = chunk_map
    return chunk_map


def min_extent_count(size_bytes: int, *, compressed: bool) -> int:
    """Fewest extents btrfs can store a file of `size_bytes` in; defrag cannot go below it."""
    cap = BTRFS_MAX_UNCOMPRESSED if compressed else BTRFS_MAX_EXTENT_SIZE
    return max(1, -(-size_bytes // cap))
