"""M2 integration tests: zero-restart record, cuts, skip, tail, Range 206, portrait/landscape."""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.config import AppConfig, strip_proxy_env
from app.core.paths import detect_ffprobe
from app.main import create_app
from app.repositories import clips_repo
from app.services.recorder.runtime import PathSecurityError, resolve_safe_subpath


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _ffprobe_video_geometry(mp4_path: Path) -> tuple[int, int, str, float]:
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
    width = int(vs["width"])
    height = int(vs["height"])
    codec = str(vs["codec_name"])
    duration = float(payload["format"]["duration"])
    return width, height, codec, duration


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


def test_m2_portrait_full_recording_slicing_and_clip_apis(tmp_path: Path) -> None:
    cfg = AppConfig(mode="sim", data_root=tmp_path)
    app = create_app(config=cfg)

    with TestClient(app) as client:
        # 1. Connect sim:portrait (compact 360x640@30fps for fast CI while preserving portrait)
        conn_resp = client.post(
            "/api/session/connect",
            json={"room_ref": "sim:portrait?w=360&h=640&fps=30", "room_name": "竖屏压测间"},
        )
        assert conn_resp.status_code == 200
        conn_data = conn_resp.json()
        assert conn_data["connection_state"] == "previewing"
        assert conn_data["stream"]["orientation"] == "portrait"
        assert conn_data["stream"]["display_width"] == 360
        assert conn_data["stream"]["display_height"] == 640

        rt = app.state.runtime
        pipe = rt._pipe
        assert pipe is not None and pipe.pid is not None
        initial_pid = pipe.pid
        hub_obj = rt.stream_hub

        # Wait briefly so StreamHub + FlvMasterWriter GOP prebuffer are populated
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if rt.stream_hub.ready and rt.master_writer.has_prebuffer:
                break
            time.sleep(0.05)
        assert rt.stream_hub.ready is True
        assert rt.master_writer.has_prebuffer is True
        bytes_before_record = rt.stream_hub.bytes_in

        # 2. Start recording -> MUST NOT restart IngestPipe or reset StreamHub
        start_resp = client.post("/api/session/record/start")
        assert start_resp.status_code == 200
        start_data = start_resp.json()
        session_id = start_data["session_id"]
        assert start_data["snapshot"]["record_state"] == "recording"
        assert start_data["snapshot"]["connection_state"] == "previewing"
        assert start_data["snapshot"]["elapsed_ms"] == 0
        assert start_data["snapshot"]["cursor_ms"] == 0

        assert rt._pipe is pipe
        assert rt._pipe.pid == initial_pid
        assert rt.stream_hub is hub_obj
        assert rt.stream_hub.ready is True
        assert rt.stream_hub.bytes_in >= bytes_before_record

        # 3. 3 cuts -> 1 too-short cut (400, cursor unchanged) -> 1 reset-cursor (skip) -> 2 cuts
        created_clips: list[dict[str, Any]] = []

        # Cuts 1, 2, 3
        for idx in range(3):
            _wait_segment_ms(client, 1050)
            cut_resp = client.post("/api/session/cut")
            assert cut_resp.status_code == 200, f"Cut #{idx + 1} failed: {cut_resp.text}"
            clip_data = cut_resp.json()
            assert clip_data["status"] in ("queued", "exporting", "ready")
            created_clips.append(clip_data)

        # Immediately attempt a too-short cut -> MUST return HTTP 400 and keep cursor_ms unchanged
        cursor_before_short = client.get("/api/session/snapshot").json()["cursor_ms"]
        short_resp = client.post("/api/session/cut")
        assert short_resp.status_code == 400
        assert "当前片段不足 1 秒" in short_resp.json()["detail"]
        cursor_after_short = client.get("/api/session/snapshot").json()["cursor_ms"]
        assert cursor_after_short == cursor_before_short

        # Wait ~1.1s then reset-cursor (skip this interval; NO clip should be produced for it)
        _wait_segment_ms(client, 1050)
        reset_resp = client.post("/api/session/reset-cursor")
        assert reset_resp.status_code == 200
        reset_data = reset_resp.json()
        skip_ts_ms = int(reset_data["cursor_ms"])
        assert reset_data["mark"]["kind"] == "skip"
        assert skip_ts_ms > created_clips[-1]["end_ms"]

        # Cuts 4 and 5 after skip
        for idx in range(2):
            _wait_segment_ms(client, 1050)
            cut_resp = client.post("/api/session/cut")
            assert cut_resp.status_code == 200, f"Post-skip cut #{idx + 1} failed: {cut_resp.text}"
            created_clips.append(cut_resp.json())

        # Wait for tail segment >= 1.05s, then stop recording with export_tail=True
        _wait_segment_ms(client, 1050)
        stop_resp = client.post("/api/session/record/stop", json={"export_tail": True})
        assert stop_resp.status_code == 200
        stop_data = stop_resp.json()
        assert stop_data["session_id"] == session_id
        assert stop_data["tail_clip"] is not None
        assert stop_data["snapshot"]["record_state"] == "stopped"
        assert stop_data["snapshot"]["connection_state"] == "previewing"
        # Preview pipe STILL alive with exact same PID!
        assert rt._pipe is pipe and rt._pipe.pid == initial_pid

        # 4. Wait for all 6 clips (5 cuts + 1 tail) to finish exporting
        detail = _wait_all_clips_ready(client, session_id, expected_count=6)
        clips_asc = sorted(detail["clips"], key=lambda c: c["seq_no"])
        assert [c["seq_no"] for c in clips_asc] == [1, 2, 3, 4, 5, 6]

        # Strict interval continuity & skipped gap verification
        assert clips_asc[0]["start_ms"] == 0
        assert clips_asc[1]["start_ms"] == clips_asc[0]["end_ms"]
        assert clips_asc[2]["start_ms"] == clips_asc[1]["end_ms"]
        # Interval [clips_asc[2].end_ms, skip_ts_ms] was skipped -> no clip covers it
        assert clips_asc[3]["start_ms"] == skip_ts_ms
        assert clips_asc[3]["start_ms"] > clips_asc[2]["end_ms"]
        assert clips_asc[4]["start_ms"] == clips_asc[3]["end_ms"]
        # Tail clip
        assert clips_asc[5]["start_ms"] == clips_asc[4]["end_ms"]
        assert clips_asc[5]["end_ms"] == detail["duration_ms"]

        # Verify every .mp4 & .jpg on disk and ffprobe portrait geometry
        session_dir = tmp_path / "recordings" / detail["dir_rel_path"]
        assert (session_dir / "session.json").is_file()
        session_json = json.loads((session_dir / "session.json").read_text(encoding="utf-8"))
        assert len(session_json["clips"]) == 6
        assert len(session_json["marks"]) == 6  # 5 cut marks + 1 skip mark

        for clip in clips_asc:
            mp4_path = session_dir / "clips" / clip["file_name"]
            thumb_path = session_dir / "clips" / clip["thumb_name"]
            assert mp4_path.is_file() and mp4_path.stat().st_size == clip["size_bytes"] > 0
            assert thumb_path.is_file() and thumb_path.read_bytes()[:2] == b"\xff\xd8"
            w, h, codec, dur = _ffprobe_video_geometry(mp4_path)
            assert h > w and (w, h) == (360, 640)
            assert codec == "h264"
            assert dur >= 0.8

        # 5. Verify media Range 206, thumb 200, PATCH rename, DELETE, and purge-raw
        first_clip = clips_asc[0]
        second_clip = clips_asc[1]

        range_resp = client.get(
            f"/api/clips/{first_clip['id']}/media",
            headers={"Range": "bytes=0-1023"},
        )
        assert range_resp.status_code == 206
        assert range_resp.headers["content-range"].startswith("bytes 0-1023/")
        assert len(range_resp.content) == 1024

        thumb_resp = client.get(f"/api/clips/{first_clip['id']}/thumb")
        assert thumb_resp.status_code == 200
        assert thumb_resp.headers["content-type"].startswith("image/jpeg")
        assert thumb_resp.content[:2] == b"\xff\xd8"

        # PATCH rename title + file
        patch_resp = client.patch(
            f"/api/clips/{first_clip['id']}",
            json={"title": "高光名场面", "rename_file": True},
        )
        assert patch_resp.status_code == 200
        patched = patch_resp.json()
        assert patched["title"] == "高光名场面"
        assert "高光名场面" in patched["file_name"]
        assert (session_dir / "clips" / patched["file_name"]).is_file()

        # Retry on a ready clip must return 409
        retry_ready = client.post(f"/api/clips/{first_clip['id']}/retry")
        assert retry_ready.status_code == 409

        # DELETE second clip -> removes files & DB record
        second_mp4 = session_dir / "clips" / second_clip["file_name"]
        second_thumb = session_dir / "clips" / second_clip["thumb_name"]
        del_resp = client.delete(f"/api/clips/{second_clip['id']}")
        assert del_resp.status_code == 200
        assert not second_mp4.exists()
        assert not second_thumb.exists()
        assert client.get(f"/api/clips/{second_clip['id']}/media").status_code == 404

        # Purge raw FLV master -> frees raw bytes while keeping remaining MP4 clips playable
        raw_flvs_before = list((session_dir / "raw").glob("*.flv"))
        assert len(raw_flvs_before) == 1
        purge_resp = client.post(f"/api/sessions/{session_id}/purge-raw")
        assert purge_resp.status_code == 200
        purge_data = purge_resp.json()
        assert purge_data["freed_bytes"] > 0
        assert purge_data["removed_files"] == 1
        assert list((session_dir / "raw").glob("*.flv")) == []

        detail_after_purge = client.get(f"/api/sessions/{session_id}").json()
        assert detail_after_purge["raw_purged"] is True
        assert len(detail_after_purge["clips"]) == 5
        # Renamed first clip still streams cleanly after raw purge
        still_ok = client.get(
            f"/api/clips/{first_clip['id']}/media",
            headers={"Range": "bytes=0-255"},
        )
        assert still_ok.status_code == 206
        assert len(still_ok.content) == 256

        # Disconnect cleanly & verify subprocess is reaped
        disc = client.post("/api/session/disconnect")
        assert disc.status_code == 200
        assert disc.json()["connection_state"] == "idle"
        assert not _pid_alive(initial_pid)


def test_m2_landscape_recording_and_slicing(tmp_path: Path) -> None:
    cfg = AppConfig(mode="sim", data_root=tmp_path)
    app = create_app(config=cfg)

    with TestClient(app) as client:
        conn_resp = client.post(
            "/api/session/connect",
            json={"room_ref": "sim:landscape?w=640&h=360&fps=30"},
        )
        assert conn_resp.status_code == 200
        assert conn_resp.json()["stream"]["orientation"] == "landscape"

        rt = app.state.runtime
        assert rt._pipe is not None and rt._pipe.pid is not None
        pid_before = rt._pipe.pid

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not rt.master_writer.has_prebuffer:
            time.sleep(0.05)

        start_resp = client.post("/api/session/record/start")
        assert start_resp.status_code == 200
        session_id = start_resp.json()["session_id"]
        assert rt._pipe.pid == pid_before

        _wait_segment_ms(client, 1050)
        c1 = client.post("/api/session/cut")
        assert c1.status_code == 200

        _wait_segment_ms(client, 1050)
        stop_resp = client.post("/api/session/record/stop", json={"export_tail": True})
        assert stop_resp.status_code == 200
        assert stop_resp.json()["tail_clip"] is not None

        detail = _wait_all_clips_ready(client, session_id, expected_count=2)
        session_dir = tmp_path / "recordings" / detail["dir_rel_path"]
        for clip in detail["clips"]:
            mp4_path = session_dir / "clips" / clip["file_name"]
            w, h, codec, dur = _ffprobe_video_geometry(mp4_path)
            assert w > h and (w, h) == (640, 360)
            assert codec == "h264"
            assert dur >= 0.8

        client.post("/api/session/disconnect")
        assert not _pid_alive(pid_before)


def test_m2_native_1080x1920_portrait_geometry_preserved(tmp_path: Path) -> None:
    """Verify native 1080x1920 portrait resolution is preserved end-to-end without cropping."""
    cfg = AppConfig(mode="sim", data_root=tmp_path)
    app = create_app(config=cfg)

    with TestClient(app) as client:
        # Native 1080x1920 portrait (15fps keeps CPU light while asserting exact 1080x1920 pixels)
        conn_resp = client.post(
            "/api/session/connect",
            json={"room_ref": "sim:portrait?w=1080&h=1920&fps=15"},
        )
        assert conn_resp.status_code == 200
        stream = conn_resp.json()["stream"]
        assert stream["orientation"] == "portrait"
        assert (stream["display_width"], stream["display_height"]) == (1080, 1920)

        rt = app.state.runtime
        deadline = time.monotonic() + 6.0
        while time.monotonic() < deadline and not rt.master_writer.has_prebuffer:
            time.sleep(0.05)

        start_resp = client.post("/api/session/record/start")
        assert start_resp.status_code == 200
        session_id = start_resp.json()["session_id"]

        _wait_segment_ms(client, 1050)
        stop_resp = client.post("/api/session/record/stop", json={"export_tail": True})
        assert stop_resp.status_code == 200
        assert stop_resp.json()["tail_clip"] is not None

        detail = _wait_all_clips_ready(client, session_id, expected_count=1)
        session_dir = tmp_path / "recordings" / detail["dir_rel_path"]
        mp4_path = session_dir / "clips" / detail["clips"][0]["file_name"]
        w, h, codec, dur = _ffprobe_video_geometry(mp4_path)
        assert (w, h) == (1080, 1920)
        assert codec == "h264"
        assert dur >= 0.8

        client.post("/api/session/disconnect")


def test_m2_low_disk_refuses_start_and_path_traversal_blocked(tmp_path: Path) -> None:
    """Verify disk_stop_gb gate on start_record and path traversal rejection."""
    rec_root = tmp_path / "recordings"
    rec_root.mkdir(parents=True, exist_ok=True)
    with pytest.raises(PathSecurityError):
        resolve_safe_subpath(rec_root, "..", "secret.txt")
    with pytest.raises(PathSecurityError):
        resolve_safe_subpath(rec_root, "/etc/passwd")

    cfg = AppConfig(mode="sim", data_root=tmp_path)
    app = create_app(config=cfg)
    with TestClient(app) as client:
        conn_resp = client.post(
            "/api/session/connect",
            json={"room_ref": "sim:portrait?w=320&h=568&fps=15"},
        )
        assert conn_resp.status_code == 200

        # Simulate disk space below disk_stop_gb (default 1.0 GB)
        rt = app.state.runtime
        rt._disk_free_fn = lambda _p: 0.42
        start_resp = client.post("/api/session/record/start")
        assert start_resp.status_code == 507
        assert "低于硬停阈值" in start_resp.json()["detail"]

        client.post("/api/session/disconnect")


def test_m2_disconnect_while_recording_auto_saves_and_retry_recovers_failed_clip(
    tmp_path: Path,
) -> None:
    """Disconnect during recording preserves tail clip; failed clip can be retried to ready."""
    cfg = AppConfig(mode="sim", data_root=tmp_path)
    app = create_app(config=cfg)
    with TestClient(app) as client:
        assert (
            client.post(
                "/api/session/connect",
                json={"room_ref": "sim:portrait?w=320&h=568&fps=30"},
            ).status_code
            == 200
        )
        rt = app.state.runtime
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not rt.master_writer.has_prebuffer:
            time.sleep(0.05)

        start_resp = client.post("/api/session/record/start")
        assert start_resp.status_code == 200
        session_id = start_resp.json()["session_id"]

        _wait_segment_ms(client, 1050)
        # Disconnect WITHOUT explicitly calling stop -> must auto-stop & export tail clip
        disc = client.post("/api/session/disconnect")
        assert disc.status_code == 200
        assert disc.json()["connection_state"] == "idle"
        assert disc.json()["record_state"] == "stopped"

        detail = _wait_all_clips_ready(client, session_id, expected_count=1)
        assert detail["status"] == "stopped"
        clip = detail["clips"][0]

        # Simulate a failed clip state in DB and verify POST /api/clips/{id}/retry recovers it
        session_dir = tmp_path / "recordings" / detail["dir_rel_path"]
        mp4_path = session_dir / "clips" / clip["file_name"]
        mp4_path.unlink()

        async def _mark_failed() -> None:
            await clips_repo.update_clip(
                app.state.db.conn,
                clip["id"],
                status="failed",
                error="simulated error",
            )

        assert client.portal is not None
        client.portal.call(_mark_failed)

        retry_resp = client.post(f"/api/clips/{clip['id']}/retry")
        assert retry_resp.status_code == 200
        assert retry_resp.json()["status"] in ("queued", "exporting", "ready")

        detail2 = _wait_all_clips_ready(client, session_id, expected_count=1)
        assert detail2["clips"][0]["status"] == "ready"
        assert detail2["clips"][0]["error"] is None
        assert mp4_path.is_file() and mp4_path.stat().st_size > 0

