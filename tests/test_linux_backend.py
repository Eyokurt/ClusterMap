"""View-only Linux ext4/XFS backend: mount discovery, FIEMAP mapping, refusal of every write."""

from __future__ import annotations

import errno
import itertools
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
import pytest
from PySide6.QtWidgets import QApplication, QMessageBox

from clustermap import linux_backend, linux_btrfs, linux_fs
from clustermap.linux_backend import LinuxReadOnlyBackend, _set_bit_range
from clustermap.linux_fs import LinuxMount, PhysicalExtent
from clustermap.models import DriveSummary, build_top_folder_stats, display_path, posix_volume_path
from conftest import linux_only

BLOCK = 4096


def test_set_bit_range_matches_unpacked_reference() -> None:
    rng = np.random.default_rng(7)
    total = 1000
    packed = np.zeros((total + 7) // 8, dtype=np.uint8)
    expected = np.zeros(total, dtype=bool)
    for _ in range(200):
        start = int(rng.integers(0, total + 20))
        length = int(rng.integers(0, 40))
        _set_bit_range(packed, start, length)
        expected[start : start + length] = True
    got = np.unpackbits(packed, bitorder="little")[:total].astype(bool)
    assert np.array_equal(got, expected)


def test_parse_mountinfo_keeps_whole_ext4_and_xfs_volumes() -> None:
    text = "\n".join(
        [
            r"36 25 8:18 / /mnt/my\040data rw,relatime shared:1 - ext4 /dev/sdb2 rw",
            "37 25 8:18 / /data rw - ext4 /dev/sdb2 rw",  # same device again: shortest path wins
            "38 25 8:19 /sub /bind rw - xfs /dev/sdb3 rw",  # bind of a subdirectory: skipped
            "39 25 8:20 / /srv rw - xfs /dev/sdb4 rw",
            "40 25 0:51 / / rw - vfat /dev/sda1 rw",
            "garbage line",
        ]
    )
    mounts = linux_fs.parse_mountinfo(text)
    assert [(m.mountpoint, m.device, m.filesystem, m.major, m.minor) for m in mounts] == [
        ("/data", "/dev/sdb2", "ext4", 8, 18),
        ("/srv", "/dev/sdb4", "xfs", 8, 20),
    ]
    escaped = linux_fs.parse_mountinfo(r"36 25 8:18 / /mnt/my\040data rw - ext4 /dev/sdb2 rw")
    assert escaped[0].mountpoint == "/mnt/my data"


def test_parse_mountinfo_groups_btrfs_subvolumes() -> None:
    text = "\n".join(
        [
            # Only subvolumes mounted: "/" is primary, the rest are scanned with it
            "50 1 0:32 /@ / rw - btrfs /dev/nvme1n1p2 rw,subvolid=256",
            "51 50 0:32 /@home /home rw - btrfs /dev/nvme1n1p2 rw,subvolid=257",
            "52 50 0:32 /@log /var/log rw - btrfs /dev/nvme1n1p2 rw,subvolid=258",
            "53 50 0:32 /@home /srv/home-again rw - btrfs /dev/nvme1n1p2 rw,subvolid=257",
            # Top-level subvolume mounted: it already contains every subvolume
            "60 1 0:59 / /mnt/hdd rw - btrfs /dev/sdb2 rw,subvolid=5",
            "61 1 0:59 /data /mnt/data rw - btrfs /dev/sdb2 rw,subvolid=300",
        ]
    )
    by_dev = {m.device: m for m in linux_fs.parse_mountinfo(text)}
    root = by_dev["/dev/nvme1n1p2"]
    assert root.mountpoint == "/" and root.filesystem == "btrfs"
    assert root.extra_mountpoints == ("/home", "/var/log")  # @home once, at its shortest mountpoint
    assert not root.whole_filesystem
    hdd = by_dev["/dev/sdb2"]
    assert hdd.mountpoint == "/mnt/hdd" and hdd.extra_mountpoints == () and hdd.whole_filesystem


# Trimmed from `btrfs inspect-internal dump-tree -t chunk` (btrfs-progs 7.3) on a mkfs.btrfs image
CHUNK_TREE = """chunk tree
leaf 22020096 items 9 free space 15256 generation 9 owner CHUNK_TREE
\titem 0 key (DEV_ITEMS DEV_ITEM 1) itemoff 16185 itemsize 98
\t\tdevid 1 total_bytes 536870912 bytes_used 134217728
\titem 1 key (FIRST_CHUNK_TREE CHUNK_ITEM 13631488) itemoff 16105 itemsize 80
\t\tlength 8388608 owner 2 stripe_len 65536 type DATA|single
\t\tio_align 65536 io_width 65536 sector_size 4096
\t\tnum_stripes 1 sub_stripes 1
\t\t\tstripe 0 devid 1 offset 13631488
\t\t\tdev_uuid 2730e83e-384c-48f4-9ca9-15cb1dfe51e4
\titem 2 key (FIRST_CHUNK_TREE CHUNK_ITEM 22020096) itemoff 15993 itemsize 112
\t\tlength 8388608 owner 2 stripe_len 65536 type SYSTEM|DUP
\t\tnum_stripes 2 sub_stripes 1
\t\t\tstripe 0 devid 1 offset 22020096
\t\t\tstripe 1 devid 1 offset 30408704
\titem 3 key (FIRST_CHUNK_TREE CHUNK_ITEM 30408704) itemoff 15881 itemsize 112
\t\tlength 33554432 owner 2 stripe_len 65536 type METADATA|DUP
\t\tnum_stripes 2 sub_stripes 1
\t\t\tstripe 0 devid 1 offset 38797312
\t\t\tstripe 1 devid 1 offset 72351744
\titem 4 key (FIRST_CHUNK_TREE CHUNK_ITEM 63963136) itemoff 15801 itemsize 80
\t\tlength 8388608 owner 2 stripe_len 65536 type DATA|single
\t\tnum_stripes 1 sub_stripes 1
\t\t\tstripe 0 devid 1 offset 105906176
"""


def test_parse_chunk_tree_reads_kind_profile_and_stripes() -> None:
    chunks = linux_btrfs.parse_chunk_tree(CHUNK_TREE)
    assert [(c.logical, c.length, c.kind, c.profile, c.stripes) for c in chunks] == [
        (13631488, 8388608, "DATA", "single", ((1, 13631488),)),
        (22020096, 8388608, "SYSTEM", "DUP", ((1, 22020096), (1, 30408704))),
        (30408704, 33554432, "METADATA", "DUP", ((1, 38797312), (1, 72351744))),
        (63963136, 8388608, "DATA", "single", ((1, 105906176),)),
    ]


def test_chunk_map_translates_and_splits_at_chunk_boundaries() -> None:
    cmap = linux_btrfs.ChunkMap(linux_btrfs.parse_chunk_tree(CHUNK_TREE))
    # Inside one chunk: offset is kept relative to the chunk start
    assert cmap.map_range(63963136 + 4096, 8192) == [(105906176 + 4096, 8192)]
    # Crossing from the METADATA chunk into the next DATA chunk: two device runs
    assert cmap.map_range(63963136 - 4096, 8192) == [(38797312 + 33554432 - 4096, 4096), (105906176, 4096)]
    assert cmap.map_range(0, 4096) == []
    # DUP metadata: both copies occupy the disk
    assert sorted(off for _, off, _ in cmap.metadata_stripes()) == [22020096, 30408704, 38797312, 72351744]


def test_chunk_map_refuses_striped_and_multi_device_layouts() -> None:
    raid0 = linux_btrfs.Chunk(0, 1 << 20, "DATA", "RAID0", ((1, 0), (1, 1 << 20)))
    with pytest.raises(ValueError, match="RAID0"):
        linux_btrfs.ChunkMap([raid0])
    two_devices = linux_btrfs.Chunk(0, 1 << 20, "DATA", "RAID1", ((1, 0), (2, 0)))
    with pytest.raises(ValueError, match="birden fazla aygıt"):
        linux_btrfs.ChunkMap([two_devices])


def test_posix_volume_paths_group_by_folder_below_the_mount() -> None:
    files_paths = [
        posix_volume_path("/home", "user/Videos/a.mp4"),
        posix_volume_path("/home", "user/b.txt"),
        posix_volume_path("/home", "guest/c.txt"),
        posix_volume_path("/", "usr/bin/ls"),
    ]
    assert files_paths[0] == "/home/./user/Videos/a.mp4"
    assert files_paths[3] == "/usr/bin/ls"
    # The marker is a no-op for the OS: the path still names the same file
    assert os.path.normpath(files_paths[0]) == "/home/user/Videos/a.mp4"
    assert display_path(files_paths[0]) == "/home/user/Videos/a.mp4"
    assert display_path("C:\\Games\\a.bin") == "C:\\Games\\a.bin"


@pytest.fixture()
def fake_volume(tmp_path, monkeypatch):
    """A directory tree presented as an ext4 mount, with FIEMAP answered from a table."""
    root = tmp_path / "vol"
    (root / "Games" / "Big").mkdir(parents=True)
    (root / "Docs").mkdir()
    (root / "Games" / "Big" / "data.pak").write_bytes(b"x" * (3 * BLOCK))
    (root / "Docs" / "a.txt").write_bytes(b"y" * 100)
    (root / "Docs" / "secret.txt").write_bytes(b"z" * 10)
    (root / "Docs" / "inline.txt").write_bytes(b"i")
    (root / "empty.txt").write_bytes(b"")
    os.symlink(root / "Docs" / "a.txt", root / "link.txt")

    layout = {
        "data.pak": [PhysicalExtent(0, 100 * BLOCK, 2 * BLOCK), PhysicalExtent(2 * BLOCK, 500 * BLOCK, BLOCK)],
        "a.txt": [PhysicalExtent(0, 40 * BLOCK, 100)],
        "inline.txt": [],  # stored inside the inode: no block of its own
    }

    def fake_fiemap(path: str) -> list[PhysicalExtent]:
        name = os.path.basename(path)
        if name == "secret.txt":
            raise PermissionError(errno.EACCES, "Permission denied")
        return layout[name]

    st = os.stat(root)
    mount = LinuxMount(str(root), "/dev/fake1", "ext4", os.major(st.st_dev), os.minor(st.st_dev))
    monkeypatch.setattr(linux_fs, "list_mounts", lambda: [mount])
    monkeypatch.setattr(linux_fs, "fiemap_path", fake_fiemap)
    monkeypatch.setattr(linux_fs, "device_size_bytes", lambda major, minor: 1024 * BLOCK)
    return root


@linux_only
def test_scan_maps_readable_files_and_records_unreadable_ones(fake_volume) -> None:
    backend = LinuxReadOnlyBackend(str(fake_volume))
    progress: list[str] = []
    vinfo = backend.scan(progress_cb=lambda cur, tot, path, vi, bm: progress.append(path))

    assert vinfo.is_read_only and not vinfo.is_simulated
    assert vinfo.filesystem == "ext4"
    assert vinfo.total_clusters == 1024 and vinfo.bytes_per_cluster > 0

    by_name = {f.name: f for f in backend.files}
    assert set(by_name) == {"data.pak", "a.txt"}  # no symlink, empty or inline file
    big = by_name["data.pak"]
    block = vinfo.bytes_per_cluster
    assert [(e.vcn, e.lcn, e.length) for e in big.extents] == [
        (0, 100 * BLOCK // block, 2 * BLOCK // block),
        (2 * BLOCK // block, 500 * BLOCK // block, BLOCK // block),
    ]
    assert big.is_fragmented
    assert by_name["a.txt"].cluster_count == 1  # 100 bytes still take one block
    assert big.path == posix_volume_path(str(fake_volume), "Games/Big/data.pak")

    probs = backend.problematic_files
    assert [os.path.basename(p.path) for p in probs] == ["secret.txt"]
    assert probs[0].reason_code == "LINUX_EACCES"

    bits = np.unpackbits(np.frombuffer(backend.get_bitmap_bytes(), np.uint8), bitorder="little")
    used = sum(f.cluster_count for f in backend.files)
    assert int(bits[: vinfo.total_clusters].sum()) == used
    assert bits[100 * BLOCK // block] == 1 and bits[0] == 0

    stats = {s.display_name: s.file_count for s in build_top_folder_stats(backend.files)}
    assert stats == {"Games": 1, "Docs": 1}
    assert progress and "tamamlandı" in progress[-1]


@linux_only
def test_every_write_is_refused(fake_volume) -> None:
    backend = LinuxReadOnlyBackend(str(fake_volume))
    backend.scan()
    f = backend.files[0]
    for ok, prob in (
        backend.move_file_to_lcn(f, 0),
        backend.move_file_vcn_slice(f, 0, 1, 0),
    ):
        assert ok is False and prob is not None
        assert prob.reason_code == "SALT_OKUNUR" and prob.win32_error == errno.EROFS
    ok, detail = backend.empty_recycle_bin()
    assert ok is False and "yalnızca görüntülenebilir" in detail


@linux_only
def test_filesystem_without_fiemap_fails_with_a_clear_error(fake_volume, monkeypatch) -> None:
    def unsupported(path: str) -> list[PhysicalExtent]:
        raise OSError(errno.EOPNOTSUPP, "Operation not supported")

    monkeypatch.setattr(linux_fs, "fiemap_path", unsupported)
    with pytest.raises(OSError, match="FIEMAP desteklemiyor"):
        LinuxReadOnlyBackend(str(fake_volume)).scan()


def test_unmounted_volume_fails_with_a_clear_error(monkeypatch) -> None:
    monkeypatch.setattr(linux_fs, "list_mounts", lambda: [])
    with pytest.raises(OSError, match="artık bağlı"):
        LinuxReadOnlyBackend("/nowhere").scan()


@linux_only
def test_list_linux_drives_reports_type_and_view_only(fake_volume, monkeypatch) -> None:
    monkeypatch.setattr(linux_fs, "device_is_ssd", lambda major, minor: False)
    monkeypatch.setattr(linux_fs, "device_is_virtual", lambda major, minor: False)
    (drive,) = linux_backend.list_linux_drives()
    assert drive.drive_letter == str(fake_volume)
    assert drive.is_linux and drive.is_supported and not drive.is_ntfs
    assert drive.kind_label == "HDD"
    assert drive.total_bytes > 0


@pytest.fixture()
def win():
    from clustermap.ui.main_window import MainWindow

    app = QApplication.instance() or QApplication([])
    w = MainWindow()
    yield w
    w.close()
    app.processEvents()


@linux_only
def test_ui_lists_linux_drive_and_refuses_writes(win, fake_volume, monkeypatch) -> None:
    from clustermap.ui import main_window

    drive = DriveSummary(str(fake_volume), "fake1", "ext4", 10**9, 10**8, is_ssd=False, backend_kind="linux")
    monkeypatch.setattr(main_window, "list_linux_drives", lambda: [drive])
    monkeypatch.setattr(main_window.win32_api, "IS_WINDOWS", False)
    win._populate_drives()

    idx = next(i for i in range(win._drive_combo.count()) if win._drive_combo.itemData(i) == drive)
    assert "yalnızca görüntüleme" in win._drive_combo.itemText(idx)
    assert win._drive_combo.model().item(idx).isEnabled()

    backend = win._make_backend(drive)
    assert isinstance(backend, LinuxReadOnlyBackend)
    backend.scan()
    win._backend = backend
    win._scan_complete = True
    win._update_controls()
    # Viewing stays available; every control that would write is disabled up front
    assert win._preview_btn.isEnabled()
    assert not win._defrag_btn.isEnabled()
    assert not win._recycle_btn.isEnabled()

    infos: list[str] = []
    monkeypatch.setattr(QMessageBox, "information", lambda _p, _t, text, *a, **k: infos.append(text))
    win._readonly_btn.setChecked(False)  # even with the read-only switch off
    assert win._write_allowed("Optimizasyon") is False
    assert infos and "yalnızca görüntülenebilir" in infos[0]


@linux_only
def test_real_fiemap_on_a_repository_file() -> None:
    path = os.path.abspath(__file__)
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)  # a freshly written file may still be in delayed allocation
    finally:
        os.close(fd)
    try:
        extents = linux_fs.fiemap_path(path)
    except OSError as exc:
        if linux_fs.fiemap_supported_error(exc):
            pytest.skip("the filesystem holding the checkout does not support FIEMAP")
        raise
    size = os.path.getsize(path)
    mapped = sum(e.length for e in extents)
    # Small files may be stored inline (no extent); otherwise the extents cover the file
    assert mapped == 0 or mapped >= size
    for a, b in itertools.pairwise(extents):
        assert a.logical + a.length <= b.logical


@linux_only
def test_btrfs_scan_translates_addresses_and_shows_metadata(tmp_path, monkeypatch) -> None:
    root = tmp_path / "btr"
    (root / "Games").mkdir(parents=True)
    (root / "Games" / "big.pak").write_bytes(b"x" * (2 * BLOCK))
    (root / "snap.pak").write_bytes(b"s" * BLOCK)
    (root / "zst.txt").write_bytes(b"c" * BLOCK)
    cmap = linux_btrfs.ChunkMap(linux_btrfs.parse_chunk_tree(CHUNK_TREE))
    data2 = 63963136  # logical start of the second DATA chunk (device offset 105906176)
    layout = {
        "big.pak": [PhysicalExtent(0, data2, 2 * BLOCK)],
        "snap.pak": [PhysicalExtent(0, data2 + 4 * BLOCK, BLOCK, linux_fs.FIEMAP_EXTENT_SHARED)],
        "zst.txt": [PhysicalExtent(0, data2 + 8 * BLOCK, BLOCK, linux_fs.FIEMAP_EXTENT_ENCODED)],
    }
    st = os.stat(root)
    mount = LinuxMount(str(root), "/dev/fakebtr", "btrfs", os.major(st.st_dev), os.minor(st.st_dev))
    monkeypatch.setattr(linux_fs, "list_mounts", lambda: [mount])
    monkeypatch.setattr(linux_fs, "all_mountpoints", lambda: frozenset())
    monkeypatch.setattr(linux_fs, "fiemap_path", lambda path: layout[os.path.basename(path)])
    monkeypatch.setattr(linux_fs, "device_size_bytes", lambda major, minor: 536870912)
    monkeypatch.setattr(linux_btrfs, "read_chunk_map", lambda device: cmap)

    backend = LinuxReadOnlyBackend(str(root))
    vinfo = backend.scan()
    block = vinfo.bytes_per_cluster
    by_name = {f.name: f for f in backend.files}

    big = by_name["big.pak"]
    assert [(e.lcn, e.length) for e in big.extents] == [(105906176 // block, 2 * BLOCK // block)]
    assert backend.shared_bytes == BLOCK
    assert backend.compressed_files == 1

    meta = by_name["[btrfs meta veri]"]
    assert meta.is_system
    assert sorted(e.lcn for e in meta.extents) == [38797312 // block, 72351744 // block]
    assert by_name["[btrfs sistem]"].is_system

    bits = np.unpackbits(np.frombuffer(backend.get_bitmap_bytes(), np.uint8), bitorder="little")
    assert bits[105906176 // block] == 1 and bits[38797312 // block] == 1
    ok, prob = backend.move_file_to_lcn(big, 0)
    assert not ok and prob is not None and prob.reason_code == "SALT_OKUNUR"


@linux_only
def test_btrfs_files_split_only_by_the_extent_size_cap_are_not_fragmented(tmp_path, monkeypatch) -> None:
    # btrfs never writes an extent above 128 MiB (128 KiB for compressed data), so a file made of
    # full-size extents is as whole as the filesystem allows: BTRFS_IOC_DEFRAG_RANGE cannot improve
    # it, and offering it for defrag reported success on the same files forever.
    mib = 1024 * 1024
    root = tmp_path / "btr"
    root.mkdir()
    for name, size in {"video.mkv": 300 * mib, "zst.log": 384 * 1024, "split.bin": 8 * mib}.items():
        with open(root / name, "wb") as fh:
            fh.truncate(size)
    data = 1 << 30
    chunk = linux_btrfs.Chunk(data, 1 << 30, "DATA", "single", ((1, data),))
    cmap = linux_btrfs.ChunkMap([chunk])
    enc = linux_fs.FIEMAP_EXTENT_ENCODED
    layout = {
        "video.mkv": [  # 128 + 128 + 44 MiB with gaps: three extents is the fewest possible
            PhysicalExtent(0, data, 128 * mib),
            PhysicalExtent(128 * mib, data + 200 * mib, 128 * mib),
            PhysicalExtent(256 * mib, data + 400 * mib, 44 * mib),
        ],
        "zst.log": [PhysicalExtent(i * 131072, data + 600 * mib + i * 65536, 131072, enc) for i in range(3)],
        "split.bin": [  # 8 MiB in two pieces: really fragmented
            PhysicalExtent(0, data + 700 * mib, 4 * mib),
            PhysicalExtent(4 * mib, data + 800 * mib, 4 * mib),
        ],
    }
    st = os.stat(root)
    mount = LinuxMount(str(root), "/dev/fakebtr", "btrfs", os.major(st.st_dev), os.minor(st.st_dev))
    monkeypatch.setattr(linux_fs, "list_mounts", lambda: [mount])
    monkeypatch.setattr(linux_fs, "all_mountpoints", lambda: frozenset())
    monkeypatch.setattr(linux_fs, "fiemap_path", lambda path: layout[os.path.basename(path)])
    monkeypatch.setattr(linux_fs, "device_size_bytes", lambda major, minor: 4 << 30)
    monkeypatch.setattr(linux_btrfs, "read_chunk_map", lambda device: cmap)

    backend = LinuxReadOnlyBackend(str(root))
    backend.scan()
    by_name = {f.name: f for f in backend.files}

    assert by_name["video.mkv"].fragment_count == 3
    assert not by_name["video.mkv"].is_fragmented
    assert not by_name["zst.log"].is_fragmented
    assert by_name["split.bin"].is_fragmented


def test_multi_device_btrfs_is_listed_but_not_scannable(monkeypatch, tmp_path) -> None:
    mount = LinuxMount(str(tmp_path), "/dev/sdx1", "btrfs", 8, 1)
    monkeypatch.setattr(linux_fs, "list_mounts", lambda: [mount])
    monkeypatch.setattr(linux_fs, "device_is_ssd", lambda major, minor: False)
    monkeypatch.setattr(linux_fs, "device_is_virtual", lambda major, minor: False)
    monkeypatch.setattr(
        linux_btrfs, "device_info", lambda device: linux_btrfs.BtrfsDeviceInfo("uuid", 2, 0)
    )
    (drive,) = linux_backend.list_linux_drives()
    assert drive.is_linux and not drive.is_supported
    assert "çok aygıtlı" in drive.unsupported_reason


def test_read_chunk_map_uses_pkexec_once_and_reports_a_declined_prompt(monkeypatch) -> None:
    import subprocess

    calls: list[list[str]] = []
    answers = iter([(0, CHUNK_TREE), (126, "")])

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        code, out = next(answers)
        return subprocess.CompletedProcess(cmd, code, stdout=out, stderr="")

    monkeypatch.setattr(linux_btrfs.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(linux_btrfs.subprocess, "run", fake_run)
    monkeypatch.setattr(linux_btrfs, "device_info", lambda device: linux_btrfs.BtrfsDeviceInfo("u", 1, 100))
    monkeypatch.setattr(linux_btrfs, "_cache", {})

    first = linux_btrfs.read_chunk_map("/dev/sdb2")
    again = linux_btrfs.read_chunk_map("/dev/sdb2")  # same allocation: cached, no second prompt
    assert first is again and len(calls) == 1
    assert calls[0] == ["/usr/bin/pkexec", "/usr/bin/btrfs", "inspect-internal", "dump-tree", "-t", "chunk", "/dev/sdb2"]

    # A new chunk was allocated: the map is read again, and this time the prompt is declined
    monkeypatch.setattr(linux_btrfs, "device_info", lambda device: linux_btrfs.BtrfsDeviceInfo("u", 1, 200))
    with pytest.raises(PermissionError, match="yetkisi verilmedi"):
        linux_btrfs.read_chunk_map("/dev/sdb2")
