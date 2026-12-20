"""View-only backend for Linux ext4, XFS and btrfs volumes.

The map is built from each readable file's FIEMAP extents. Nothing is written: every move is
refused, and no block device is opened by this process, so ext4 and XFS need no root access.
btrfs reports logical addresses; they are translated to device offsets with the chunk map,
which is read once through pkexec (see linux_btrfs). On ext4/XFS, filesystem metadata (inode
tables, journal, allocation groups) is not in the map; on btrfs, metadata chunks are shown as
system areas. Files the user cannot read are listed as problems, and the used space the map
does not account for is logged after the scan.
"""

from __future__ import annotations

import errno
import os
import stat
import threading
import time

import numpy as np

from clustermap import linux_btrfs, linux_fs
from clustermap.disk_backend import DiskBackend, ScanProgressCallback
from clustermap.models import (
    DriveSummary,
    Extent,
    FileEntry,
    ProblematicFile,
    VolumeInfo,
    classify_file,
    posix_volume_path,
)

READ_ONLY_REASON = "Linux ext4/XFS/btrfs sürücüleri yalnızca görüntülenebilir; ClusterMap bu sürücülere yazmaz."

_PROGRESS_EVERY_FILES = 500
_BITMAP_EVERY_SECONDS = 1.5
_MEASURE_BYTES = 16 * 1024 * 1024


def list_linux_drives() -> list[DriveSummary]:
    """ext4/XFS/btrfs mounts as drive-selector entries (empty off Linux)."""
    drives: list[DriveSummary] = []
    for m in linux_fs.list_mounts():
        try:
            st = os.statvfs(m.mountpoint)
        except OSError:
            continue
        label = os.path.basename(m.device) or m.device
        if linux_fs.device_is_virtual(m.major, m.minor):
            label += " · sanal aygıt"
        unsupported = ""
        if m.filesystem == "btrfs":
            info = linux_btrfs.device_info(m.device)
            if info is not None and info.device_count > 1:
                unsupported = "çok aygıtlı btrfs desteklenmiyor"
            if m.extra_mountpoints:
                label += f" · {1 + len(m.extra_mountpoints)} subvolume"
        drives.append(
            DriveSummary(
                drive_letter=m.mountpoint,
                label=label,
                filesystem=m.filesystem,
                total_bytes=st.f_blocks * st.f_frsize,
                free_bytes=st.f_bavail * st.f_frsize,
                is_ssd=linux_fs.device_is_ssd(m.major, m.minor),
                backend_kind="linux",
                unsupported_reason=unsupported,
            )
        )
    return drives


def _set_bit_range(bits: np.ndarray, start: int, length: int) -> None:
    """Set `length` bits from `start` in a little-endian packed bitmap (bit i = byte i//8, bit i%8)."""
    end = min(start + length, bits.size * 8)
    if start >= end:
        return
    first_byte, last_byte = start // 8, (end - 1) // 8
    head = (0xFF << (start % 8)) & 0xFF
    tail = 0xFF >> (7 - ((end - 1) % 8))
    if first_byte == last_byte:
        bits[first_byte] |= head & tail
        return
    bits[first_byte] |= head
    bits[first_byte + 1 : last_byte] = 0xFF
    bits[last_byte] |= tail


class LinuxReadOnlyBackend(DiskBackend):
    """Scan an ext4/XFS mount through FIEMAP; refuse every operation that would write."""

    def __init__(self, mountpoint: str) -> None:
        self._mountpoint = mountpoint
        self._volume_info: VolumeInfo | None = None
        self._files: list[FileEntry] = []
        self._problematic: list[ProblematicFile] = []
        self._bitmap = np.zeros(0, dtype=np.uint8)
        self._lock = threading.RLock()
        self.unmapped_used_bytes = 0  # used space no readable file accounts for (metadata, unreadable files)
        self.shared_bytes = 0  # btrfs: bytes in extents also used by another file (snapshots, reflinks)
        self.compressed_files = 0
        self.skipped_subvolumes: list[str] = []

    @property
    def volume_info(self) -> VolumeInfo | None:
        return self._volume_info

    @property
    def files(self) -> list[FileEntry]:
        return self._files

    @property
    def problematic_files(self) -> list[ProblematicFile]:
        return self._problematic

    def _find_mount(self) -> linux_fs.LinuxMount:
        for m in linux_fs.list_mounts():
            if m.mountpoint == self._mountpoint:
                return m
        raise OSError(errno.ENOENT, f"{self._mountpoint} artık bağlı bir ext4/XFS/btrfs dosya sistemi değil.")

    def _build_volume_info(self, mount: linux_fs.LinuxMount) -> VolumeInfo:
        st = os.statvfs(self._mountpoint)
        block = st.f_bsize or st.f_frsize
        device_bytes = linux_fs.device_size_bytes(mount.major, mount.minor) or st.f_blocks * st.f_frsize
        return VolumeInfo(
            drive_letter=self._mountpoint,
            label=os.path.basename(mount.device) or mount.device,
            filesystem=mount.filesystem,
            total_bytes=device_bytes,
            free_bytes=st.f_bavail * st.f_frsize,
            bytes_per_cluster=block,
            total_clusters=max(1, device_bytes // block),
            is_ssd=linux_fs.device_is_ssd(mount.major, mount.minor),
            is_simulated=False,
            is_read_only=True,
        )

    def _volume_path(self, root: str, rel: str) -> str:
        """Path stored for `rel` under scan root `root`, keeping folders grouped below the volume."""
        primary = self._mountpoint
        if root == primary:
            return posix_volume_path(primary, rel)
        full = os.path.join(root, rel)
        if primary == "/":
            return full
        prefix = primary.rstrip("/") + "/"
        if full.startswith(prefix):
            return posix_volume_path(primary, full[len(prefix) :])
        return full

    def _metadata_entries(self, chunk_map: linux_btrfs.ChunkMap, block: int, first_id: int) -> list[FileEntry]:
        """btrfs metadata and system chunks as immovable system entries, like NTFS's $MFT."""
        names = {"METADATA": "[btrfs meta veri]", "SYSTEM": "[btrfs sistem]"}
        by_kind: dict[str, list[Extent]] = {}
        for kind, offset, length in chunk_map.metadata_stripes():
            label = names.get(kind.split("+")[0], f"[btrfs {kind.lower()}]")
            by_kind.setdefault(label, []).append(Extent(vcn=0, lcn=offset // block, length=-(-length // block)))
        entries: list[FileEntry] = []
        for label, extents in by_kind.items():
            extents.sort(key=lambda e: e.lcn)
            vcn = 0
            for e in extents:
                e.vcn = vcn
                vcn += e.length
            entries.append(
                FileEntry(
                    file_id=first_id + len(entries),
                    path=posix_volume_path(self._mountpoint, label),
                    name=label,
                    size_bytes=vcn * block,
                    cluster_count=vcn,
                    extents=extents,
                    group=classify_file(label, is_system=True),
                    is_system=True,
                    lock_reason="btrfs meta veri bölgesi (chunk); dosya değildir.",
                )
            )
        return entries

    def scan(
        self,
        progress_cb: ScanProgressCallback | None = None,
        cancel_event: threading.Event | None = None,
    ) -> VolumeInfo:
        mount = self._find_mount()
        vinfo = self._build_volume_info(mount)
        block = vinfo.bytes_per_cluster
        bits = np.zeros((vinfo.total_clusters + 7) // 8, dtype=np.uint8)
        files: list[FileEntry] = []
        problematic: list[ProblematicFile] = []
        is_btrfs = mount.filesystem == "btrfs"

        with self._lock:
            self._volume_info = vinfo
            self._bitmap = bits

        chunk_map: linux_btrfs.ChunkMap | None = None
        if is_btrfs:
            if progress_cb:
                progress_cb(
                    0, 0, f"{self._mountpoint}: btrfs chunk tablosu okunuyor (yetki penceresi açılabilir)…", vinfo, None
                )
            try:
                chunk_map = linux_btrfs.read_chunk_map(mount.device)
            except ValueError as exc:
                raise OSError(errno.EOPNOTSUPP, str(exc)) from exc
            for entry in self._metadata_entries(chunk_map, block, first_id=0):
                for e in entry.extents:
                    _set_bit_range(bits, e.lcn, e.length)
                files.append(entry)

        st = os.statvfs(self._mountpoint)
        estimated_files = max(0, st.f_files - st.f_ffree) if not is_btrfs else 0
        if progress_cb:
            progress_cb(0, estimated_files, f"{self._mountpoint} (FIEMAP taraması başlıyor…)", vinfo, bits.tobytes())

        def record(path: str, exc: OSError, size: int = 0) -> None:
            code = errno.errorcode.get(exc.errno or 0, "OSERROR")
            problematic.append(
                ProblematicFile(
                    path=path,
                    size_bytes=size,
                    fragments=0,
                    win32_error=exc.errno or 0,
                    reason_code=f"LINUX_{code}",
                    reason_detail=exc.strerror or str(exc),
                )
            )

        def to_extents(phys: list[linux_fs.PhysicalExtent]) -> list[Extent]:
            out: list[Extent] = []
            for p in phys:
                runs = chunk_map.map_range(p.physical, p.length) if chunk_map else [(p.physical, p.length)]
                vcn = p.logical // block
                for dev_off, length in runs:
                    lcn, n = dev_off // block, -(-length // block)
                    prev = out[-1] if out else None
                    if prev is not None and prev.vcn + prev.length == vcn and prev.lcn + prev.length == lcn:
                        prev.length += n
                    else:
                        out.append(Extent(vcn=vcn, lcn=lcn, length=n))
                    vcn += n
            return out

        roots = mount.scan_roots
        other_mounts = linux_fs.all_mountpoints() - set(roots)
        skipped_subvolumes: list[str] = []
        shared_bytes = 0
        compressed_files = 0
        scanned = 0
        last_bitmap_emit = time.monotonic()
        for root in roots:
            try:
                root_dev = os.lstat(root).st_dev
            except OSError as exc:
                record(root, exc)
                continue
            stack = [("", root_dev)]
            while stack:
                if cancel_event is not None and cancel_event.is_set():
                    break
                rel_dir, dir_dev = stack.pop()
                abs_dir = os.path.join(root, rel_dir) if rel_dir else root
                try:
                    entries = list(os.scandir(abs_dir))
                except OSError as exc:
                    record(self._volume_path(root, rel_dir), exc)
                    continue
                for entry in entries:
                    rel = f"{rel_dir}/{entry.name}" if rel_dir else entry.name
                    try:
                        est = entry.stat(follow_symlinks=False)
                    except OSError as exc:
                        record(self._volume_path(root, rel), exc)
                        continue
                    if stat.S_ISDIR(est.st_mode):
                        if entry.path in other_mounts:
                            continue
                        if est.st_dev != dir_dev:
                            if not is_btrfs:
                                continue
                            if not mount.whole_filesystem:
                                # A nested subvolume or snapshot that is not mounted: scanning
                                # every snapshot would repeat the same files many times
                                skipped_subvolumes.append(entry.path)
                                continue
                        stack.append((rel, est.st_dev))
                        continue
                    if not stat.S_ISREG(est.st_mode) or est.st_size == 0:
                        continue
                    vpath = self._volume_path(root, rel)
                    try:
                        phys = linux_fs.fiemap_path(entry.path)
                    except OSError as exc:
                        if linux_fs.fiemap_supported_error(exc):
                            raise OSError(exc.errno, f"{self._mountpoint}: dosya sistemi FIEMAP desteklemiyor.") from exc
                        record(vpath, exc, est.st_size)
                        continue
                    extents = to_extents(phys)
                    if not extents:
                        continue  # inline or not yet allocated: occupies no block of its own
                    for e in extents:
                        _set_bit_range(bits, e.lcn, e.length)
                    shared_bytes += sum(p.length for p in phys if p.shared)
                    compressed = any(p.compressed for p in phys)
                    compressed_files += compressed
                    files.append(
                        FileEntry(
                            file_id=len(files),
                            path=vpath,
                            name=entry.name,
                            size_bytes=est.st_size,
                            cluster_count=sum(e.length for e in extents),
                            extents=extents,
                            group=classify_file(vpath),
                            min_fragments=(
                                linux_btrfs.min_extent_count(est.st_size, compressed=compressed) if is_btrfs else 1
                            ),
                        )
                    )
                    scanned += 1
                    if progress_cb and scanned % _PROGRESS_EVERY_FILES == 0:
                        now = time.monotonic()
                        bm = None
                        if now - last_bitmap_emit >= _BITMAP_EVERY_SECONDS:
                            bm, last_bitmap_emit = bits.tobytes(), now
                        progress_cb(scanned, max(estimated_files, scanned), vpath, vinfo if bm else None, bm)

        used_bytes = (st.f_blocks - st.f_bfree) * st.f_frsize
        mapped_bytes = int(np.unpackbits(bits).sum()) * block
        with self._lock:
            self._files = files
            self._problematic = problematic
            self.unmapped_used_bytes = max(0, used_bytes - mapped_bytes)
            self.shared_bytes = shared_bytes
            self.compressed_files = compressed_files
            self.skipped_subvolumes = skipped_subvolumes
        if progress_cb and not (cancel_event is not None and cancel_event.is_set()):
            progress_cb(scanned, scanned, f"{self._mountpoint} taraması tamamlandı", vinfo, bits.tobytes())
        return vinfo

    def get_bitmap_bytes(self) -> bytes:
        with self._lock:
            return self._bitmap.tobytes()

    def _refuse(self, file_entry: FileEntry) -> tuple[bool, ProblematicFile | None]:
        return (
            False,
            ProblematicFile(
                path=file_entry.path,
                size_bytes=file_entry.size_bytes,
                fragments=file_entry.fragment_count,
                win32_error=errno.EROFS,
                reason_code="SALT_OKUNUR",
                reason_detail=READ_ONLY_REASON,
                lcn_start=file_entry.start_lcn,
            ),
        )

    def move_file_to_lcn(self, file_entry: FileEntry, target_lcn: int) -> tuple[bool, ProblematicFile | None]:
        return self._refuse(file_entry)

    def move_file_vcn_slice(
        self,
        file_entry: FileEntry,
        start_vcn: int,
        cluster_count: int,
        target_lcn: int,
    ) -> tuple[bool, ProblematicFile | None]:
        return self._refuse(file_entry)

    def empty_recycle_bin(self) -> tuple[bool, str]:
        return (False, READ_ONLY_REASON)

    def measure_read_speed(self, file_entry: FileEntry) -> float | None:
        """Read up to 16 MB of the file after dropping it from the page cache; None if unreadable."""
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC
        try:
            # O_NOATIME keeps even the access time unchanged; only the file's owner may use it
            fd = os.open(file_entry.path, flags | os.O_NOATIME)
        except PermissionError:
            try:
                fd = os.open(file_entry.path, flags)
            except OSError:
                return None
        except OSError:
            return None
        try:
            # Asks the kernel to forget cached pages of this file; it writes nothing to disk.
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
            read = 0
            t0 = time.perf_counter()
            while read < _MEASURE_BYTES:
                chunk = os.read(fd, 1024 * 1024)
                if not chunk:
                    break
                read += len(chunk)
            elapsed = time.perf_counter() - t0
        except OSError:
            return None
        finally:
            os.close(fd)
        if read == 0 or elapsed <= 0:
            return None
        return (read / (1024 * 1024)) / elapsed
