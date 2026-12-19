"""Verify exact 64-bit Windows ctypes struct layouts and read-only drive enumeration."""

import ctypes

from clustermap import win32_api
from conftest import windows_only


@windows_only
def test_win32_struct_sizes_and_offsets() -> None:
    assert ctypes.sizeof(win32_api.NTFS_VOLUME_DATA_BUFFER) == 96
    assert ctypes.sizeof(win32_api.RETRIEVAL_POINTERS_HEADER) == 16
    assert win32_api.RETRIEVAL_POINTERS_HEADER.StartingVcn.offset == 8
    assert ctypes.sizeof(win32_api.MOVE_FILE_DATA) == 32


def test_describe_win32_error_turkish() -> None:
    code, detail = win32_api.describe_win32_error(32)
    assert code == "DOSYA_KULLANIMDA"
    assert "kilitli" in detail.lower() or "açık" in detail.lower()


@windows_only
def test_list_real_drives_readonly() -> None:
    drives = win32_api.list_real_drives()
    assert isinstance(drives, list)
    assert len(drives) >= 1
    for d in drives:
        assert d.drive_letter.endswith(":")
        assert d.total_bytes > 0
