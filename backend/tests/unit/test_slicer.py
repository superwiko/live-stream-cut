"""Unit & real-FFmpeg tests for FlvMasterWriter and ClipSlicer (H.264 + HEVC hvc1)."""

from __future__ import annotations

import asyncio
import json
import platform
import struct
from pathlib import Path
from typing import Any

import pytest

from app.config import strip_proxy_env
from app.core.clock import FakeClock
from app.core.paths import detect_ffmpeg, detect_ffprobe
from app.db.database import DatabaseManager
from app.repositories import clips_repo, sessions_repo
from app.schemas.models import ClipModel
from app.services.media.flv import FLV_HEADER_LEN, FlvParser
from app.services.media.master_writer import FlvMasterWriter
from app.services.media.slicer import (
    ClipSlicer,
    RawPartSliceInput,
    SliceJob,
    SliceMappingError,
    build_single_smart_cut_command,
    detect_available_encoders,
    export_master_mp4,
    export_slice_files,
    map_interval_to_parts,
    select_smart_cut_video_encoder,
    snap_to_keyframe,
)


def _make_flv_header(*, has_audio: bool = True, has_video: bool = True) -> bytes:
    flags = (0x04 if has_audio else 0) | (0x01 if has_video else 0)
    return b"FLV\x01" + bytes([flags]) + (9).to_bytes(4, "big") + (0).to_bytes(4, "big")


def _make_flv_tag(tag_type: int, payload: bytes, timestamp_ms: int = 0) -> bytes:
    ts = timestamp_ms & 0xFFFFFFFF
    header = bytearray(11)
    header[0] = tag_type & 0x1F
    header[1:4] = len(payload).to_bytes(3, "big")
    header[4:7] = (ts & 0xFFFFFF).to_bytes(3, "big")
    header[7] = (ts >> 24) & 0xFF
    header[8:11] = b"\x00\x00\x00"
    tag_bytes = bytes(header) + payload
    return tag_bytes + len(tag_bytes).to_bytes(4, "big")


def _mp4_top_level_atoms(mp4_path: Path) -> list[str]:
    """Parse top-level ISO BMFF / MP4 box fourccs to verify ``moov`` precedes ``mdat``."""
    data = mp4_path.read_bytes()
    atoms: list[str] = []
    offset = 0
    total = len(data)
    while offset + 8 <= total:
        size, box_type = struct.unpack(">I4s", data[offset : offset + 8])
        if size == 1:
            if offset + 16 > total:
                break
            size = struct.unpack(">Q", data[offset + 8 : offset + 16])[0]
        elif size == 0:
            size = total - offset
        if size < 8:
            break
        atoms.append(box_type.decode("latin1"))
        offset += size
    return atoms


async def _ffprobe_raw(path: Path) -> dict[str, Any]:
    ffprobe_bin = detect_ffprobe()
    assert ffprobe_bin is not None, "ffprobe is required for slicer tests"
    proc = await asyncio.create_subprocess_exec(
        str(ffprobe_bin),
        "-v",
        "quiet",
        "-print_format",
        "json",
        "-show_streams",
        "-show_format",
        str(path),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=strip_proxy_env(),
    )
    out, err = await asyncio.wait_for(proc.communicate(), timeout=10.0)
    assert proc.returncode == 0, f"ffprobe failed: {err.decode('utf-8', errors='replace')}"
    parsed = json.loads(out.decode("utf-8"))
    assert isinstance(parsed, dict)
    return parsed


async def _generate_test_flv(
    out_path: Path,
    *,
    width: int,
    height: int,
    fps: int = 30,
    duration_sec: float = 5.0,
    video_codec: str = "h264",
) -> None:
    ffmpeg_bin = detect_ffmpeg()
    assert ffmpeg_bin is not None, "ffmpeg is required for slicer tests"
    gop = fps
    base_cmd = [
        str(ffmpeg_bin),
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostdin",
        "-f",
        "lavfi",
        "-i",
        f"testsrc2=size={width}x{height}:rate={fps}:duration={duration_sec:g}",
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency=440:sample_rate=44100:duration={duration_sec:g}",
    ]

    if video_codec == "hevc":
        encoders = (
            ["hevc_videotoolbox", "libx265"] if platform.system() == "Darwin" else ["libx265"]
        )
        last_err = ""
        for enc in encoders:
            v_args = (
                [
                    "-c:v",
                    "hevc_videotoolbox",
                    "-b:v",
                    "1200k",
                    "-g",
                    str(gop),
                    "-pix_fmt",
                    "yuv420p",
                ]
                if enc == "hevc_videotoolbox"
                else [
                    "-c:v",
                    "libx265",
                    "-preset",
                    "ultrafast",
                    "-b:v",
                    "1200k",
                    "-g",
                    str(gop),
                    "-pix_fmt",
                    "yuv420p",
                ]
            )
            cmd = [
                *base_cmd,
                *v_args,
                "-c:a",
                "aac",
                "-ar",
                "44100",
                "-ac",
                "2",
                "-b:a",
                "96k",
                "-f",
                "flv",
                "-y",
                str(out_path),
            ]
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=strip_proxy_env(),
            )
            _, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=20.0)
            if proc.returncode == 0 and out_path.is_file() and out_path.stat().st_size > 0:
                return
            last_err = stderr_b.decode("utf-8", errors="replace")
        pytest.fail(f"Failed generating HEVC FLV: {last_err}")

    cmd = [
        *base_cmd,
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-tune",
        "zerolatency",
        "-pix_fmt",
        "yuv420p",
        "-g",
        str(gop),
        "-keyint_min",
        str(gop),
        "-sc_threshold",
        "0",
        "-b:v",
        "1200k",
        "-c:a",
        "aac",
        "-ar",
        "44100",
        "-ac",
        "2",
        "-b:a",
        "96k",
        "-f",
        "flv",
        "-y",
        str(out_path),
    ]
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=strip_proxy_env(),
    )
    _, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=20.0)
    assert proc.returncode == 0, stderr_b.decode("utf-8", errors="replace")


# ---------------------------------------------------------------------------
# Pure unit tests: snap_to_keyframe & map_interval_to_parts
# ---------------------------------------------------------------------------


def test_snap_to_keyframe_edge_cases() -> None:
    assert snap_to_keyframe(1500, []) == 0
    assert snap_to_keyframe(0, [0, 1000, 2000]) == 0
    assert snap_to_keyframe(-100, [0, 1000]) == 0
    assert snap_to_keyframe(500, [1000, 2000]) == 0
    assert snap_to_keyframe(1000, [0, 1000, 2000]) == 1000
    assert snap_to_keyframe(1999, [0, 1000, 2000]) == 1000
    assert snap_to_keyframe(4500, [2000, 0, 4000, 1000]) == 4000


def test_map_interval_to_parts_single_and_cross_gap(tmp_path: Path) -> None:
    p1 = RawPartSliceInput(
        part_index=1,
        file_path=tmp_path / "part_001.flv",
        logical_start_ms=0,
        logical_end_ms=10_000,
        keyframes_ms=(0, 2000, 4000, 6000, 8000),
    )
    p2 = RawPartSliceInput(
        part_index=2,
        file_path=tmp_path / "part_002.flv",
        logical_start_ms=15_000,
        logical_end_ms=30_000,
        keyframes_ms=(0, 2000, 4000, 6000, 8000),
    )

    # Single-part slice
    single = map_interval_to_parts(2500, 7500, [p1, p2])
    assert len(single.segments) == 1
    assert single.segments[0].part_index == 1
    assert single.segments[0].kf_ss_ms == 2000
    assert single.segments[0].part_ss_ms == 2500
    assert single.segments[0].part_to_ms == 7500
    assert single.actual_start_ms == 2000
    assert single.actual_end_ms == 7500
    assert single.has_gap is False
    assert single.gap_ms == 0

    # Cross-gap slice covering part 1 + 5000 ms gap + part 2
    cross = map_interval_to_parts(7200, 20_500, [p2, p1])
    assert len(cross.segments) == 2
    assert cross.segments[0].part_index == 1
    assert cross.segments[0].kf_ss_ms == 6000
    assert cross.segments[0].part_to_ms == 10_000
    assert cross.segments[1].part_index == 2
    assert cross.segments[1].kf_ss_ms == 0
    assert cross.segments[1].part_to_ms == 5500
    assert cross.actual_start_ms == 6000
    assert cross.actual_end_ms == 20_500
    assert cross.has_gap is True
    assert cross.gap_ms == 5000

    # Invalid intervals
    with pytest.raises(SliceMappingError):
        map_interval_to_parts(5000, 5000, [p1])
    with pytest.raises(SliceMappingError):
        map_interval_to_parts(11_000, 14_000, [p1, p2])


# ---------------------------------------------------------------------------
# FlvMasterWriter unit test: prebuffer + PTS 0-rebase + metadata filter + atomic tags
# ---------------------------------------------------------------------------


async def test_flv_master_writer_prebuffer_rebase_and_atomic_tags(tmp_path: Path) -> None:
    writer = FlvMasterWriter(prebuffer_gop_sec=3.0, flush_interval_sec=0.2)
    parser = FlvParser()

    hdr = _make_flv_header()
    script = _make_flv_tag(18, b"\x02\x00\x0aonMetaData", 9_999_000)
    v_seq = _make_flv_tag(9, b"\x17\x00\x00\x00\x00\x01\x64\x00", 9_999_000)
    a_seq = _make_flv_tag(8, b"\xaf\x00\x12\x10", 9_999_000)
    # Ignorable Enhanced FLV metadata packet (PacketTypeMetadata = 4 -> 0xD4)
    ignorable = _make_flv_tag(9, bytes([0xD4]) + b"hvc1\x02\x00", 10_000_000)

    # Old GOP before preview start_part (should be evicted when next keyframe arrives)
    old_kf = _make_flv_tag(9, b"\x17\x01\x00\x00\x00\x65\x01", 10_000_000)
    old_inter = _make_flv_tag(9, b"\x27\x01\x00\x00\x00\x41\x01", 10_000_500)

    # Most recent GOP before start_part (base_ts_ms should become 10_800_000)
    kf1 = _make_flv_tag(9, b"\x17\x01\x00\x00\x00\x65\x02", 10_800_000)
    inter1 = _make_flv_tag(9, b"\x27\x01\x00\x00\x00\x41\x02", 10_800_400)
    audio1 = _make_flv_tag(8, b"\xaf\x01\xaa\xbb", 10_800_420)

    preview_tags = parser.feed(
        hdr + script + v_seq + a_seq + ignorable + old_kf + old_inter + kf1 + inter1 + audio1
    )
    writer.on_parsed_tags(parser.header, preview_tags)
    assert writer.has_prebuffer is True
    assert writer.is_recording is False

    part_path = tmp_path / "raw" / "part_001.flv"
    await writer.start_part(part_path, logical_start_ms=0)
    assert writer.is_recording is True
    assert writer.has_written_media is True

    # Feed live tags after start_part (including another ignorable metadata tag & second keyframe)
    live_meta = _make_flv_tag(9, bytes([0xD4]) + b"hvc1\x02\x00", 10_801_000)
    kf2 = _make_flv_tag(9, b"\x17\x01\x00\x00\x00\x65\x03", 10_802_000)
    inter2 = _make_flv_tag(9, b"\x27\x01\x00\x00\x00\x41\x03", 10_802_500)
    live_tags = parser.feed(live_meta + kf2 + inter2)
    writer.on_parsed_tags(parser.header, live_tags)

    await writer.flush()
    assert part_path.is_file()
    assert part_path.stat().st_size == writer.size_bytes

    dur_ms, size_bytes, kfs = await writer.stop_part()
    assert dur_ms == 2500
    assert kfs == [0, 2000]
    assert size_bytes == part_path.stat().st_size

    # Reparse written FLV from disk: must have valid header, zeroed init tags, rebased media tags,
    # no ignorable metadata tags, and zero trailing partial bytes.
    disk_bytes = part_path.read_bytes()
    verify_parser = FlvParser()
    disk_tags = verify_parser.feed(disk_bytes)
    assert verify_parser.header is not None and len(verify_parser.header) == FLV_HEADER_LEN
    assert len(verify_parser._buf) == 0  # every single tag was written completely and atomically
    assert not any(t.is_ignorable_video_info for t in disk_tags)

    # Init tags at 0, followed by rebased media tags (kf1..inter2)
    assert [t.timestamp_ms for t in disk_tags] == [0, 0, 0, 0, 400, 420, 2000, 2500]
    assert disk_tags[0].is_script
    assert disk_tags[1].is_sequence_header and disk_tags[1].is_video
    assert disk_tags[2].is_sequence_header and disk_tags[2].is_audio
    assert disk_tags[3].is_keyframe
    assert disk_tags[6].is_keyframe

    writer.reset()
    assert writer.has_prebuffer is False


# ---------------------------------------------------------------------------
# Real FFmpeg tests: H.264 + HEVC hvc1 + faststart + JPEG thumbnail + cross-gap concat
# ---------------------------------------------------------------------------


async def test_real_ffmpeg_slice_h264_via_master_writer_and_slicer(tmp_path: Path) -> None:
    src_flv = tmp_path / "src_h264.flv"
    await _generate_test_flv(
        src_flv, width=360, height=640, fps=30, duration_sec=5.0, video_codec="h264"
    )

    # Simulate a live stream that has already been running for 3 hours (+10,800,000 ms)
    parser = FlvParser()
    raw_tags = parser.feed(src_flv.read_bytes())
    assert parser.header is not None
    shifted_tags = [
        t
        if (t.is_script or t.is_sequence_header)
        else t.with_timestamp(t.timestamp_ms + 10_800_000)
        for t in raw_tags
    ]

    writer = FlvMasterWriter(prebuffer_gop_sec=3.0)
    part_path = tmp_path / "session" / "raw" / "part_001.flv"
    await writer.start_part(part_path, logical_start_ms=0)
    writer.on_parsed_tags(parser.header, shifted_tags)
    dur_ms, size_bytes, keyframes = await writer.stop_part()
    assert dur_ms >= 4500
    assert size_bytes > 0
    assert keyframes[0] == 0 and len(keyframes) >= 4

    # Wire DB + ClipSlicer to verify queued -> exporting -> ready lifecycle
    clock = FakeClock()
    db = DatabaseManager(data_root=tmp_path / "data", clock=clock)
    conn = await db.connect()
    await db.migrate()
    try:
        ses = await sessions_repo.create_session(
            conn,
            room_id="sim:portrait",
            room_ref="sim:portrait",
            room_title="H264测试",
            dir_rel_path="ses_h264",
            orientation="portrait",
            width=360,
            height=640,
            coded_width=360,
            coded_height=640,
            fps=30.0,
            video_codec="h264",
            audio_codec="aac",
            quality_label="ORIGIN",
            clock=clock,
        )
        clip = await clips_repo.create_clip(
            conn,
            session_id=ses["id"],
            seq_no=1,
            start_ms=1300,
            end_ms=4200,
            file_name="001_000001-000004.mp4",
            mode="copy",
            clock=clock,
        )
        seen_statuses: list[str] = []

        async def _on_update(c: ClipModel) -> None:
            seen_statuses.append(c.status)

        slicer = ClipSlicer(conn, clock=clock, on_clip_updated=_on_update, max_concurrency=2)
        out_mp4 = tmp_path / "session" / "clips" / "001_000001-000004.mp4"
        slicer.enqueue(
            SliceJob(
                clip_id=clip["id"],
                session_id=ses["id"],
                start_ms=1300,
                end_ms=4200,
                parts=(
                    RawPartSliceInput(
                        part_index=1,
                        file_path=part_path,
                        logical_start_ms=0,
                        logical_end_ms=dur_ms,
                        keyframes_ms=tuple(keyframes),
                    ),
                ),
                output_mp4_path=out_mp4,
                video_codec="h264",
            )
        )
        await slicer.wait_idle(timeout_sec=20.0)
        await slicer.shutdown()

        assert seen_statuses == ["exporting", "ready"]
        final = await clips_repo.get_clip(conn, clip["id"])
        assert final is not None
        assert final["status"] == "ready"
        assert final["size_bytes"] == out_mp4.stat().st_size
        assert final["thumb_name"] == "001_000001-000004.jpg"
        assert final["actual_start_ms"] is not None and final["actual_start_ms"] <= 1300

        # Verify MP4 geometry, faststart (moov before mdat), and JPEG magic bytes
        probe = await _ffprobe_raw(out_mp4)
        v_streams = [s for s in probe["streams"] if s.get("codec_type") == "video"]
        assert len(v_streams) == 1
        assert v_streams[0]["codec_name"] == "h264"
        assert int(v_streams[0]["width"]) == 360
        assert int(v_streams[0]["height"]) == 640
        assert float(probe["format"]["duration"]) >= 2.0

        atoms = _mp4_top_level_atoms(out_mp4)
        assert "moov" in atoms and "mdat" in atoms
        assert atoms.index("moov") < atoms.index("mdat"), f"Expected faststart, got atoms={atoms}"

        thumb_path = out_mp4.with_suffix(".jpg")
        assert thumb_path.is_file()
        assert thumb_path.read_bytes()[:2] == b"\xff\xd8"
    finally:
        await db.close()


async def test_real_ffmpeg_slice_hevc_hvc1_faststart_and_thumb(tmp_path: Path) -> None:
    src_flv = tmp_path / "src_hevc.flv"
    await _generate_test_flv(
        src_flv, width=640, height=360, fps=30, duration_sec=5.0, video_codec="hevc"
    )

    # Pass through FlvParser + FlvMasterWriter to verify Enhanced FLV hvc1 round-trip
    parser = FlvParser()
    tags = parser.feed(src_flv.read_bytes())
    assert parser.header is not None

    writer = FlvMasterWriter(prebuffer_gop_sec=3.0)
    part_path = tmp_path / "raw" / "part_001.flv"
    await writer.start_part(part_path, logical_start_ms=0)
    writer.on_parsed_tags(parser.header, tags)
    dur_ms, size_bytes, keyframes = await writer.stop_part()
    assert dur_ms >= 4000
    assert size_bytes > 0
    assert keyframes[0] == 0

    out_mp4 = tmp_path / "clips" / "001_hevc.mp4"
    result = await export_slice_files(
        start_ms=1200,
        end_ms=4200,
        parts=(
            RawPartSliceInput(
                part_index=1,
                file_path=part_path,
                logical_start_ms=0,
                logical_end_ms=dur_ms,
                keyframes_ms=tuple(keyframes),
            ),
        ),
        output_mp4_path=out_mp4,
        video_codec="hevc",
        temp_tag="hevc_test",
    )

    assert result.mp4_path.is_file() and result.size_bytes > 0
    assert result.thumb_path is not None and result.thumb_path.is_file()
    assert result.thumb_path.read_bytes()[:2] == b"\xff\xd8"

    probe = await _ffprobe_raw(out_mp4)
    v_streams = [s for s in probe["streams"] if s.get("codec_type") == "video"]
    assert len(v_streams) == 1
    assert v_streams[0]["codec_name"] == "hevc"
    assert v_streams[0].get("codec_tag_string") == "hvc1"
    assert int(v_streams[0]["width"]) == 640
    assert int(v_streams[0]["height"]) == 360
    assert float(probe["format"]["duration"]) >= 2.0

    atoms = _mp4_top_level_atoms(out_mp4)
    assert "moov" in atoms and "mdat" in atoms
    assert atoms.index("moov") < atoms.index("mdat"), f"Expected faststart, got atoms={atoms}"


async def test_real_ffmpeg_slice_cross_gap_concat(tmp_path: Path) -> None:
    part1 = tmp_path / "raw" / "part_001.flv"
    part2 = tmp_path / "raw" / "part_002.flv"
    part1.parent.mkdir(parents=True, exist_ok=True)
    await _generate_test_flv(
        part1, width=320, height=240, fps=30, duration_sec=3.0, video_codec="h264"
    )
    await _generate_test_flv(
        part2, width=320, height=240, fps=30, duration_sec=3.0, video_codec="h264"
    )

    out_mp4 = tmp_path / "clips" / "001_cross_gap.mp4"
    result = await export_slice_files(
        start_ms=1000,
        end_ms=8000,
        parts=(
            RawPartSliceInput(
                part_index=1,
                file_path=part1,
                logical_start_ms=0,
                logical_end_ms=3000,
                keyframes_ms=(0, 1000, 2000),
            ),
            RawPartSliceInput(
                part_index=2,
                file_path=part2,
                logical_start_ms=6000,  # 3000 ms gap between part1 and part2
                logical_end_ms=9000,
                keyframes_ms=(0, 1000, 2000),
            ),
        ),
        output_mp4_path=out_mp4,
        video_codec="h264",
        temp_tag="concat_test",
    )

    assert result.has_gap is True
    assert result.gap_ms == 3000
    assert result.mp4_path.is_file() and result.size_bytes > 0
    assert result.thumb_path is not None and result.thumb_path.read_bytes()[:2] == b"\xff\xd8"

    # Temp concat directories must be completely cleaned up
    leftover_tmp = list(out_mp4.parent.glob(".concat_*"))
    assert leftover_tmp == []

    probe = await _ffprobe_raw(out_mp4)
    assert float(probe["format"]["duration"]) >= 3.5
    atoms = _mp4_top_level_atoms(out_mp4)
    assert atoms.index("moov") < atoms.index("mdat")


async def test_real_ffmpeg_smart_cut_h264_and_hevc_precise_duration(tmp_path: Path) -> None:
    ffmpeg_bin = detect_ffmpeg()
    assert ffmpeg_bin is not None
    encoders = await detect_available_encoders(ffmpeg_bin)
    assert len(encoders) > 0
    # Cached second call returns identical frozenset object
    assert (await detect_available_encoders(ffmpeg_bin)) is encoders

    # Verify encoder selection fallback logic when hardware encoders are absent
    assert select_smart_cut_video_encoder("hevc", frozenset({"libx265"})) == "libx265"
    assert select_smart_cut_video_encoder("h264", frozenset({"libx264"})) == "libx264"

    # 1. H.264 smart_cut with non-keyframe start/end [1350ms, 3850ms] -> exact ~2.5s
    h264_flv = tmp_path / "raw" / "h264.flv"
    h264_flv.parent.mkdir(parents=True, exist_ok=True)
    await _generate_test_flv(
        h264_flv, width=360, height=640, fps=30, duration_sec=5.0, video_codec="h264"
    )
    out_h264 = tmp_path / "clips" / "smart_h264.mp4"
    res_h264 = await export_slice_files(
        start_ms=1350,
        end_ms=3850,
        parts=(
            RawPartSliceInput(
                part_index=1,
                file_path=h264_flv,
                logical_start_ms=0,
                logical_end_ms=5000,
                keyframes_ms=(0, 1000, 2000, 3000, 4000),
            ),
        ),
        output_mp4_path=out_h264,
        video_codec="h264",
        mode="smart_cut",
        bitrate_bps=1_800_000,
        temp_tag="smart_h264",
    )
    assert res_h264.actual_start_ms == 1350
    assert res_h264.actual_end_ms == 3850
    assert res_h264.mp4_path.is_file() and res_h264.size_bytes > 0
    assert res_h264.thumb_path is not None and res_h264.thumb_path.read_bytes()[:2] == b"\xff\xd8"

    probe_h264 = await _ffprobe_raw(out_h264)
    v_h264 = [s for s in probe_h264["streams"] if s.get("codec_type") == "video"][0]
    assert v_h264["codec_name"] == "h264"
    assert (int(v_h264["width"]), int(v_h264["height"])) == (360, 640)
    dur_h264 = float(probe_h264["format"]["duration"])
    assert 2.25 <= dur_h264 <= 2.75, f"Expected ~2.5s smart_cut duration, got {dur_h264}s"
    atoms_h264 = _mp4_top_level_atoms(out_h264)
    assert atoms_h264.index("moov") < atoms_h264.index("mdat")

    # 2. HEVC smart_cut -> verifies hvc1 tag, faststart, and precise duration
    hevc_flv = tmp_path / "raw" / "hevc.flv"
    await _generate_test_flv(
        hevc_flv, width=640, height=360, fps=30, duration_sec=5.0, video_codec="hevc"
    )
    out_hevc = tmp_path / "clips" / "smart_hevc.mp4"
    res_hevc = await export_slice_files(
        start_ms=1400,
        end_ms=3400,
        parts=(
            RawPartSliceInput(
                part_index=1,
                file_path=hevc_flv,
                logical_start_ms=0,
                logical_end_ms=5000,
                keyframes_ms=(0, 1000, 2000, 3000, 4000),
            ),
        ),
        output_mp4_path=out_hevc,
        video_codec="hevc",
        mode="smart_cut",
        temp_tag="smart_hevc",
    )
    assert res_hevc.actual_start_ms == 1400
    assert res_hevc.actual_end_ms == 3400
    probe_hevc = await _ffprobe_raw(out_hevc)
    v_hevc = [s for s in probe_hevc["streams"] if s.get("codec_type") == "video"][0]
    assert v_hevc["codec_name"] == "hevc"
    assert v_hevc.get("codec_tag_string") == "hvc1"
    dur_hevc = float(probe_hevc["format"]["duration"])
    assert 1.75 <= dur_hevc <= 2.25, f"Expected ~2.0s HEVC smart_cut duration, got {dur_hevc}s"
    atoms_hevc = _mp4_top_level_atoms(out_hevc)
    assert atoms_hevc.index("moov") < atoms_hevc.index("mdat")

    # Verify command builder explicitly passes -tag:v hvc1 for HEVC
    mapped = map_interval_to_parts(
        1400,
        3400,
        (
            RawPartSliceInput(
                part_index=1,
                file_path=hevc_flv,
                logical_start_ms=0,
                logical_end_ms=5000,
                keyframes_ms=(0, 1000, 2000, 3000, 4000),
            ),
        ),
    )
    cmd = build_single_smart_cut_command(
        ffmpeg_bin, mapped.segments[0], out_hevc, video_codec="hevc"
    )
    assert "-tag:v" in cmd and "hvc1" in cmd
    assert "+faststart" in cmd


async def test_real_ffmpeg_export_master_mp4_single_and_multi_part(tmp_path: Path) -> None:
    raw_dir = tmp_path / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)

    # 1. Single-part HEVC master export
    hevc_part = raw_dir / "part_hevc.flv"
    await _generate_test_flv(
        hevc_part, width=640, height=360, fps=30, duration_sec=3.0, video_codec="hevc"
    )
    master_hevc = tmp_path / "master_hevc.mp4"
    size_hevc = await export_master_mp4(
        parts=(
            RawPartSliceInput(
                part_index=1,
                file_path=hevc_part,
                logical_start_ms=0,
                logical_end_ms=3000,
            ),
        ),
        output_mp4_path=master_hevc,
        video_codec="hevc",
        temp_tag="single_hevc",
    )
    assert size_hevc == master_hevc.stat().st_size > 0
    probe_single = await _ffprobe_raw(master_hevc)
    v_single = [s for s in probe_single["streams"] if s.get("codec_type") == "video"][0]
    assert v_single["codec_name"] == "hevc"
    assert v_single.get("codec_tag_string") == "hvc1"
    assert float(probe_single["format"]["duration"]) >= 2.5
    atoms_single = _mp4_top_level_atoms(master_hevc)
    assert atoms_single.index("moov") < atoms_single.index("mdat")

    # 2. Multi-part H.264 concat master export
    p1 = raw_dir / "part_001.flv"
    p2 = raw_dir / "part_002.flv"
    await _generate_test_flv(
        p1, width=320, height=240, fps=30, duration_sec=2.5, video_codec="h264"
    )
    await _generate_test_flv(
        p2, width=320, height=240, fps=30, duration_sec=2.5, video_codec="h264"
    )

    master_multi = tmp_path / "master_multi.mp4"
    size_multi = await export_master_mp4(
        parts=(
            RawPartSliceInput(part_index=1, file_path=p1, logical_start_ms=0, logical_end_ms=2500),
            RawPartSliceInput(
                part_index=2, file_path=p2, logical_start_ms=5000, logical_end_ms=7500
            ),
        ),
        output_mp4_path=master_multi,
        video_codec="h264",
        temp_tag="multi_h264",
    )
    assert size_multi == master_multi.stat().st_size > 0
    assert list(tmp_path.glob(".master_concat_*")) == []
    probe_multi = await _ffprobe_raw(master_multi)
    assert float(probe_multi["format"]["duration"]) >= 4.5
    atoms_multi = _mp4_top_level_atoms(master_multi)
    assert atoms_multi.index("moov") < atoms_multi.index("mdat")
