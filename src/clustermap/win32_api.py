"""Windows NTFS FSCTL and storage query wrappers via ctypes."""

from __future__ import annotations

import ctypes
import struct
import sys
import time
from ctypes import wintypes
from typing import Any

from clustermap.models import DriveSummary, Extent

IS_WINDOWS = sys.platform == "win32"

# Any: ctypes resolves DLL exports at runtime, so there is nothing to type-check here.
kernel32: Any = ctypes.WinDLL("kernel32", use_last_error=True) if IS_WINDOWS else None
shell32: Any = ctypes.WinDLL("shell32", use_last_error=True) if IS_WINDOWS else None

INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
GENERIC_READ = 0x80000000
FILE_READ_ATTRIBUTES = 0x0080
SYNCHRONIZE = 0x00100000
FILE_SHARE_READ = 0x00000001
FILE_SHARE_WRITE = 0x00000002
FILE_SHARE_DELETE = 0x00000004
OPEN_EXISTING = 3
FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
FILE_FLAG_NO_BUFFERING = 0x20000000
FILE_FLAG_SEQUENTIAL_SCAN = 0x08000000

MEM_COMMIT = 0x1000
MEM_RESERVE = 0x2000
MEM_RELEASE = 0x8000
PAGE_READWRITE = 0x04

DRIVE_REMOVABLE = 2
DRIVE_FIXED = 3

ERROR_MORE_DATA = 234

FSCTL_GET_NTFS_VOLUME_DATA = 0x00090064
FSCTL_GET_VOLUME_BITMAP = 0x0009006F
FSCTL_GET_RETRIEVAL_POINTERS = 0x00090073
FSCTL_MOVE_FILE = 0x00090074
IOCTL_STORAGE_QUERY_PROPERTY = 0x002D1400


class NTFS_VOLUME_DATA_BUFFER(ctypes.Structure):
    """Exact 96-byte layout of Windows NTFS_VOLUME_DATA_BUFFER."""

    _fields_ = [
        ("VolumeSerialNumber", ctypes.c_int64),
        ("NumberSectors", ctypes.c_int64),
        ("TotalClusters", ctypes.c_int64),
        ("FreeClusters", ctypes.c_int64),
        ("TotalReserved", ctypes.c_int64),
        ("BytesPerSector", wintypes.DWORD),
        ("BytesPerCluster", wintypes.DWORD),
        ("BytesPerFileRecordSegment", wintypes.DWORD),
        ("ClustersPerFileRecordSegment", wintypes.DWORD),
        ("MftValidDataLength", ctypes.c_int64),
        ("MftStartLcn", ctypes.c_int64),
        ("Mft2StartLcn", ctypes.c_int64),
        ("MftZoneStart", ctypes.c_int64),
        ("MftZoneEnd", ctypes.c_int64),
    ]


class STARTING_VCN_INPUT_BUFFER(ctypes.Structure):
    _fields_ = [("StartingVcn", ctypes.c_int64)]


class STARTING_LCN_INPUT_BUFFER(ctypes.Structure):
    _fields_ = [("StartingLcn", ctypes.c_int64)]


class RETRIEVAL_POINTERS_HEADER(ctypes.Structure):
    """Header of RETRIEVAL_POINTERS_BUFFER (16 bytes on x64 due to 8-byte alignment)."""

    _fields_ = [
        ("ExtentCount", wintypes.DWORD),
        ("StartingVcn", ctypes.c_int64),
    ]


class MOVE_FILE_DATA(ctypes.Structure):
    """Exact 32-byte x64 layout of Windows MOVE_FILE_DATA."""

    _fields_ = [
        ("FileHandle", wintypes.HANDLE),
        ("StartingVcn", ctypes.c_int64),
        ("StartingLcn", ctypes.c_int64),
        ("ClusterCount", wintypes.DWORD),
    ]


class STORAGE_PROPERTY_QUERY(ctypes.Structure):
    _fields_ = [
        ("PropertyId", wintypes.DWORD),
        ("QueryType", wintypes.DWORD),
        ("AdditionalParameters", ctypes.c_byte * 1),
    ]


class DEVICE_SEEK_PENALTY_DESCRIPTOR(ctypes.Structure):
    _fields_ = [
        ("Version", wintypes.DWORD),
        ("Size", wintypes.DWORD),
        ("IncursSeekPenalty", ctypes.c_ubyte),
    ]


# Configure kernel32 / shell32 function signatures for 64-bit safety
def _configure_signatures() -> None:
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    kernel32.CreateFileW.restype = wintypes.HANDLE

    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    kernel32.DeviceIoControl.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.c_void_p,
    ]
    kernel32.DeviceIoControl.restype = wintypes.BOOL

    kernel32.ReadFile.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.c_void_p,
    ]
    kernel32.ReadFile.restype = wintypes.BOOL

    kernel32.SetFilePointerEx.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int64,
        ctypes.POINTER(ctypes.c_int64),
        wintypes.DWORD,
    ]
    kernel32.SetFilePointerEx.restype = wintypes.BOOL

    kernel32.VirtualAlloc.argtypes = [
        ctypes.c_void_p,
        ctypes.c_size_t,
        wintypes.DWORD,
        wintypes.DWORD,
    ]
    kernel32.VirtualAlloc.restype = ctypes.c_void_p

    kernel32.VirtualFree.argtypes = [
        ctypes.c_void_p,
        ctypes.c_size_t,
        wintypes.DWORD,
    ]
    kernel32.VirtualFree.restype = wintypes.BOOL

    shell32.IsUserAnAdmin.argtypes = []
    shell32.IsUserAnAdmin.restype = wintypes.BOOL

    shell32.SHEmptyRecycleBinW.argtypes = [
        wintypes.HWND,
        wintypes.LPCWSTR,
        wintypes.DWORD,
    ]
    shell32.SHEmptyRecycleBinW.restype = ctypes.c_long

    shell32.ShellExecuteW.argtypes = [
        wintypes.HWND,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        ctypes.c_int,
    ]
    shell32.ShellExecuteW.restype = ctypes.c_void_p


if IS_WINDOWS:
    _configure_signatures()

_MAX_DWORD = 0xFFFFFFFF
_EXTENDED_PREFIX = "\\\\?\\"


def to_win32_path(path: str) -> str:
    r"""Return an extended-length path (\\?\X:\...) so files beyond MAX_PATH can be opened."""
    if not path:
        return path
    p = path.replace("/", "\\")
    if p.startswith(_EXTENDED_PREFIX) or p.startswith("\\\\.\\"):
        return p
    if p.startswith("\\\\"):
        return f"{_EXTENDED_PREFIX}UNC\\{p[2:]}"
    if len(p) >= 3 and p[1] == ":" and p[2] == "\\":
        return f"{_EXTENDED_PREFIX}{p}"
    return p


def strip_extended_prefix(path: str) -> str:
    r"""Inverse of to_win32_path for display/storage (\\?\D:\x -> D:\x)."""
    if path.startswith(f"{_EXTENDED_PREFIX}UNC\\"):
        return "\\\\" + path[len(_EXTENDED_PREFIX) + 4 :]
    if path.startswith(_EXTENDED_PREFIX):
        return path[len(_EXTENDED_PREFIX) :]
    return path


_WIN32_ERROR_TR: dict[int, tuple[str, str]] = {
    2: ("DOSYA_BULUNAMADI", "Dosya artık mevcut değil veya taşınmış/silinmiş."),
    3: ("YOL_BULUNAMADI", "Klasör yolu bulunamadı."),
    5: ("ERISIM_REDDEDILDI", "Erişim reddedildi. Yönetici yetkisi gerekli veya dosya sistem tarafından korunuyor."),
    21: ("SURUCU_HAZIR_DEGIL", "Sürücü hazır değil."),
    32: ("DOSYA_KULLANIMDA", "Dosya başka bir işlem tarafından açık/kilitli (Sharing Violation)."),
    33: ("BOLGE_KILITLI", "Dosyanın bir bölümü başka bir işlem tarafından kilitlenmiş (Lock Violation)."),
    87: ("GECERSIZ_PARAMETRE", "Geçersiz cluster veya VCN/LCN parametresi (hedef sınır dışı olabilir)."),
    112: ("YETERSIZ_BOS_ALAN", "Hedef bölgede yeterli bitişik boş alan yok."),
    122: ("TAMPON_YETERSIZ", "Veri tamponu yetersiz kaldı."),
    183: ("HEDEF_DOLU", "Hedef LCN aralığında başka bir dosya veya sistem verisi var."),
    234: ("DEVAM_VERISI", "Ek extent verisi mevcut."),
    1314: ("YETKI_EKSIK", "Gerekli ayrıcalık (SeManageVolumePrivilege / Yönetici) eksik."),
}


def describe_win32_error(code: int) -> tuple[str, str]:
    """Return (short_code, Turkish explanation) for a Win32 error code."""
    if code in _WIN32_ERROR_TR:
        return _WIN32_ERROR_TR[code]
    return (f"WIN32_{code}", f"Windows API hatası (Kod: {code}).")


def is_drive_disconnect_error(code: int) -> bool:
    """Return True if Win32 error code indicates the drive went offline or disconnected."""
    return code in (21, 55, 1117, 1167)


def _require_windows(what: str) -> None:
    """Raise a clear OSError when a real-disk operation is attempted off Windows."""
    if not IS_WINDOWS:
        raise OSError(
            f"{what} yalnızca Windows'ta kullanılabilir; bu sistemde sadece "
            "'SIM: Simülasyon HDD' çalışır."
        )


def is_admin() -> bool:
    """Return True if current process has elevated Administrator privileges."""
    try:
        return bool(shell32.IsUserAnAdmin())
    except Exception:
        return False


def relaunch_elevated(executable: str, params: str, cwd: str | None = None) -> bool:
    """Start `executable params` through the UAC 'runas' verb; True if the process was launched.

    Uses ShellExecuteW directly so paths with spaces or quotes need no shell escaping.
    Returns False when the user declines the UAC prompt or the launch fails.
    """
    if not IS_WINDOWS:
        return False
    result = shell32.ShellExecuteW(None, "runas", executable, params, cwd, 1)  # SW_SHOWNORMAL
    return int(result or 0) > 32


def empty_recycle_bin(drive_letter: str) -> tuple[bool, int]:
    """Empty the Windows Recycle Bin on `drive_letter` without confirmation/UI.

    Returns (success, hresult). Treats already-empty (-2147418113 / 0x8000FFFF) as success.
    """
    if not IS_WINDOWS:
        return (False, -1)
    letter = drive_letter.rstrip(":\\")
    root_path = f"{letter}:\\"
    flags = 0x00000007  # SHERB_NOCONFIRMATION | SHERB_NOPROGRESSUI | SHERB_NOSOUND
    hr = int(shell32.SHEmptyRecycleBinW(None, root_path, flags))
    if hr == 0 or hr == -2147418113:
        return (True, 0)
    return (False, hr)


def _detect_is_ssd(drive_letter: str) -> bool | None:
    """Query StorageDeviceSeekPenaltyProperty to detect SSD vs spinning HDD.

    Returns True for SSD, False for a spinning disk, and None when the device
    does not answer the query (common behind USB bridges and RAID drivers).
    """
    letter = drive_letter.rstrip(":\\")
    vol_path = f"\\\\.\\{letter}:"
    handle = kernel32.CreateFileW(
        vol_path,
        0,  # FILE_READ_ATTRIBUTES/metadata query only, often works without full read
        FILE_SHARE_READ | FILE_SHARE_WRITE,
        None,
        OPEN_EXISTING,
        0,
        None,
    )
    if handle == INVALID_HANDLE_VALUE or handle is None:
        return None
    try:
        query = STORAGE_PROPERTY_QUERY()
        query.PropertyId = 7  # StorageDeviceSeekPenaltyProperty
        query.QueryType = 0   # PropertyStandardQuery
        desc = DEVICE_SEEK_PENALTY_DESCRIPTOR()
        returned = wintypes.DWORD(0)
        ok = kernel32.DeviceIoControl(
            handle,
            IOCTL_STORAGE_QUERY_PROPERTY,
            ctypes.byref(query),
            ctypes.sizeof(query),
            ctypes.byref(desc),
            ctypes.sizeof(desc),
            ctypes.byref(returned),
            None,
        )
        if not ok or returned.value < DEVICE_SEEK_PENALTY_DESCRIPTOR.IncursSeekPenalty.offset + 1:
            return None
        # IncursSeekPenalty == 0 => SSD (no mechanical seek penalty)
        return desc.IncursSeekPenalty == 0
    except Exception:
        return None
    finally:
        kernel32.CloseHandle(handle)


def list_real_drives() -> list[DriveSummary]:
    """Enumerate local fixed and removable Windows volumes safely."""
    if not IS_WINDOWS:
        return []
    buf = ctypes.create_unicode_buffer(512)
    length = kernel32.GetLogicalDriveStringsW(len(buf), buf)
    if length == 0:
        return []

    raw = ctypes.wstring_at(buf, length)
    drives: list[DriveSummary] = []
    for root in raw.split("\x00"):
        if not root:
            continue
        dtype = kernel32.GetDriveTypeW(root)
        if dtype not in (DRIVE_FIXED, DRIVE_REMOVABLE):
            continue

        vol_name = ctypes.create_unicode_buffer(261)
        fs_name = ctypes.create_unicode_buffer(64)
        ok_info = kernel32.GetVolumeInformationW(
            root, vol_name, len(vol_name), None, None, None, fs_name, len(fs_name)
        )
        label = vol_name.value if ok_info else ""
        fs = fs_name.value if ok_info else "Bilinmiyor"

        avail = ctypes.c_uint64(0)
        total = ctypes.c_uint64(0)
        free = ctypes.c_uint64(0)
        ok_space = kernel32.GetDiskFreeSpaceExW(
            root, ctypes.byref(avail), ctypes.byref(total), ctypes.byref(free)
        )
        if not ok_space:
            continue

        letter = root[:2]
        drives.append(
            DriveSummary(
                drive_letter=letter,
                label=label or "Yerel Disk",
                filesystem=fs,
                total_bytes=int(total.value),
                free_bytes=int(free.value),
                is_ssd=_detect_is_ssd(letter),
                is_simulated=False,
            )
        )
    return drives


def open_volume(drive_letter: str) -> int:
    r"""Open a raw volume handle (\\.\X:) for FSCTL queries and moves."""
    _require_windows("Gerçek disk erişimi")
    letter = drive_letter.rstrip(":\\")
    path = f"\\\\.\\{letter}:"
    handle = kernel32.CreateFileW(
        path,
        GENERIC_READ,
        FILE_SHARE_READ | FILE_SHARE_WRITE,
        None,
        OPEN_EXISTING,
        0,
        None,
    )
    if handle == INVALID_HANDLE_VALUE or handle is None:
        err = ctypes.get_last_error()
        code_str, detail = describe_win32_error(err)
        raise OSError(err, f"{path} açılamadı ({code_str}): {detail}")
    return int(handle)


def close_handle(handle: int | None) -> None:
    """Safely close a Win32 HANDLE."""
    if handle is not None and handle != INVALID_HANDLE_VALUE and handle != 0:
        kernel32.CloseHandle(wintypes.HANDLE(handle))


def get_ntfs_volume_data(vol_handle: int) -> dict[str, int]:
    """Query FSCTL_GET_NTFS_VOLUME_DATA for exact cluster geometry and MFT bounds."""
    out = NTFS_VOLUME_DATA_BUFFER()
    returned = wintypes.DWORD(0)
    ok = kernel32.DeviceIoControl(
        wintypes.HANDLE(vol_handle),
        FSCTL_GET_NTFS_VOLUME_DATA,
        None,
        0,
        ctypes.byref(out),
        ctypes.sizeof(out),
        ctypes.byref(returned),
        None,
    )
    if not ok:
        err = ctypes.get_last_error()
        code_str, detail = describe_win32_error(err)
        raise OSError(err, f"NTFS hacim verisi okunamadı ({code_str}): {detail}")

    return {
        "total_clusters": int(out.TotalClusters),
        "free_clusters": int(out.FreeClusters),
        "bytes_per_sector": int(out.BytesPerSector),
        "bytes_per_cluster": int(out.BytesPerCluster),
        "bytes_per_file_record_segment": int(out.BytesPerFileRecordSegment),
        "mft_valid_data_length": int(out.MftValidDataLength),
        "mft_start_lcn": int(out.MftStartLcn),
        "mft_zone_start": int(out.MftZoneStart),
        "mft_zone_end": int(out.MftZoneEnd),
    }


def read_volume_bytes(vol_handle: int, byte_offset: int, size: int) -> bytes:
    """Seek to sector-aligned `byte_offset` on a volume handle and read `size` bytes."""
    if size <= 0:
        return b""
    new_pos = ctypes.c_int64(0)
    ok_seek = kernel32.SetFilePointerEx(
        wintypes.HANDLE(vol_handle),
        ctypes.c_int64(byte_offset),
        ctypes.byref(new_pos),
        0,  # FILE_BEGIN
    )
    if not ok_seek:
        err = ctypes.get_last_error()
        code_str, detail = describe_win32_error(err)
        raise OSError(err, f"Hacim konumlandırılamadı ({code_str}): {detail}")

    buf = (ctypes.c_ubyte * size)()
    total_read = 0
    bytes_read = wintypes.DWORD(0)
    base_addr = ctypes.addressof(buf)
    while total_read < size:
        ok_read = kernel32.ReadFile(
            wintypes.HANDLE(vol_handle),
            ctypes.c_void_p(base_addr + total_read),
            size - total_read,
            ctypes.byref(bytes_read),
            None,
        )
        if not ok_read:
            err = ctypes.get_last_error()
            code_str, detail = describe_win32_error(err)
            raise OSError(err, f"Hacim okuma hatası ({code_str}): {detail}")
        if bytes_read.value == 0:
            break
        total_read += bytes_read.value

    if total_read == size:
        return bytes(buf)
    return ctypes.string_at(base_addr, total_read)


_BITMAP_HEADER_BYTES = 16


def _query_volume_bitmap_chunk(
    vol_handle: int, starting_lcn: int, payload_bytes: int
) -> tuple[bool, int, int, bytes]:
    """One FSCTL_GET_VOLUME_BITMAP call: (complete, start_lcn, bits_from_start, payload_bytes).

    NTFS rounds `starting_lcn` down to a multiple of 8; the returned start_lcn reflects that.
    `complete` is False when the buffer was too small (ERROR_MORE_DATA).
    """
    inp = STARTING_LCN_INPUT_BUFFER(StartingLcn=starting_lcn)
    buf_size = _BITMAP_HEADER_BYTES + max(8, payload_bytes)
    out_buf = (ctypes.c_ubyte * buf_size)()
    returned = wintypes.DWORD(0)
    ok = kernel32.DeviceIoControl(
        wintypes.HANDLE(vol_handle),
        FSCTL_GET_VOLUME_BITMAP,
        ctypes.byref(inp),
        ctypes.sizeof(inp),
        out_buf,
        buf_size,
        ctypes.byref(returned),
        None,
    )
    err = ctypes.get_last_error()
    if not ok and err != ERROR_MORE_DATA:
        code_str, detail = describe_win32_error(err)
        raise OSError(err, f"Volume bitmap okunamadı ({code_str}): {detail}")

    written = returned.value if returned.value >= _BITMAP_HEADER_BYTES else buf_size
    start_lcn, bitmap_size = struct.unpack_from("<qq", out_buf, 0)
    payload_len = min(written - _BITMAP_HEADER_BYTES, (max(0, bitmap_size) + 7) // 8)
    payload = ctypes.string_at(ctypes.addressof(out_buf) + _BITMAP_HEADER_BYTES, max(0, payload_len))
    return (bool(ok), int(start_lcn), int(bitmap_size), payload)


def get_volume_bitmap(vol_handle: int, total_clusters_hint: int) -> tuple[int, int, bytes]:
    """Query FSCTL_GET_VOLUME_BITMAP and return (start_lcn, bitmap_size_bits, raw_bytes).

    Keeps querying from the next LCN while NTFS reports ERROR_MORE_DATA, so a too-small
    hint (e.g. a volume that grew) never yields a silently truncated bitmap.
    """
    byte_len = max(1024, (total_clusters_hint // 8) + 256)
    chunks: list[bytes] = []
    first_start: int | None = None
    total_bits = 0
    next_lcn = 0
    while True:
        complete, start_lcn, size_bits, payload = _query_volume_bitmap_chunk(
            vol_handle, next_lcn, byte_len
        )
        if first_start is None:
            first_start = start_lcn
            total_bits = size_bits
        skip = max(0, (next_lcn - start_lcn) // 8)
        payload = payload[skip:]
        if payload:
            chunks.append(payload)
        got_bits = sum(len(c) for c in chunks) * 8
        if complete or not payload or got_bits >= total_bits:
            break
        next_lcn = first_start + got_bits
    data = b"".join(chunks)
    max_len = (max(0, total_bits) + 7) // 8
    return (first_start or 0, total_bits, data[:max_len])


def is_cluster_range_allocated(vol_handle: int, start_lcn: int, length: int) -> bool | None:
    """Return True if any cluster in [start_lcn, start_lcn + length) is in use on disk.

    Returns False when the whole range is free and None if the bitmap could not be read.
    Only the requested range is fetched (a few KB), so this is cheap enough to call after
    every failed FSCTL_MOVE_FILE.
    """
    if length <= 0 or start_lcn < 0:
        return False
    aligned = start_lcn & ~7
    need_bits = (start_lcn - aligned) + length
    try:
        _, got_start, _, payload = _query_volume_bitmap_chunk(
            vol_handle, aligned, (need_bits + 7) // 8 + 8
        )
    except OSError:
        return None
    offset = start_lcn - got_start
    if offset < 0:
        return None
    avail_bits = len(payload) * 8 - offset
    if avail_bits <= 0:
        return None
    check_len = min(length, avail_bits)
    bits = int.from_bytes(payload, "little") >> offset
    return (bits & ((1 << check_len) - 1)) != 0


def open_file_for_defrag(file_path: str) -> tuple[int | None, int]:
    """Open a file for FSCTL_GET_RETRIEVAL_POINTERS and FSCTL_MOVE_FILE (attributes only).

    Both need the same access, so a caller moving a file in several chunks opens it once and
    passes the handle on. Returns (handle, 0) or (None, win32_error). Close with
    close_file_handle.
    """
    _require_windows("Dosya parça sorgusu")
    handle = kernel32.CreateFileW(
        to_win32_path(file_path),
        FILE_READ_ATTRIBUTES | SYNCHRONIZE,
        FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
        None,
        OPEN_EXISTING,
        FILE_FLAG_BACKUP_SEMANTICS,
        None,
    )
    if handle == INVALID_HANDLE_VALUE or handle is None:
        return (None, ctypes.get_last_error())
    return (handle, 0)


def close_file_handle(handle: int | None) -> None:
    if handle is not None:
        kernel32.CloseHandle(handle)


def get_file_extents(file_path: str, file_handle: int | None = None) -> tuple[list[Extent], int | None]:
    """Query FSCTL_GET_RETRIEVAL_POINTERS for a file's physical cluster extents.

    file_handle: an open handle from open_file_for_defrag to reuse (left open); without it the
    file is opened and closed here. Returns (extents, win32_error_or_none).
    """
    if file_handle is not None:
        return _query_retrieval_pointers(file_handle)
    handle, err = open_file_for_defrag(file_path)
    if handle is None:
        return ([], err)
    try:
        return _query_retrieval_pointers(handle)
    finally:
        close_file_handle(handle)


def _query_retrieval_pointers(handle: int) -> tuple[list[Extent], int | None]:
    extents: list[Extent] = []
    vcn = 0
    buf_size = 4096
    out_buf = (ctypes.c_ubyte * buf_size)()
    while True:
        inp = STARTING_VCN_INPUT_BUFFER(StartingVcn=vcn)
        returned = wintypes.DWORD(0)
        ok = kernel32.DeviceIoControl(
            handle,
            FSCTL_GET_RETRIEVAL_POINTERS,
            ctypes.byref(inp),
            ctypes.sizeof(inp),
            out_buf,
            buf_size,
            ctypes.byref(returned),
            None,
        )
        err = ctypes.get_last_error()
        if not ok and err != ERROR_MORE_DATA:
            # Error 38 (HANDLE_EOF) means empty/resident small file in MFT
            if err == 38:
                return ([], None)
            return (extents, err)

        raw = bytes(out_buf[: returned.value])
        if len(raw) < 16:
            break
        extent_count, _padding, starting_vcn = struct.unpack("<IIq", raw[:16])
        cur_vcn = starting_vcn
        offset = 16
        for _ in range(extent_count):
            if offset + 16 > len(raw):
                break
            next_vcn, lcn = struct.unpack("<qq", raw[offset : offset + 16])
            offset += 16
            length = next_vcn - cur_vcn
            if lcn >= 0 and length > 0:
                extents.append(Extent(vcn=cur_vcn, lcn=lcn, length=length))
            cur_vcn = next_vcn

        if ok or extent_count == 0:
            break
        vcn = cur_vcn

    return (extents, None)


def move_file_extents(
    vol_handle: int,
    file_path: str,
    starting_vcn: int,
    target_lcn: int,
    cluster_count: int,
    file_handle: int | None = None,
) -> tuple[bool, int]:
    """Move file clusters via official NTFS FSCTL_MOVE_FILE.

    file_handle: an open handle from open_file_for_defrag to reuse (left open); without it the
    file is opened and closed here. Returns (success, win32_error_code).
    """
    _require_windows("Dosya taşıma")
    if cluster_count <= 0 or cluster_count > _MAX_DWORD:
        # MOVE_FILE_DATA.ClusterCount is a DWORD: never let ctypes silently truncate it
        return (False, 87)
    own_handle = file_handle is None
    if own_handle:
        file_handle, err = open_file_for_defrag(file_path)
        if file_handle is None:
            return (False, err)

    try:
        move_data = MOVE_FILE_DATA(
            FileHandle=file_handle,
            StartingVcn=starting_vcn,
            StartingLcn=target_lcn,
            ClusterCount=cluster_count,
        )
        returned = wintypes.DWORD(0)
        ok = kernel32.DeviceIoControl(
            wintypes.HANDLE(vol_handle),
            FSCTL_MOVE_FILE,
            ctypes.byref(move_data),
            ctypes.sizeof(move_data),
            None,
            0,
            ctypes.byref(returned),
            None,
        )
        if not ok:
            return (False, ctypes.get_last_error())
        return (True, 0)
    finally:
        if own_handle:
            close_file_handle(file_handle)


def measure_file_read_speed_mb_s(file_path: str, max_bytes: int = 16 * 1024 * 1024) -> float | None:
    """Measure unbuffered sequential read speed (MB/s) bypassing OS page cache."""
    if not IS_WINDOWS:
        return None
    chunk_size = 512 * 1024  # 512 KB (multiple of 4KB/512B sector size)
    handle = kernel32.CreateFileW(
        to_win32_path(file_path),
        GENERIC_READ,
        FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
        None,
        OPEN_EXISTING,
        FILE_FLAG_NO_BUFFERING | FILE_FLAG_SEQUENTIAL_SCAN,
        None,
    )
    if handle == INVALID_HANDLE_VALUE or handle is None:
        return None

    mem = kernel32.VirtualAlloc(None, chunk_size, MEM_COMMIT | MEM_RESERVE, PAGE_READWRITE)
    if not mem:
        kernel32.CloseHandle(handle)
        return None

    try:
        total_read = 0
        bytes_read = wintypes.DWORD(0)
        start = time.perf_counter()
        while total_read < max_bytes:
            ok = kernel32.ReadFile(handle, mem, chunk_size, ctypes.byref(bytes_read), None)
            if not ok or bytes_read.value == 0:
                break
            total_read += bytes_read.value
        elapsed = time.perf_counter() - start
        if total_read <= 0 or elapsed <= 0:
            return None
        return (total_read / (1024 * 1024)) / elapsed
    finally:
        kernel32.VirtualFree(mem, 0, MEM_RELEASE)
        kernel32.CloseHandle(handle)
