"""M3 integration tests: base_dir isolation, drop rollover, master MP4, recut, retention."""

from __future__ import annotations

import json
import subprocess
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from app.config import AppConfig, strip_proxy_env
from app.core.clock import FakeClock
from app.core.paths import detect_ffprobe
from app.db.database import DatabaseManager
from app.main import create_app
from app.repositories import clips_repo, params_repo, sessions_repo
from app.services.adapters.base import DiscoveredStream, IngestSource, Orientation, StreamMeta
from app.services.media.ingest_pipe import SimStreamSpec


def _ffprobe_info(mp4_path: Path) -> tuple[int, int, str, float]:
    ffprobe_bin = detect_ffprobe()
    assert ffprobe_bin is not None
    proc = subprocess.run(
        [
            str(ffprobe_bin),
            "-v",
            "quiet",
            "-print_format",
            "json",
            "-show_streams",
            "-show_format",
            str(mp4_path),
        ],
        capture_output=True,
        check=True,
        timeout=10.0,
        env=strip_proxy_env(),
    )
    payload: dict[str, Any] = json.loads(proc.stdout.decode("utf-8"))
    v_streams = [s for s in payload["streams"] if s.get("codec_type") == "video"]
    assert len(v_streams) == 1
    vs = v_streams[0]
    return (
        int(vs["width"]),
        int(vs["height"]),
        str(vs["codec_name"]),
        float(payload["format"]["duration"]),
    )


def _wait_segment_ms(client: TestClient, target_ms: int, timeout_sec: float = 12.0) -> int:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        snap = client.get("/api/session/snapshot").json()
        seg_ms = int(snap["current_segment_ms"])
        if seg_ms >= target_ms:
            return seg_ms
        time.sleep(0.08)
    snap = client.get("/api/session/snapshot").json()
    raise AssertionError(
        f"Timed out waiting for current_segment_ms >= {target_ms}; got {snap['current_segment_ms']}"
    )


def _wait_all_clips_ready(
    client: TestClient,
    session_id: str,
    expected_count: int,
    timeout_sec: float = 25.0,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        detail = client.get(f"/api/sessions/{session_id}").json()
        clips = detail["clips"]
        if len(clips) == expected_count and all(c["status"] in ("ready", "failed") for c in clips):
            failed = [c for c in clips if c["status"] == "failed"]
            assert not failed, f"Clip export failed: {failed}"
            return detail
        time.sleep(0.1)
    detail = client.get(f"/api/sessions/{session_id}").json()
    raise AssertionError(f"Timed out waiting for {expected_count} ready clips: {detail['clips']}")


def _wait_clip_ready(
    client: TestClient,
    session_id: str,
    clip_id: str,
    timeout_sec: float = 25.0,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        detail = client.get(f"/api/sessions/{session_id}").json()
        for clip in detail["clips"]:
            if clip["id"] == clip_id:
                if clip["status"] == "failed":
                    raise AssertionError(f"Clip {clip_id} failed: {clip['error']}")
                if clip["status"] == "ready":
                    return clip
        time.sleep(0.1)
    raise AssertionError(f"Timed out waiting for clip {clip_id} to become ready")


def _wait_master_ready(
    client: TestClient,
    session_id: str,
    timeout_sec: float = 25.0,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        detail = client.get(f"/api/sessions/{session_id}").json()
        status = detail["master_export_status"]
        if status == "failed":
            raise AssertionError(f"Master export failed: {detail['master_export_error']}")
        if status == "ready":
            return detail
        time.sleep(0.1)
    raise AssertionError(f"Timed out waiting for master MP4 ready for {session_id}")


def _wait_prebuffer(rt: Any, timeout_sec: float = 5.0) -> None:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline and not rt.master_writer.has_prebuffer:
        time.sleep(0.05)


def test_m3_recordings_dir_switch_and_base_dir_isolation(tmp_path: Path) -> None:
    """Switching recordings_dir isolates new sessions while keeping old & legacy sessions usable."""
    cfg = AppConfig(mode="sim", data_root=tmp_path)
    app = create_app(config=cfg)

    with TestClient(app) as client:
        # 1. Check initial settings include default_recordings_dir & raw_retention_days
        s0 = client.get("/api/settings").json()
        default_rec = (tmp_path / "recordings").resolve()
        assert Path(s0["recordings_dir"]).resolve() == default_rec
        assert Path(s0["default_recordings_dir"]).resolve() == default_rec
        assert s0["raw_retention_days"] == 0

        # Invalid recordings_dir (existing regular file) must fail with 422
        blocking_file = tmp_path / "not_a_dir.txt"
        blocking_file.write_text("x", encoding="utf-8")
        bad_put = client.put("/api/settings", json={"recordings_dir": str(blocking_file)})
        assert bad_put.status_code == 422

        # 2. Record Session A in default recordings_dir
        assert (
            client.post(
                "/api/session/connect",
                json={"room_ref": "sim:portrait?w=320&h=568&fps=30", "room_name": "老目录场次"},
            ).status_code
            == 200
        )
        _wait_prebuffer(app.state.runtime)
        ses_a_id = client.post("/api/session/record/start").json()["session_id"]
        _wait_segment_ms(client, 1100)
        stop_a = client.post("/api/session/record/stop", json={"export_tail": True})
        assert stop_a.status_code == 200
        detail_a = _wait_all_clips_ready(client, ses_a_id, expected_count=1)
        assert Path(detail_a["base_dir"]).resolve() == default_rec
        clip_a_id = detail_a["clips"][0]["id"]

        # Also simulate a legacy DB row with empty base_dir pointing at Session A's folder
        async def _clear_base_dir() -> None:
            await sessions_repo.update_session(app.state.db.conn, ses_a_id, base_dir="")

        # Keep another session with explicit base_dir by recording a second one, or test both:
        # First switch recordings_dir to custom_recs
        custom_recs = (tmp_path / "custom_recordings_root").resolve()
        put_ok = client.put("/api/settings", json={"recordings_dir": str(custom_recs)})
        assert put_ok.status_code == 200
        assert Path(put_ok.json()["recordings_dir"]).resolve() == custom_recs
        assert Path(put_ok.json()["default_recordings_dir"]).resolve() == default_rec

        # 3. Record Session B in the NEW recordings_dir
        ses_b_id = client.post("/api/session/record/start").json()["session_id"]
        _wait_segment_ms(client, 1100)
        stop_b = client.post("/api/session/record/stop", json={"export_tail": True})
        assert stop_b.status_code == 200
        detail_b = _wait_all_clips_ready(client, ses_b_id, expected_count=1)
        assert Path(detail_b["base_dir"]).resolve() == custom_recs
        ses_b_dir = custom_recs / detail_b["dir_rel_path"]
        assert ses_b_dir.is_dir()
        assert (ses_b_dir / "clips" / detail_b["clips"][0]["file_name"]).is_file()

        # 4. Session A (recorded before switch) MUST still play & purge cleanly via base_dir
        range_a = client.get(
            f"/api/clips/{clip_a_id}/media",
            headers={"Range": "bytes=0-255"},
        )
        assert range_a.status_code == 206
        assert len(range_a.content) == 256

        # Even with legacy empty base_dir, fallback to default_recordings_dir still works!
        assert client.portal is not None
        client.portal.call(_clear_base_dir)
        range_legacy = client.get(
            f"/api/clips/{clip_a_id}/media",
            headers={"Range": "bytes=0-127"},
        )
        assert range_legacy.status_code == 206
        assert len(range_legacy.content) == 128

        # Purge raw on Session A frees its raw FLV while Session B raw remains untouched
        purge_a = client.post(f"/api/sessions/{ses_a_id}/purge-raw")
        assert purge_a.status_code == 200
        assert purge_a.json()["removed_files"] == 1
        assert list((ses_b_dir / "raw").glob("*.flv")) != []

        client.post("/api/session/disconnect")


def test_m3_sim_drop_while_recording_and_cross_gap_concat(tmp_path: Path) -> None:
    """Sim drop mid-recording closes part_001, opens part_002, and concats across gap."""
    cfg = AppConfig(mode="sim", data_root=tmp_path)
    app = create_app(config=cfg)

    with TestClient(app) as client:
        assert (
            client.post(
                "/api/session/connect",
                json={"room_ref": "sim:portrait?w=320&h=568&fps=30", "room_name": "断流续录测试"},
            ).status_code
            == 200
        )
        rt = app.state.runtime
        _wait_prebuffer(rt)

        session_id = client.post("/api/session/record/start").json()["session_id"]
        _wait_segment_ms(client, 1300)

        # Trigger simulated stream drop for 1.5s while actively recording
        drop_resp = client.post("/api/sim/drop-stream", json={"duration_sec": 1.5})
        assert drop_resp.status_code == 200
        assert client.get("/api/session/snapshot").json()["connection_state"] == "reconnecting"

        # Wait until recovered back to previewing & part_002 has written media
        deadline = time.monotonic() + 12.0
        while time.monotonic() < deadline:
            snap = client.get("/api/session/snapshot").json()
            if (
                snap["connection_state"] == "previewing"
                and len(snap["gaps"]) >= 1
                and rt.master_writer.has_written_media
                and rt.master_writer.duration_ms >= 1300
            ):
                break
            time.sleep(0.1)

        snap_after = client.get("/api/session/snapshot").json()
        assert snap_after["connection_state"] == "previewing"
        assert snap_after["record_state"] == "recording"
        assert len(snap_after["gaps"]) == 1
        assert snap_after["gaps"][0]["duration_ms"] >= 1000

        # Cut across part_001 -> gap -> part_002
        cut_resp = client.post("/api/session/cut")
        assert cut_resp.status_code == 200
        cross_clip_id = cut_resp.json()["id"]

        # Stop recording without tail so only our cross-gap clip exists
        stop_cross = client.post("/api/session/record/stop", json={"export_tail": False})
        assert stop_cross.status_code == 200

        detail = _wait_all_clips_ready(client, session_id, expected_count=1)
        assert len(detail["raw_parts"]) == 2
        assert detail["raw_parts"][0]["file_name"] == "part_001.flv"
        assert detail["raw_parts"][1]["file_name"] == "part_002.flv"
        assert detail["raw_parts"][1]["gap_before_ms"] >= 1000

        cross_clip = detail["clips"][0]
        assert cross_clip["id"] == cross_clip_id
        assert cross_clip["has_gap"] is True
        assert cross_clip["gap_ms"] >= 1000
        assert cross_clip["status"] == "ready"

        session_dir = Path(detail["base_dir"]) / detail["dir_rel_path"]
        mp4_path = session_dir / "clips" / cross_clip["file_name"]
        assert mp4_path.is_file() and mp4_path.stat().st_size > 0
        w, h, codec, dur = _ffprobe_info(mp4_path)
        assert (w, h) == (320, 568)
        assert codec == "h264"
        assert dur >= 2.0

        # Verify session.json persisted both raw_parts and gaps
        session_json = json.loads((session_dir / "session.json").read_text(encoding="utf-8"))
        assert len(session_json["raw_parts"]) == 2
        assert len(session_json["gaps"]) == 1

        client.post("/api/session/disconnect")


def test_m3_master_export_recut_safe_rename_and_delete_session(tmp_path: Path) -> None:
    """Verify master MP4 export + Range 206, recut (copy/smart_cut/create_new), rename & delete."""
    cfg = AppConfig(mode="sim", data_root=tmp_path)
    app = create_app(config=cfg)

    with TestClient(app) as client:
        assert (
            client.post(
                "/api/session/connect",
                json={"room_ref": "sim:landscape?w=480&h=270&fps=30", "room_name": "母带微调间"},
            ).status_code
            == 200
        )
        _wait_prebuffer(app.state.runtime)

        session_id = client.post("/api/session/record/start").json()["session_id"]
        _wait_segment_ms(client, 4200)

        # Cannot delete or export master while actively recording
        assert client.delete(f"/api/sessions/{session_id}").status_code == 409
        assert client.post(f"/api/sessions/{session_id}/export-master").status_code == 409

        # Stop recording with tail clip covering [0, ~4.2s]
        stop_resp = client.post("/api/session/record/stop", json={"export_tail": True})
        assert stop_resp.status_code == 200
        detail = _wait_all_clips_ready(client, session_id, expected_count=1)
        orig_clip = detail["clips"][0]
        orig_clip_id = orig_clip["id"]
        session_dir = Path(detail["base_dir"]) / detail["dir_rel_path"]

        # 1. Export full-session master MP4 & verify Range 206 playback
        exp_resp = client.post(f"/api/sessions/{session_id}/export-master")
        assert exp_resp.status_code == 200
        assert exp_resp.json()["master_export_status"] in ("exporting", "ready")

        master_detail = _wait_master_ready(client, session_id)
        master_name = master_detail["master_mp4_name"]
        assert (
            master_name is not None
            and master_name.startswith("master_")
            and master_name.endswith(".mp4")
        )
        master_path = session_dir / master_name
        assert master_path.is_file() and master_path.stat().st_size > 0

        mw, mh, mcodec, mdur = _ffprobe_info(master_path)
        assert (mw, mh) == (480, 270)
        assert mcodec == "h264"
        assert mdur >= 3.5

        master_range = client.get(
            f"/api/sessions/{session_id}/master/media",
            headers={"Range": "bytes=0-1023"},
        )
        assert master_range.status_code == 206
        assert master_range.headers["content-range"].startswith("bytes 0-1023/")
        assert len(master_range.content) == 1024

        # 2. Recut in-place (copy mode): narrow to [1000, 3200]
        recut_copy = client.post(
            f"/api/clips/{orig_clip_id}/recut",
            json={"start_ms": 1000, "end_ms": 3200, "mode": "copy", "create_new": False},
        )
        assert recut_copy.status_code == 200
        assert recut_copy.json()["id"] == orig_clip_id
        assert recut_copy.json()["status"] in ("queued", "exporting", "ready")
        ready_copy = _wait_clip_ready(client, session_id, orig_clip_id)
        assert ready_copy["start_ms"] == 1000
        assert ready_copy["end_ms"] == 3200
        assert ready_copy["mode"] == "copy"

        # 3. Recut in-place (smart_cut mode): exact [1250, 3250] -> ~2.0s
        recut_smart = client.post(
            f"/api/clips/{orig_clip_id}/recut",
            json={"start_ms": 1250, "end_ms": 3250, "mode": "smart_cut", "create_new": False},
        )
        assert recut_smart.status_code == 200
        ready_smart = _wait_clip_ready(client, session_id, orig_clip_id)
        assert ready_smart["mode"] == "smart_cut"
        assert ready_smart["actual_start_ms"] == 1250
        assert ready_smart["actual_end_ms"] == 3250
        sw, sh, _, sdur = _ffprobe_info(session_dir / "clips" / ready_smart["file_name"])
        assert (sw, sh) == (480, 270)
        assert 1.75 <= sdur <= 2.3

        # 4. Recut with create_new=True -> keeps original and creates seq_no=2
        recut_new = client.post(
            f"/api/clips/{orig_clip_id}/recut",
            json={"start_ms": 500, "end_ms": 2500, "mode": "copy", "create_new": True},
        )
        assert recut_new.status_code == 200
        new_clip_id = recut_new.json()["id"]
        assert new_clip_id != orig_clip_id
        assert recut_new.json()["seq_no"] == 2
        _wait_all_clips_ready(client, session_id, expected_count=2)

        # Too-short recut rejected with 400
        too_short = client.post(
            f"/api/clips/{orig_clip_id}/recut",
            json={"start_ms": 1000, "end_ms": 1200, "mode": "copy"},
        )
        assert too_short.status_code == 400

        # 5. PATCH rename_file=True with collision safety
        # Pre-create a colliding file at 001_精彩瞬间.mp4 to verify suffix disambiguation
        colliding = session_dir / "clips" / "001_精彩瞬间.mp4"
        colliding.write_bytes(b"existing-other-file")
        patch_resp = client.patch(
            f"/api/clips/{orig_clip_id}",
            json={"title": "精彩瞬间", "rename_file": True},
        )
        assert patch_resp.status_code == 200
        patched = patch_resp.json()
        assert patched["file_name"] == "001_精彩瞬间_2.mp4"
        assert patched["thumb_name"] == "001_精彩瞬间_2.jpg"
        assert (session_dir / "clips" / "001_精彩瞬间_2.mp4").is_file()
        assert (session_dir / "clips" / "001_精彩瞬间_2.jpg").is_file()
        assert colliding.read_bytes() == b"existing-other-file"  # never overwritten!

        # 6. DELETE entire session removes directory & DB rows
        del_resp = client.delete(f"/api/sessions/{session_id}")
        assert del_resp.status_code == 200
        assert not session_dir.exists()
        assert client.get(f"/api/sessions/{session_id}").status_code == 404
        assert client.get(f"/api/clips/{orig_clip_id}/media").status_code == 404

        client.post("/api/session/disconnect")


def test_m3_watch_loop_auto_reconnect_and_live_ended(tmp_path: Path) -> None:
    """Verify _watch_stream_loop reconnects on real pipe exit and auto-finalizes when live ends."""

    class FlakySimAdapter:
        platform = "sim"

        def __init__(self) -> None:
            self.discover_calls = 0
            self.live_ended = False

        async def discover(self, room_ref: str) -> DiscoveredStream:
            self.discover_calls += 1
            # First pipe exits automatically after 1.5s to trigger an unexpected drop!
            dur = 1.5 if self.discover_calls == 1 else None
            orientation: Orientation = "portrait"
            spec = SimStreamSpec(
                width=320,
                height=568,
                fps=30.0,
                video_codec="h264",
                bitrate_kbps=1200,
                duration_sec=dur,
                realtime=True,
            )
            meta = StreamMeta(
                stream_url="sim://flaky",
                protocol="flv",
                quality_label="ORIGIN",
                headers={},
                coded_width=320,
                coded_height=568,
                rotation=0,
                display_width=320,
                display_height=568,
                orientation=orientation,
                fps=30.0,
                video_codec="h264",
                audio_codec="aac",
                bitrate_bps=1_200_000,
            )
            return DiscoveredStream(
                platform="sim",
                room_id="flaky:1",
                room_ref=room_ref,
                room_title="自动续录测试间",
                meta=meta,
                source=IngestSource(kind="sim", url=meta.stream_url, sim_spec=spec),
            )

        async def check_live_ended(self) -> bool:
            return self.live_ended

        async def close(self) -> None:
            pass

    adapter_instance = FlakySimAdapter()
    cfg = AppConfig(mode="real", data_root=tmp_path)
    app = create_app(config=cfg, adapter_factory=lambda _ref: adapter_instance)

    with TestClient(app) as client:
        # Tune fast backoff and fast live-ended polling for test speed
        put_bo = client.put("/api/settings", json={"reconnect_backoff_sec": [0.2, 1.0]})
        assert put_bo.status_code == 200
        rt = app.state.runtime
        rt._live_ended_poll_interval_sec = 0.25

        assert client.post("/api/session/connect", json={"room_ref": "flaky:1"}).status_code == 200
        _wait_prebuffer(rt)

        session_id = client.post("/api/session/record/start").json()["session_id"]

        # Wait for the 1.5s pipe to exit naturally, trigger auto-reconnect, and open part_002.flv
        deadline = time.monotonic() + 14.0
        while time.monotonic() < deadline:
            snap = client.get("/api/session/snapshot").json()
            if (
                adapter_instance.discover_calls >= 2
                and snap["connection_state"] == "previewing"
                and len(snap["gaps"]) >= 1
                and rt.master_writer.has_written_media
                and rt.master_writer.duration_ms >= 800
            ):
                break
            time.sleep(0.1)

        assert adapter_instance.discover_calls >= 2
        snap_rec = client.get("/api/session/snapshot").json()
        assert snap_rec["connection_state"] == "previewing"
        assert snap_rec["record_state"] == "recording"
        assert len(snap_rec["gaps"]) == 1

        # Now flip check_live_ended() = True -> watch loop must auto-stop recording & mark ended
        adapter_instance.live_ended = True
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            snap = client.get("/api/session/snapshot").json()
            if snap["connection_state"] == "ended" and snap["record_state"] == "stopped":
                break
            time.sleep(0.1)

        final_snap = client.get("/api/session/snapshot").json()
        assert final_snap["connection_state"] == "ended"
        assert final_snap["record_state"] == "stopped"

        detail = _wait_all_clips_ready(client, session_id, expected_count=1)
        assert detail["status"] == "ended"
        assert len(detail["raw_parts"]) == 2
        assert detail["clips"][0]["has_gap"] is True


async def test_m3_raw_retention_days_auto_purge_on_startup(tmp_path: Path) -> None:
    """Startup auto-purges expired raw/*.flv while keeping clips/*.mp4, master_*.mp4 & fresh raw."""
    now = datetime(2026, 12, 13, 12, 0, 0, tzinfo=UTC)
    old_clock = FakeClock(initial=now - timedelta(days=10))
    fresh_clock = FakeClock(initial=now - timedelta(days=1))
    boot_clock = FakeClock(initial=now)

    db = DatabaseManager(data_root=tmp_path, clock=boot_clock)
    conn = await db.connect()
    await db.migrate()

    rec_root = (tmp_path / "recordings").resolve()
    await params_repo.set_params(
        conn,
        {"raw_retention_days": 7},
        data_root=tmp_path,
        clock=boot_clock,
    )

    # Seed old session (10 days old -> should have raw purged, clips + master preserved)
    old_ses = await sessions_repo.create_session(
        conn,
        room_id="100",
        room_ref="100",
        room_title="旧场次",
        dir_rel_path="old_ses",
        base_dir=str(rec_root),
        orientation="portrait",
        width=1080,
        height=1920,
        coded_width=1080,
        coded_height=1920,
        video_codec="h264",
        audio_codec="aac",
        status="stopped",
        clock=old_clock,
    )
    await sessions_repo.update_session(
        conn,
        old_ses["id"],
        ended_at=(now - timedelta(days=10)).isoformat().replace("+00:00", "Z"),
        master_mp4_name="master_旧场次.mp4",
        master_export_status="ready",
        clock=old_clock,
    )
    await sessions_repo.create_raw_part(
        conn,
        session_id=old_ses["id"],
        part_index=1,
        file_name="part_001.flv",
        logical_start_ms=0,
        clock=old_clock,
    )
    await clips_repo.create_clip(
        conn,
        session_id=old_ses["id"],
        seq_no=1,
        start_ms=0,
        end_ms=2000,
        file_name="001_000000-000002.mp4",
        status="ready",
        clock=old_clock,
    )

    old_dir = rec_root / "old_ses"
    (old_dir / "raw").mkdir(parents=True, exist_ok=True)
    (old_dir / "clips").mkdir(parents=True, exist_ok=True)
    (old_dir / "raw" / "part_001.flv").write_bytes(b"FLV_RAW_OLD" * 20)
    (old_dir / "clips" / "001_000000-000002.mp4").write_bytes(b"MP4_CLIP_KEEP")
    (old_dir / "master_旧场次.mp4").write_bytes(b"MASTER_MP4_KEEP")

    # Seed fresh session (1 day old -> raw must NOT be purged)
    fresh_ses = await sessions_repo.create_session(
        conn,
        room_id="200",
        room_ref="200",
        room_title="新场次",
        dir_rel_path="fresh_ses",
        base_dir=str(rec_root),
        orientation="landscape",
        width=1920,
        height=1080,
        coded_width=1920,
        coded_height=1080,
        video_codec="h264",
        audio_codec="aac",
        status="stopped",
        clock=fresh_clock,
    )
    await sessions_repo.update_session(
        conn,
        fresh_ses["id"],
        ended_at=(now - timedelta(days=1)).isoformat().replace("+00:00", "Z"),
        clock=fresh_clock,
    )
    await sessions_repo.create_raw_part(
        conn,
        session_id=fresh_ses["id"],
        part_index=1,
        file_name="part_001.flv",
        logical_start_ms=0,
        clock=fresh_clock,
    )
    fresh_dir = rec_root / "fresh_ses"
    (fresh_dir / "raw").mkdir(parents=True, exist_ok=True)
    (fresh_dir / "raw" / "part_001.flv").write_bytes(b"FLV_RAW_FRESH" * 20)
    await db.close()

    # Boot FastAPI app -> lifespan runs purge_expired_raw_sessions()
    cfg = AppConfig(mode="sim", data_root=tmp_path)
    app = create_app(config=cfg, clock=boot_clock)
    with TestClient(app) as client:
        old_after = client.get(f"/api/sessions/{old_ses['id']}").json()
        fresh_after = client.get(f"/api/sessions/{fresh_ses['id']}").json()

        assert old_after["raw_purged"] is True
        assert not (old_dir / "raw" / "part_001.flv").exists()
        assert (old_dir / "clips" / "001_000000-000002.mp4").is_file()
        assert (old_dir / "master_旧场次.mp4").is_file()

        assert fresh_after["raw_purged"] is False
        assert (fresh_dir / "raw" / "part_001.flv").is_file()


def test_m3_pick_directory_cancel_and_select(tmp_path: Path) -> None:
    """Verify POST /api/settings/pick-directory handles macOS user cancel (200) and selection."""
    cfg = AppConfig(mode="sim", data_root=tmp_path)
    app = create_app(config=cfg)

    class _FakeProc:
        def __init__(self, rc: int, out: bytes, err: bytes) -> None:
            self.returncode = rc
            self._out = out
            self._err = err

        async def communicate(self) -> tuple[bytes, bytes]:
            return self._out, self._err

    with TestClient(app) as client:
        # 1. User cancelled osascript (-128) -> 200 {"path": null, "cancelled": true}
        with (
            patch("app.api.routes_settings.platform.system", return_value="Darwin"),
            patch(
                "app.api.routes_settings.asyncio.create_subprocess_exec",
                new=AsyncMock(
                    return_value=_FakeProc(1, b"", b"execution error: User canceled. (-128)")
                ),
            ),
        ):
            r_cancel = client.post("/api/settings/pick-directory")
            assert r_cancel.status_code == 200
            assert r_cancel.json() == {"path": None, "cancelled": True}

        # 2. User picked a folder -> 200 {"path": "<resolved>", "cancelled": false}
        chosen = tmp_path / "picked_dir"
        chosen.mkdir(parents=True, exist_ok=True)
        with (
            patch("app.api.routes_settings.platform.system", return_value="Darwin"),
            patch(
                "app.api.routes_settings.asyncio.create_subprocess_exec",
                new=AsyncMock(return_value=_FakeProc(0, f"{chosen}/\n".encode(), b"")),
            ),
        ):
            r_ok = client.post("/api/settings/pick-directory")
            assert r_ok.status_code == 200
            assert r_ok.json() == {"path": str(chosen.resolve()), "cancelled": False}

        # 3. Non-macOS -> 501
        with patch("app.api.routes_settings.platform.system", return_value="Linux"):
            r_501 = client.post("/api/settings/pick-directory")
            assert r_501.status_code == 501
