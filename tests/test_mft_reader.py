"""Unit tests for the read-only NTFS $MFT binary parser and popcount bitmap projection."""

from __future__ import annotations

import struct

import numpy as np

from clustermap import mft_reader, win32_api
from clustermap.map_projection import DiskMapGrid
from clustermap.models import FileGroup


def _make_mft_record(
    flags: int,
    attrs: list[bytes],
    base_record_num: int = 0,
    record_size: int = 1024,
) -> bytes:
    """Build a synthetic 1024-byte NTFS FILE record with valid USA fixup."""
    rec = bytearray(record_size)
    usa_off = 48
    usa_count = 3  # header + 2 sectors (512B + 512B)
    first_attr = 56

    rec[0:4] = b"FILE"
    struct.pack_into("<HH", rec, 4, usa_off, usa_count)
    struct.pack_into("<H", rec, 20, first_attr)
    struct.pack_into("<H", rec, 22, flags)
    struct.pack_into("<Q", rec, 32, base_record_num)

    pos = first_attr
    for attr in attrs:
        rec[pos : pos + len(attr)] = attr
        pos += len(attr)
    struct.pack_into("<I", rec, pos, 0xFFFFFFFF)

    # Set USA sequence number & store original sector-end bytes (0xAA, 0xBB / 0xCC, 0xDD)
    struct.pack_into("<H", rec, usa_off, 0x0001)
    # Copy whatever ended up at sector ends into USA array, then overwrite sector ends with seq num
    rec[usa_off + 2 : usa_off + 4] = rec[510:512]
    rec[usa_off + 4 : usa_off + 6] = rec[1022:1024]
    struct.pack_into("<H", rec, 510, 0x0001)
    struct.pack_into("<H", rec, 1022, 0x0001)
    return bytes(rec)


def _attr_file_name(parent_rec: int, name: str, namespace: int = 1, dos_flags: int = 0) -> bytes:
    encoded = name.encode("utf-16le")
    val_len = 66 + len(encoded)
    padded_val_len = (val_len + 7) & ~7
    val_off = 24
    attr_len = val_off + padded_val_len
    buf = bytearray(attr_len)
    struct.pack_into("<IIBBHI", buf, 0, 0x30, attr_len, 0, 0, 0, 0)
    struct.pack_into("<IH", buf, 16, val_len, val_off)
    struct.pack_into("<Q", buf, val_off, parent_rec)
    struct.pack_into("<I", buf, val_off + 56, dos_flags)
    buf[val_off + 64] = len(name)
    buf[val_off + 65] = namespace
    buf[val_off + 66 : val_off + 66 + len(encoded)] = encoded
    return bytes(buf)


def _attr_nonresident_data(runs: bytes, real_size: int, lowest_vcn: int = 0) -> bytes:
    mapping_off = 64
    padded_runs_len = (len(runs) + 1 + 7) & ~7
    attr_len = mapping_off + padded_runs_len
    buf = bytearray(attr_len)
    struct.pack_into("<IIBBH", buf, 0, 0x80, attr_len, 1, 0, 0)
    struct.pack_into("<q", buf, 16, lowest_vcn)
    struct.pack_into("<H", buf, 32, mapping_off)
    struct.pack_into("<q", buf, 48, real_size)
    buf[mapping_off : mapping_off + len(runs)] = runs
    return bytes(buf)


def test_usa_fixup_restores_sector_ends() -> None:
    rec = bytearray(1024)
    struct.pack_into("<HH", rec, 4, 48, 3)
    struct.pack_into("<H", rec, 48, 0x0007)
    rec[50:52] = b"\x12\x34"
    rec[52:54] = b"\x56\x78"
    struct.pack_into("<H", rec, 510, 0x0007)
    struct.pack_into("<H", rec, 1022, 0x0007)

    assert mft_reader.apply_usa_fixup(rec, 512) is True
    assert rec[510:512] == b"\x12\x34"
    assert rec[1022:1024] == b"\x56\x78"


def test_decode_data_runs_positive_negative_and_sparse() -> None:
    # Run 1: len=0x10 (1 byte), lcn=+0x0100 (2 bytes) -> header 0x21
    # Run 2: len=0x08 (1 byte), sparse (off_sz=0) -> header 0x01
    # Run 3: len=0x05 (1 byte), lcn_delta=-0x0080 (2 bytes signed) -> header 0x21
    runs = bytes([
        0x21, 0x10, 0x00, 0x01,
        0x01, 0x08,
        0x21, 0x05, 0x80, 0xFF,
        0x00,
    ])
    exts = mft_reader.decode_data_runs(runs, 0, len(runs), start_vcn=0)
    assert len(exts) == 2
    assert (exts[0].vcn, exts[0].lcn, exts[0].length) == (0, 0x100, 0x10)
    assert (exts[1].vcn, exts[1].lcn, exts[1].length) == (0x18, 0x80, 0x05)


def test_parse_mft_record_prefers_win32_and_skips_deleted() -> None:
    deleted = _make_mft_record(flags=0x0000, attrs=[_attr_file_name(5, "gone.txt")])
    assert mft_reader.parse_mft_record(deleted, 10) is None

    rec = _make_mft_record(
        flags=0x0001,
        attrs=[
            _attr_file_name(5, "LONGFI~1.MKV", namespace=2),
            _attr_file_name(5, "LongFilmName.mkv", namespace=1),
            _attr_nonresident_data(bytes([0x21, 0x20, 0x00, 0x02, 0x00]), real_size=131072),
        ],
    )
    parsed = mft_reader.parse_mft_record(rec, 20)
    assert parsed is not None
    assert parsed.name == "LongFilmName.mkv"
    assert parsed.size_bytes == 131072
    assert len(parsed.extents) == 1
    assert parsed.extents[0].lcn == 0x200


def test_read_mft_volume_end_to_end(monkeypatch) -> None:
    bpc = 4096
    rec_sz = 1024
    # Records 0..15 are reserved NTFS metafiles; user files start at record 16+
    rec0 = _make_mft_record(
        flags=0x0001,
        attrs=[
            _attr_file_name(5, "$MFT", namespace=3),
            _attr_nonresident_data(bytes([0x11, 0x06, 100, 0x00]), real_size=20 * rec_sz),
        ],
    )
    unused = _make_mft_record(flags=0x0000, attrs=[])
    rec5 = _make_mft_record(
        flags=0x0003,
        attrs=[_attr_file_name(5, ".", namespace=3)],
    )
    rec16_dir = _make_mft_record(
        flags=0x0003,  # directory
        attrs=[_attr_file_name(5, "Games", namespace=1)],
    )
    rec17_movie = _make_mft_record(
        flags=0x0001,
        attrs=[
            _attr_file_name(5, "movie.mp4", namespace=1),
            _attr_nonresident_data(bytes([0x21, 0x10, 0x00, 0x05, 0x00]), real_size=65536),
        ],
    )
    # Extension record for rec17 adding a second fragment at LCN 0x700
    rec18_ext = _make_mft_record(
        flags=0x0001,
        base_record_num=17,
        attrs=[
            _attr_nonresident_data(bytes([0x21, 0x08, 0x00, 0x07, 0x00]), real_size=0, lowest_vcn=0x10),
        ],
    )
    rec19_pack = _make_mft_record(
        flags=0x0001,
        attrs=[
            _attr_file_name(16, "pack.pak", namespace=1),
            _attr_nonresident_data(bytes([0x21, 0x04, 0x00, 0x09, 0x00]), real_size=16384),
        ],
    )
    records = [rec0] + [unused] * 4 + [rec5] + [unused] * 10 + [rec16_dir, rec17_movie, rec18_ext, rec19_pack]
    mft_blob = b"".join(records) + b"\x00" * (6 * bpc - len(records) * rec_sz)
    mft_offset = 100 * bpc

    def fake_read(handle: int, byte_offset: int, size: int) -> bytes:
        rel = byte_offset - mft_offset
        return mft_blob[rel : rel + size]

    monkeypatch.setattr(win32_api, "read_volume_bytes", fake_read)

    ntfs_data = {
        "bytes_per_cluster": bpc,
        "bytes_per_sector": 512,
        "bytes_per_file_record_segment": rec_sz,
        "mft_start_lcn": 100,
        "mft_valid_data_length": len(records) * rec_sz,
    }
    files, probs = mft_reader.read_mft_volume(1, "D:", ntfs_data)
    by_name = {f.name: f for f in files}
    assert "$MFT" in by_name
    assert by_name["$MFT"].is_locked is True
    assert len(probs) >= 1

    assert "movie.mp4" in by_name
    assert by_name["movie.mp4"].path == "D:\\movie.mp4"
    assert by_name["movie.mp4"].fragment_count == 2
    assert by_name["movie.mp4"].cluster_count == 24
    assert by_name["movie.mp4"].group == FileGroup.VIDEO_MEDIA

    assert "pack.pak" in by_name
    assert by_name["pack.pak"].path == "D:\\Games\\pack.pak"
    assert by_name["pack.pak"].group == FileGroup.GAME_ARCHIVE


def test_popcount_bitmap_projection_matches_unpackbits() -> None:
    total_clusters = 262_144
    rng = np.random.default_rng(7)
    raw_bytes = rng.integers(0, 256, size=total_clusters // 8, dtype=np.uint8).tobytes()

    grid = DiskMapGrid(total_clusters=total_clusters, cols=128)
    assert grid.clusters_per_cell == 16
    grid.update_from_bitmap(raw_bytes)

    # Exact reference via unpackbits
    bits = np.unpackbits(np.frombuffer(raw_bytes, dtype=np.uint8), bitorder="little")[:total_clusters]
    expected = bits.reshape((grid.total_cells, grid.clusters_per_cell)).mean(axis=1, dtype=np.float32)
    assert np.allclose(grid.cell_occupancy, expected, atol=1e-5)
