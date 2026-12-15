"""Regression tests for LiveCut v0.1.0 P0-1 and P1-1/2/3/7/8/9 stability fixes."""

from __future__ import annotations

import asyncio
import errno
import io
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.config import AppConfig
from app.core.clock import FakeClock
from app.core.events import EventBus
from app.core.paths import disk_free_gb
from app.db.database import DatabaseManager
from app.main import create_app
from app.repositories import clips_repo, sessions_repo
from app.services.adapters.base import (
    DiscoveredStream,
    IngestSource,
    LiveEndedError,
    StreamMeta,
)
from app.services.media import slicer as slicer_mod
from app.services.media.flv import FlvParser
from app.services.media.master_writer import FlvMasterWriter, _DiskWriterThread
from app.services.media.slicer import (
    ClipSlicer,
    ExportResult,
    RawPartSliceInput,
    SliceJob,
    compute_slice_timeout_sec,
    export_slice_files,
)
from app.services.recorder import runtime as runtime_mod
from app.services.recorder.runtime import RecorderStateError, RecordRuntime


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


def _sample_flv_stream() -> bytes:
    return (
        _make_flv_header()
        + _make_flv_tag(18, b"\x02\x00\x0aonMetaData", 0)
        + _make_flv_tag(9, b"\x17\x00\x00\x00\x00\x01\x64\x00", 0)  # AVC seq hdr
        + _make_flv_tag(8, b"\xaf\x00\x12\x10", 0)  # AAC seq hdr
        + _make_flv_tag(9, b"\x17\x01\x00\x00\x00\x65\x88", 0)  # AVC keyframe 0ms
        + _make_flv_tag(8, b"\xaf\x01\xaa\xbb", 500)
        + _make_flv_tag(9, b"\x27\x01\x00\x00\x00\x41\x9a", 1000)
        + _make_flv_tag(9, b"\x17\x01\x00\x00\x00\x65\x88", 2000)  # AVC keyframe 2000ms
        + _make_flv_tag(9, b"\x17\x01\x00\x00\x00\x65\x88", 4000)  # AVC keyframe 4000ms
        + _make_flv_tag(8, b"\xaf\x01\xcc\xdd", 5500)  # audio 5500ms
    )


def _dummy_stream_meta() -> StreamMeta:
    return StreamMeta(
        stream_url="http://example.invalid/live.flv",
        protocol="flv",
        quality_label="ORIGIN",
        headers={},
        coded_width=1080,
        coded_height=1920,
        rotation=0,
        display_width=1080,
        display_height=1920,
        orientation="portrait",
        fps=30.0,
        video_codec="h264",
        audio_codec="aac",
        bitrate_bps=2_000_000,
    )


class _FakePipe:
    """Minimal IngestPipe stand-in for deterministic reconnect & disk-error tests."""

    def __init__(self, *, flv_chunks: list[bytes] | None = None, hold_open: bool = True) -> None:
        self.first_data_event = asyncio.Event()
        self.exited = asyncio.Event()
        self.last_stderr = ""
        self.returncode: int | None = None
        self._chunks = list(flv_chunks) if flv_chunks is not None else [_sample_flv_stream()]
        self._hold_open = hold_open
        self._stop_evt = asyncio.Event()

    async def start_url(self, url: str, *, headers: dict[str, str] | None = None) -> None:
        self.first_data_event.set()

    async def start_sim(self, spec: Any) -> None:
        self.first_data_event.set()

    async def flv_stream(self) -> AsyncIterator[bytes]:
        for chunk in self._chunks:
            yield chunk
        if self._hold_open:
            await self._stop_evt.wait()
        self.returncode = 0
        self.exited.set()

    def trigger_drop(self) -> None:
        self.returncode = 1
        self._stop_evt.set()
        self.exited.set()

    async def stop(self) -> None:
        self._stop_evt.set()
        self.exited.set()


# ---------------------------------------------------------------------------
# P0-1: Master export & open-dir must NOT require ASR model under clean HOME
# ---------------------------------------------------------------------------


async def test_p0_1_master_export_and_open_dir_without_asr_model(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Verify hermetic HOME fixture is active and has no ASR model installed
    assert not (Path.home() / ".live-auto").exists()
    assert not (Path.home() / ".live-stream-cut").exists()

    async def _fake_export_master_mp4(
        *,
        parts: Any,
        output_mp4_path: Path,
        video_codec: str,
        ffmpeg_path: Path | None = None,
        timeout_sec: float = 600.0,
        temp_tag: str = "master",
    ) -> int:
        output_mp4_path.write_bytes(b"fake-mp4-data")
        return output_mp4_path.stat().st_size

    monkeypatch.setattr(runtime_mod, "export_master_mp4", _fake_export_master_mp4)

    data_root = tmp_path / "data"
    db = DatabaseManager(data_root=data_root)
    await db.migrate()
    rec_root = (data_root / "recordings").resolve()
    sess_dir = rec_root / "2026-12-14_100000_room_123_abcd1234"
    (sess_dir / "raw").mkdir(parents=True, exist_ok=True)
    (sess_dir / "clips").mkdir(parents=True, exist_ok=True)
    (sess_dir / "raw" / "part_001.flv").write_bytes(_sample_flv_stream())

    await sessions_repo.create_session(
        db.conn,
        session_id="ses_p01_real",
        room_id="123",
        room_ref="123",
        room_title="无模型测试间",
        dir_rel_path=sess_dir.name,
        base_dir=str(rec_root),
        orientation="portrait",
        width=1080,
        height=1920,
        coded_width=1080,
        coded_height=1920,
        video_codec="h264",
        audio_codec="aac",
        status="stopped",
    )
    part = await sessions_repo.create_raw_part(
        db.conn,
        session_id="ses_p01_real",
        part_index=1,
        file_name="part_001.flv",
        logical_start_ms=0,
    )
    await sessions_repo.update_raw_part(
        db.conn,
        str(part["id"]),
        logical_end_ms=5500,
        duration_ms=5500,
        size_bytes=(sess_dir / "raw" / "part_001.flv").stat().st_size,
        keyframes_ms=[0, 2000, 4000],
    )
    await db.close()

    app = create_app(config=AppConfig(mode="real", data_root=data_root))
    with TestClient(app) as client:
        # 1) Master export succeeds with NO ASR model
        exp_resp = client.post("/api/sessions/ses_p01_real/export-master")
        assert exp_resp.status_code == 200, exp_resp.text
        assert exp_resp.json()["master_export_status"] == "exporting"

        # 2) Subtitle transcription STILL requires ASR model -> 409
        sub_resp = client.post("/api/sessions/ses_p01_real/subtitles")
        assert sub_resp.status_code == 409
        assert "自动字幕组件尚未下载" in sub_resp.json()["detail"]

        # 3) open-dir translates FileNotFoundError -> 404 and RecorderStateError -> 409
        rt: RecordRuntime = app.state.runtime
        orig_resolve = rt.resolve_session_directory

        async def _raise_fnf(_sid: str) -> Path:
            raise FileNotFoundError("目录已丢失")

        monkeypatch.setattr(rt, "resolve_session_directory", _raise_fnf)
        resp_404 = client.post("/api/sessions/ses_p01_real/open-dir")
        assert resp_404.status_code == 404

        async def _raise_state(_sid: str) -> Path:
            raise RecorderStateError("状态冲突")

        monkeypatch.setattr(rt, "resolve_session_directory", _raise_state)
        resp_409 = client.post("/api/sessions/ses_p01_real/open-dir")
        assert resp_409.status_code == 409

        # Restore and verify resolve_session_directory works without ASR model
        monkeypatch.setattr(rt, "resolve_session_directory", orig_resolve)
        resolved = await orig_resolve("ses_p01_real")
        assert resolved == sess_dir.resolve()


# ---------------------------------------------------------------------------
# P1-1: Reconnect retry budget (>3 failures) & immediate stop on LiveEndedError
# ---------------------------------------------------------------------------


async def test_p1_1_reconnect_retries_beyond_3_failures_until_budget_expires(
    tmp_path: Path,
) -> None:
    db = DatabaseManager(data_root=tmp_path)
    await db.migrate()
    events = EventBus()
    pipes: list[_FakePipe] = []

    class _AlwaysFailAfterConnectAdapter:
        platform = "douyin"

        def __init__(self) -> None:
            self.discover_calls = 0

        async def discover(self, room_ref: str) -> DiscoveredStream:
            self.discover_calls += 1
            if self.discover_calls == 1:
                meta = _dummy_stream_meta()
                return DiscoveredStream(
                    platform="douyin",
                    room_id="r1",
                    room_ref=room_ref,
                    room_title="断流测试间",
                    meta=meta,
                    source=IngestSource(kind="url", url=meta.stream_url),
                )
            raise RuntimeError(f"transient wifi drop #{self.discover_calls}")

        async def check_live_ended(self) -> bool:
            return False

        async def close(self) -> None:
            pass

    adapter = _AlwaysFailAfterConnectAdapter()

    def _pipe_factory() -> Any:
        p = _FakePipe()
        pipes.append(p)
        return p

    rt = RecordRuntime(
        conn=db.conn,
        events=events,
        config=AppConfig(mode="real", data_root=tmp_path),
        adapter_factory=lambda _ref: adapter,
        pipe_factory=_pipe_factory,
        live_ended_poll_interval_sec=0.1,
        reconnect_budget_sec=0.45,
    )
    try:
        await rt.connect("r1")
        rt._reconnect_backoff_sec = (0.05, 0.06)
        assert len(pipes) == 1
        pipes[0].trigger_drop()

        # Wait for budget to expire and transition to ended
        deadline = asyncio.get_running_loop().time() + 5.0
        while asyncio.get_running_loop().time() < deadline:
            if rt.connection_state == "ended":
                break
            await asyncio.sleep(0.03)

        assert rt.connection_state == "ended"
        # 1 initial connect + at least 5 reconnect retries (> old hardcoded max_failures=3!)
        reconnect_attempts = adapter.discover_calls - 1
        assert reconnect_attempts >= 5, f"Expected >3 retries, got {reconnect_attempts}"
    finally:
        await rt.shutdown()
        await db.close()


async def test_p1_1_reconnect_stops_immediately_on_live_ended_error(tmp_path: Path) -> None:
    db = DatabaseManager(data_root=tmp_path)
    await db.migrate()
    events = EventBus()
    pipes: list[_FakePipe] = []

    class _LiveEndedOnReconnectAdapter:
        platform = "douyin"

        def __init__(self) -> None:
            self.discover_calls = 0

        async def discover(self, room_ref: str) -> DiscoveredStream:
            self.discover_calls += 1
            if self.discover_calls == 1:
                meta = _dummy_stream_meta()
                return DiscoveredStream(
                    platform="douyin",
                    room_id="r2",
                    room_ref=room_ref,
                    room_title="下播测试间",
                    meta=meta,
                    source=IngestSource(kind="url", url=meta.stream_url),
                )
            raise LiveEndedError("主播已下播")

        async def check_live_ended(self) -> bool:
            return False

        async def close(self) -> None:
            pass

    def _pipe_factory() -> Any:
        p = _FakePipe()
        pipes.append(p)
        return p

    adapter = _LiveEndedOnReconnectAdapter()
    rt = RecordRuntime(
        conn=db.conn,
        events=events,
        config=AppConfig(mode="real", data_root=tmp_path),
        adapter_factory=lambda _ref: adapter,
        pipe_factory=_pipe_factory,
        live_ended_poll_interval_sec=0.1,
        reconnect_budget_sec=240.0,
    )
    try:
        await rt.connect("r2")
        rt._reconnect_backoff_sec = (0.05, 0.5)
        pipes[0].trigger_drop()

        deadline = asyncio.get_running_loop().time() + 3.0
        while asyncio.get_running_loop().time() < deadline:
            if rt.connection_state == "ended":
                break
            await asyncio.sleep(0.02)

        assert rt.connection_state == "ended"
        # Should stop right after the single LiveEndedError reconnect attempt
        assert adapter.discover_calls == 2
    finally:
        await rt.shutdown()
        await db.close()


# ---------------------------------------------------------------------------
# P1-2: Disk write error propagation, OSError-safe stop, disk_free_gb boundary
# ---------------------------------------------------------------------------


class _FailingBinaryIO(io.BytesIO):
    """In-memory BinaryIO that fails with ENOSPC once write threshold is exceeded."""

    def __init__(self, fail_after_writes: int = 1) -> None:
        super().__init__()
        self._writes = 0
        self._fail_after = fail_after_writes

    def write(self, b: Any) -> int:
        self._writes += 1
        if self._writes > self._fail_after:
            raise OSError(errno.ENOSPC, "No space left on device")
        return super().write(b)


async def test_p1_2_master_writer_error_property_and_runtime_auto_stop(tmp_path: Path) -> None:
    # 1) Direct FlvMasterWriter.error exposure without waiting for close()
    writer = FlvMasterWriter()
    parser = FlvParser()
    init_tags = parser.feed(_sample_flv_stream())
    writer.on_parsed_tags(parser.header, init_tags)

    failing_fh = _FailingBinaryIO(fail_after_writes=1)
    disk_thread = _DiskWriterThread(
        failing_fh,
        file_path=tmp_path / "part_001.flv",
        flush_interval_sec=0.1,
    )
    writer._writer = disk_thread
    writer._header_written = True
    writer._base_ts_ms = 0

    # First batch succeeds
    extra1 = parser.feed(_make_flv_tag(9, b"\x17\x01\x00\x00\x00\x65\x88", 6000))
    writer.on_parsed_tags(None, extra1)
    await disk_thread.flush()
    assert writer.error is None

    # Second batch triggers ENOSPC
    extra2 = parser.feed(_make_flv_tag(9, b"\x17\x01\x00\x00\x00\x65\x88", 7000))
    writer.on_parsed_tags(None, extra2)
    deadline = asyncio.get_running_loop().time() + 2.0
    while asyncio.get_running_loop().time() < deadline and writer.error is None:
        await asyncio.sleep(0.02)

    assert isinstance(writer.error, OSError)
    assert writer.error.errno == errno.ENOSPC

    with pytest.raises(OSError):
        await writer.stop_part()
    assert isinstance(writer.error, OSError)


async def test_p1_2_runtime_handles_oserror_during_stop_and_tick_auto_stop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = DatabaseManager(data_root=tmp_path)
    await db.migrate()
    events = EventBus()
    alerts: list[dict[str, Any]] = []

    async def _collect_alerts() -> None:
        async with events.subscribe() as queue:
            while True:
                ev = await queue.get()
                if ev.type == "alert":
                    alerts.append(ev.data)

    collector = asyncio.create_task(_collect_alerts())
    await asyncio.sleep(0)
    pipes: list[_FakePipe] = []

    def _pipe_factory() -> Any:
        p = _FakePipe()
        pipes.append(p)
        return p

    class _SimpleAdapter:
        platform = "douyin"

        async def discover(self, room_ref: str) -> DiscoveredStream:
            meta = _dummy_stream_meta()
            return DiscoveredStream(
                platform="douyin",
                room_id="disk_err",
                room_ref=room_ref,
                room_title="磁盘异常测试",
                meta=meta,
                source=IngestSource(kind="url", url=meta.stream_url),
            )

        async def check_live_ended(self) -> bool:
            return False

        async def close(self) -> None:
            pass

    rt = RecordRuntime(
        conn=db.conn,
        events=events,
        config=AppConfig(mode="real", data_root=tmp_path),
        adapter_factory=lambda _ref: _SimpleAdapter(),
        pipe_factory=_pipe_factory,
        tick_interval_sec=0.1,
    )
    try:
        await rt.connect("disk_err")
        # Wait for prebuffer to populate
        for _ in range(50):
            if rt.master_writer.has_prebuffer:
                break
            await asyncio.sleep(0.02)

        start_res = await rt.start_record()
        sid = start_res.session_id
        assert rt.snapshot().record_state == "recording"

        # Inject a simulated disk write error into the active writer thread so
        # master_writer.error becomes non-None AND stop_part() raises OSError.
        assert rt.master_writer._writer is not None
        rt.master_writer._writer._error = OSError(errno.ENOSPC, "No space left on device")

        # Tick loop must detect error, emit alert, and stop recording WITHOUT crashing
        deadline = asyncio.get_running_loop().time() + 3.0
        while asyncio.get_running_loop().time() < deadline:
            if rt.snapshot().record_state == "stopped" and any(
                a.get("kind") == "disk_write_error" for a in alerts
            ):
                break
            await asyncio.sleep(0.05)

        assert rt.snapshot().record_state == "stopped"
        assert any(
            a.get("kind") == "disk_write_error"
            and "写入录像文件失败，已自动停止录制" in str(a.get("message", ""))
            for a in alerts
        )
        session = await sessions_repo.get_session(db.conn, sid)
        assert session is not None
        assert session["status"] == "stopped"
    finally:
        collector.cancel()
        await rt.shutdown()
        await db.close()


def test_p1_2_disk_free_gb_unmounted_volumes_and_stop_at(tmp_path: Path) -> None:
    assert disk_free_gb("/Volumes/__nonexistent_nas_xyz__/livecut") == 0.0
    assert disk_free_gb("/Volumes/__nonexistent_nas_xyz__") == 0.0
    # Existing local filesystem with non-existent child subdirs still reports positive GB
    assert disk_free_gb(tmp_path / "nonexistent_a" / "nonexistent_b") > 0.0
    # Custom stop_at boundary prevents climbing past a missing root
    missing_root = tmp_path / "missing_mount"
    assert disk_free_gb(missing_root / "sub" / "dir", stop_at=missing_root) == 0.0


# ---------------------------------------------------------------------------
# P1-3: Mid-stream sequence header change written into FLV stream
# ---------------------------------------------------------------------------


async def test_p1_3_master_writer_writes_midstream_sequence_header_changes(
    tmp_path: Path,
) -> None:
    writer = FlvMasterWriter()
    parser = FlvParser()

    v_seq_1 = b"\x17\x00\x00\x00\x00\x01\x64\x00\x1f"
    v_seq_2 = b"\x17\x00\x00\x00\x00\x01\x64\x00\x28"  # changed profile/resolution
    a_seq_1 = b"\xaf\x00\x12\x10"
    a_seq_2 = b"\xaf\x00\x11\x90"  # changed audio sample rate/config

    part_path = tmp_path / "part_001.flv"
    await writer.start_part(part_path, logical_start_ms=0)

    initial_bytes = (
        _make_flv_header()
        + _make_flv_tag(9, v_seq_1, 0)
        + _make_flv_tag(8, a_seq_1, 0)
        + _make_flv_tag(9, b"\x17\x01\x00\x00\x00\x65\x88", 1000)  # base_ts = 1000 -> rel 0
        + _make_flv_tag(9, b"\x27\x01\x00\x00\x00\x41\x9a", 1500)  # rel 500
        # Duplicate identical v_seq_1 should NOT be re-emitted
        + _make_flv_tag(9, v_seq_1, 2000)
        # Changed video & audio sequence headers mid-stream MUST be emitted with rebased ts
        + _make_flv_tag(9, v_seq_2, 2500)  # rel 1500
        + _make_flv_tag(8, a_seq_2, 2600)  # rel 1600
        + _make_flv_tag(9, b"\x17\x01\x00\x00\x00\x65\x99", 3000)  # rel 2000
    )
    tags = parser.feed(initial_bytes)
    writer.on_parsed_tags(parser.header, tags)
    await writer.stop_part()

    reparsed_parser = FlvParser()
    out_tags = reparsed_parser.feed(part_path.read_bytes())

    v_seqs = [t for t in out_tags if t.is_video and t.is_sequence_header]
    a_seqs = [t for t in out_tags if t.is_audio and t.is_sequence_header]

    assert [t.data for t in v_seqs] == [v_seq_1, v_seq_2]
    assert [t.timestamp_ms for t in v_seqs] == [0, 1500]
    assert [t.data for t in a_seqs] == [a_seq_1, a_seq_2]
    assert [t.timestamp_ms for t in a_seqs] == [0, 1600]


# ---------------------------------------------------------------------------
# P1-7: Unique slicer temp paths, per-clip task cancellation, master export dedup
# ---------------------------------------------------------------------------


async def test_p1_7_unique_slicer_temp_names_and_same_clip_cancellation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    part_path = tmp_path / "part_001.flv"
    part_path.write_bytes(_sample_flv_stream())
    out_mp4 = tmp_path / "clips" / "001_000000-000005.mp4"

    seen_tmp_outputs: list[Path] = []

    async def _fake_run_ffmpeg(cmd: list[str], *, timeout_sec: float) -> tuple[int, str]:
        out_path = Path(cmd[-1])
        if out_path.suffix == ".mp4":
            seen_tmp_outputs.append(out_path)
            out_path.write_bytes(b"mp4-content")
        elif out_path.suffix == ".jpg":
            out_path.write_bytes(b"jpg-content")
        return 0, ""

    monkeypatch.setattr(slicer_mod, "_run_ffmpeg", _fake_run_ffmpeg)

    part = RawPartSliceInput(
        part_index=1,
        file_path=part_path,
        logical_start_ms=0,
        logical_end_ms=5500,
        keyframes_ms=(0, 2000, 4000),
    )
    await export_slice_files(
        start_ms=0,
        end_ms=5000,
        parts=(part,),
        output_mp4_path=out_mp4,
        video_codec="h264",
        ffmpeg_path=Path("/usr/bin/ffmpeg"),
    )
    await export_slice_files(
        start_ms=0,
        end_ms=5000,
        parts=(part,),
        output_mp4_path=out_mp4,
        video_codec="h264",
        ffmpeg_path=Path("/usr/bin/ffmpeg"),
    )
    assert len(seen_tmp_outputs) == 2
    assert seen_tmp_outputs[0] != seen_tmp_outputs[1]
    assert seen_tmp_outputs[0].name.startswith(f".{out_mp4.stem}.")
    assert seen_tmp_outputs[0].name.endswith(".tmp.mp4")

    # Test ClipSlicer cancels in-flight task when same clip_id is re-enqueued (rapid recut)
    db = DatabaseManager(data_root=tmp_path / "db")
    await db.migrate()
    await sessions_repo.create_session(
        db.conn,
        session_id="ses_p17",
        room_id="r",
        room_ref="r",
        room_title="t",
        dir_rel_path="d",
        orientation="portrait",
        width=1080,
        height=1920,
        coded_width=1080,
        coded_height=1920,
        video_codec="h264",
        status="stopped",
    )
    clip = await clips_repo.create_clip(
        db.conn,
        session_id="ses_p17",
        seq_no=1,
        start_ms=0,
        end_ms=3000,
        file_name="001.mp4",
    )
    cid = str(clip["id"])

    first_started = asyncio.Event()
    first_cancelled = False

    async def _fake_export_slice_files(**kwargs: Any) -> ExportResult:
        nonlocal first_cancelled
        end_ms = int(kwargs["end_ms"])
        if end_ms == 3000:
            first_started.set()
            try:
                await asyncio.sleep(10.0)
            except asyncio.CancelledError:
                first_cancelled = True
                raise
        return ExportResult(
            mp4_path=out_mp4,
            thumb_path=None,
            size_bytes=end_ms,
            actual_start_ms=0,
            actual_end_ms=end_ms,
            has_gap=False,
            gap_ms=0,
        )

    monkeypatch.setattr(slicer_mod, "export_slice_files", _fake_export_slice_files)

    slicer = ClipSlicer(conn=db.conn, max_concurrency=2)
    try:
        t1 = slicer.enqueue(
            SliceJob(
                clip_id=cid,
                session_id="ses_p17",
                start_ms=0,
                end_ms=3000,
                parts=(part,),
                output_mp4_path=out_mp4,
                video_codec="h264",
            )
        )
        await asyncio.wait_for(first_started.wait(), timeout=2.0)

        t2 = slicer.enqueue(
            SliceJob(
                clip_id=cid,
                session_id="ses_p17",
                start_ms=0,
                end_ms=4500,
                parts=(part,),
                output_mp4_path=out_mp4,
                video_codec="h264",
            )
        )
        await slicer.wait_idle(timeout_sec=5.0)
        assert t1.cancelled()
        assert first_cancelled is True
        assert t2.done() and not t2.cancelled()

        final_clip = await clips_repo.get_clip(db.conn, cid)
        assert final_clip is not None
        assert final_clip["status"] == "ready"
        assert final_clip["actual_end_ms"] == 4500
        assert final_clip["size_bytes"] == 4500
    finally:
        await slicer.shutdown()
        await db.close()


async def test_p1_7_concurrent_export_session_master_deduplicated(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = DatabaseManager(data_root=tmp_path)
    await db.migrate()
    rec_root = (tmp_path / "recordings").resolve()
    sess_dir = rec_root / "2026-12-14_100000_dedup"
    (sess_dir / "raw").mkdir(parents=True, exist_ok=True)
    (sess_dir / "raw" / "part_001.flv").write_bytes(_sample_flv_stream())

    await sessions_repo.create_session(
        db.conn,
        session_id="ses_dedup",
        room_id="1",
        room_ref="1",
        room_title="并发母带导出",
        dir_rel_path=sess_dir.name,
        base_dir=str(rec_root),
        orientation="portrait",
        width=1080,
        height=1920,
        coded_width=1080,
        coded_height=1920,
        video_codec="h264",
        status="stopped",
    )
    await sessions_repo.create_raw_part(
        db.conn,
        session_id="ses_dedup",
        part_index=1,
        file_name="part_001.flv",
        logical_start_ms=0,
    )

    calls = 0
    release = asyncio.Event()

    async def _slow_export_master_mp4(
        *,
        parts: Any,
        output_mp4_path: Path,
        video_codec: str,
        ffmpeg_path: Path | None = None,
        timeout_sec: float = 600.0,
        temp_tag: str = "master",
    ) -> int:
        nonlocal calls
        calls += 1
        await release.wait()
        output_mp4_path.write_bytes(b"master-mp4")
        return output_mp4_path.stat().st_size

    monkeypatch.setattr(runtime_mod, "export_master_mp4", _slow_export_master_mp4)

    rt = RecordRuntime(
        conn=db.conn,
        events=EventBus(),
        config=AppConfig(mode="real", data_root=tmp_path),
    )
    try:
        # Simulate triple-click hitting export_session_master concurrently
        await asyncio.gather(
            rt.export_session_master("ses_dedup"),
            rt.export_session_master("ses_dedup"),
            rt.export_session_master("ses_dedup"),
        )
        # Allow spawned task to enter _slow_export_master_mp4
        await asyncio.sleep(0.05)
        assert calls == 1
        assert "ses_dedup" in rt._master_exporting_sessions

        release.set()
        task = rt._master_export_tasks.get("ses_dedup")
        if task is not None:
            await task

        assert calls == 1
        assert "ses_dedup" not in rt._master_exporting_sessions
        sess = await sessions_repo.get_session(db.conn, "ses_dedup")
        assert sess is not None
        assert sess["master_export_status"] == "ready"
    finally:
        await rt.shutdown()
        await db.close()


# ---------------------------------------------------------------------------
# P1-8: smart_cut timeout scaling
# ---------------------------------------------------------------------------


async def test_p1_8_smart_cut_timeout_scales_with_clip_duration(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert compute_slice_timeout_sec(600.0, mode="copy") == 120.0
    assert compute_slice_timeout_sec(10.0, mode="smart_cut") == 120.0
    assert compute_slice_timeout_sec(60.0, mode="smart_cut") == 300.0
    assert compute_slice_timeout_sec(600.0, mode="smart_cut") == 1800.0
    assert compute_slice_timeout_sec(60.0, mode="smart_cut", is_software_fallback=True) >= 300.0
    assert compute_slice_timeout_sec(600.0, mode="smart_cut", is_software_fallback=True) >= 1800.0

    part_path = tmp_path / "part_001.flv"
    part_path.write_bytes(_sample_flv_stream())
    out_mp4 = tmp_path / "long_clip.mp4"

    recorded_timeouts: list[float] = []

    async def _fake_detect_encoders(_ffmpeg: Any) -> frozenset[str]:
        return frozenset({"h264_videotoolbox", "libx264"})

    async def _fake_run_ffmpeg(cmd: list[str], *, timeout_sec: float) -> tuple[int, str]:
        out = Path(cmd[-1])
        if out.suffix == ".mp4":
            recorded_timeouts.append(timeout_sec)
            # Fail hardware encoder on first call to exercise software fallback budget
            if len(recorded_timeouts) == 1:
                return 1, "hw encoder unavailable"
            out.write_bytes(b"ok")
            return 0, ""
        return 0, ""

    monkeypatch.setattr(slicer_mod, "detect_available_encoders", _fake_detect_encoders)
    monkeypatch.setattr(slicer_mod, "_run_ffmpeg", _fake_run_ffmpeg)

    part = RawPartSliceInput(
        part_index=1,
        file_path=part_path,
        logical_start_ms=0,
        logical_end_ms=600_000,
        keyframes_ms=(0, 2000),
    )
    await export_slice_files(
        start_ms=0,
        end_ms=600_000,
        parts=(part,),
        output_mp4_path=out_mp4,
        video_codec="h264",
        mode="smart_cut",
        ffmpeg_path=Path("/usr/bin/ffmpeg"),
    )
    assert len(recorded_timeouts) >= 1
    assert recorded_timeouts[0] == 1800.0
    if len(recorded_timeouts) >= 2:
        assert recorded_timeouts[1] >= 1800.0


# ---------------------------------------------------------------------------
# P1-9: Crash recovery resets stuck clips & repairs 0-duration FLV part/session
# ---------------------------------------------------------------------------


async def test_p1_9_crash_recovery_resets_stuck_clips_and_repairs_flv_duration(
    tmp_path: Path,
) -> None:
    db = DatabaseManager(data_root=tmp_path)
    await db.migrate()
    clock = FakeClock()

    rec_root = (tmp_path / "recordings").resolve()
    sess_dir = rec_root / "2026-12-14_100000_crashed"
    raw_dir = sess_dir / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)

    # Write a valid FLV stream plus a truncated trailing tag simulating an unclean crash
    flv_bytes = _sample_flv_stream() + b"\x09\x00\x01\x00\x00\x17\x70"
    flv_path = raw_dir / "part_001.flv"
    flv_path.write_bytes(flv_bytes)

    await sessions_repo.create_session(
        db.conn,
        session_id="ses_crash",
        room_id="99",
        room_ref="99",
        room_title="崩溃恢复测试",
        dir_rel_path=sess_dir.name,
        base_dir=str(rec_root),
        orientation="portrait",
        width=1080,
        height=1920,
        coded_width=1080,
        coded_height=1920,
        video_codec="h264",
        status="recording",
        clock=clock,
    )
    part = await sessions_repo.create_raw_part(
        db.conn,
        session_id="ses_crash",
        part_index=1,
        file_name="part_001.flv",
        logical_start_ms=0,
        clock=clock,
    )

    queued_clip = await clips_repo.create_clip(
        db.conn,
        session_id="ses_crash",
        seq_no=1,
        start_ms=0,
        end_ms=2000,
        file_name="001.mp4",
        status="queued",
        clock=clock,
    )
    exporting_clip = await clips_repo.create_clip(
        db.conn,
        session_id="ses_crash",
        seq_no=2,
        start_ms=2000,
        end_ms=4000,
        file_name="002.mp4",
        status="exporting",
        clock=clock,
    )
    ready_clip = await clips_repo.create_clip(
        db.conn,
        session_id="ses_crash",
        seq_no=3,
        start_ms=4000,
        end_ms=5000,
        file_name="003.mp4",
        status="ready",
        clock=clock,
    )

    recovered = await sessions_repo.recover_crashed_sessions(
        db.conn,
        recordings_root=rec_root,
        clock=clock,
    )
    assert recovered == ["ses_crash"]

    # Stuck clips reset to failed with retryable message; ready clip untouched
    q_after = await clips_repo.get_clip(db.conn, str(queued_clip["id"]))
    e_after = await clips_repo.get_clip(db.conn, str(exporting_clip["id"]))
    r_after = await clips_repo.get_clip(db.conn, str(ready_clip["id"]))
    assert q_after is not None and q_after["status"] == "failed"
    assert q_after["error"] == "LiveCut 上次意外退出，这项任务没有完成，请点击重试"
    assert e_after is not None and e_after["status"] == "failed"
    assert e_after["error"] == "LiveCut 上次意外退出，这项任务没有完成，请点击重试"
    assert r_after is not None and r_after["status"] == "ready"

    # Active part & session duration_ms + keyframes repaired from on-disk FLV
    part_after = await sessions_repo.get_raw_part(db.conn, str(part["id"]))
    assert part_after is not None
    assert part_after["size_bytes"] == len(flv_bytes)
    assert part_after["duration_ms"] == 5500
    assert part_after["logical_end_ms"] == 5500
    assert part_after["keyframes_ms"] == [0, 2000, 4000]

    sess_after = await sessions_repo.get_session(db.conn, "ses_crash")
    assert sess_after is not None
    assert sess_after["status"] == "crash_recovered"
    assert sess_after["duration_ms"] == 5500

    await db.close()
