"""Verify physical HDD CAV speed model and fragmentation seek penalties."""

from clustermap.models import Extent, FileEntry, FileGroup
from clustermap.speed_model import HddSpeedModel


def test_outer_tracks_faster_than_inner_tracks() -> None:
    model = HddSpeedModel(rpm=7200)
    outer = model.raw_mb_s_at_zone(0.02)
    mid = model.raw_mb_s_at_zone(0.50)
    inner = model.raw_mb_s_at_zone(0.98)
    assert outer > mid > inner
    assert outer > 190.0
    assert inner < 115.0


def test_fragmentation_reduces_effective_speed() -> None:
    model = HddSpeedModel(rpm=7200)
    total_clusters = 200_000
    bpc = 65_536

    contig = FileEntry(
        file_id=1,
        path="D:\\a.pak",
        name="a.pak",
        size_bytes=200 * bpc,
        cluster_count=200,
        extents=[Extent(vcn=0, lcn=1000, length=200)],
        group=FileGroup.GAME_ARCHIVE,
    )
    fragged = FileEntry(
        file_id=2,
        path="D:\\b.pak",
        name="b.pak",
        size_bytes=200 * bpc,
        cluster_count=200,
        extents=[Extent(vcn=i * 20, lcn=1000 + i * 15_000, length=20) for i in range(10)],
        group=FileGroup.GAME_ARCHIVE,
    )

    mb_contig, sec_contig, _, _ = model.estimate_files_read_speed([contig], total_clusters, bpc)
    mb_frag, sec_frag, _, _ = model.estimate_files_read_speed([fragged], total_clusters, bpc)
    assert mb_contig > mb_frag
    assert sec_contig < sec_frag


def test_estimate_placement_curve_and_delta() -> None:
    model = HddSpeedModel(rpm=7200)
    total_clusters = 200_000
    bpc = 65_536
    # File currently fragmented in inner zone
    f = FileEntry(
        file_id=1,
        path="D:\\video.mkv",
        name="video.mkv",
        size_bytes=500 * bpc,
        cluster_count=500,
        extents=[Extent(0, 170_000, 250), Extent(250, 185_000, 250)],
        group=FileGroup.VIDEO_MEDIA,
    )
    est = model.estimate_placement(
        label="video.mkv",
        files=[f],
        target_lcn=2000,
        target_row=1,
        target_col=12,
        total_clusters=total_clusters,
        bytes_per_cluster=bpc,
    )
    assert len(est.speed_curve_points) == 40
    assert est.estimated_mb_s > est.prev_estimated_mb_s
    assert est.delta_percent > 0.0
    assert est.new_fragments == 1
    assert est.prev_fragments == 2
