"""M1 FastAPI lifecycle, settings/self-check, rooms CRUD, and sim FLV relay tests."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

from fastapi.testclient import TestClient

from app.config import AppConfig
from app.core.clock import FakeClock
from app.db.database import DatabaseManager
from app.repositories import sessions_repo
from app.services.adapters.sim import SimAdapter
from app.services.media.flv import FlvParser


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


async def test_startup_migration_and_crash_recovery(tmp_path: Path) -> None:
    clock = FakeClock()
    db = DatabaseManager(data_root=tmp_path, clock=clock)
    conn = await db.connect()
    was_empty, applied = await db.migrate()
    assert was_empty is True
    assert applied == [1, 2, 3, 4]

    # Seed a leftover recording session + raw file to simulate an unclean crash
    ses = await sessions_repo.create_session(
        conn,
        room_id="123456",
        room_ref="123456",
        room_title="测试直播间",
        dir_rel_path="2026-12-09_test",
        orientation="portrait",
        width=1080,
        height=1920,
        coded_width=1080,
        coded_height=1920,
        fps=60.0,
        video_codec="h264",
        audio_codec="aac",
        quality_label="ORIGIN",
        status="recording",
        clock=clock,
    )
    part = await sessions_repo.create_raw_part(
        conn,
        session_id=ses["id"],
        part_index=1,
        file_name="part_001.flv",
        logical_start_ms=0,
        clock=clock,
    )
    raw_file = tmp_path / "recordings" / "2026-12-09_test" / "raw" / "part_001.flv"
    raw_file.parent.mkdir(parents=True, exist_ok=True)
    raw_file.write_bytes(b"FLV\x01" + b"\x00" * 124)
    await db.close()

    # Booting the FastAPI app must recover the crashed session & update file size
    from app.main import create_app

    cfg = AppConfig(mode="sim", data_root=tmp_path)
    app = create_app(config=cfg, clock=clock)
    with TestClient(app) as client:
        resp = client.get("/api/sessions")
        assert resp.status_code == 200
        sessions = resp.json()
        assert len(sessions) == 1
        assert sessions[0]["id"] == ses["id"]
        assert sessions[0]["status"] == "crash_recovered"
        assert sessions[0]["ended_at"] is not None

        detail_resp = client.get(f"/api/sessions/{ses['id']}")
        assert detail_resp.status_code == 200
        detail = detail_resp.json()
        assert len(detail["raw_parts"]) == 1
        assert detail["raw_parts"][0]["id"] == part["id"]
        assert detail["raw_parts"][0]["size_bytes"] == 128


def test_sim_adapter_default_presets() -> None:
    adapter = SimAdapter()
    p_id, _, pw, ph, pfps, pcodec, _ = adapter.resolve_preset("sim:portrait")
    assert (p_id, pw, ph, pfps, pcodec) == ("sim:portrait", 1080, 1920, 60.0, "h264")

    l_id, _, lw, lh, lfps, lcodec, _ = adapter.resolve_preset("sim:landscape")
    assert (l_id, lw, lh, lfps, lcodec) == ("sim:landscape", 1920, 1080, 60.0, "h264")

    h_id, _, hw, hh, hfps, hcodec, _ = adapter.resolve_preset("sim:hevc_portrait")
    assert (h_id, hw, hh, hfps, hcodec) == ("sim:hevc_portrait", 1080, 1920, 60.0, "hevc")


def test_m1_api_self_check_settings_rooms_and_sim_relay(tmp_path: Path) -> None:
    from app.main import create_app

    cfg = AppConfig(mode="sim", data_root=tmp_path)
    # Use lightweight sim resolution/fps for sub-second test execution while preserving orientation
    app = create_app(
        config=cfg,
        adapter_factory=lambda _ref: SimAdapter(size_override=(320, 568), fps_override=15.0),
    )

    with TestClient(app) as client:
        # 1. Health & self-check
        health = client.get("/api/health")
        assert health.status_code == 200
        assert health.json()["mode"] == "sim"

        sc = client.get("/api/settings/self-check")
        assert sc.status_code == 200
        sc_data = sc.json()
        assert sc_data["ffmpeg"]["ok"] is True
        assert sc_data["ffmpeg"]["meets_minimum"] is True
        assert sc_data["ffprobe"]["ok"] is True
        assert sc_data["disk_free_gb"] > 0

        # 2. Settings GET / PUT
        s_get = client.get("/api/settings")
        assert s_get.status_code == 200
        assert s_get.json()["slice_mode"] == "copy"
        assert s_get.json()["min_clip_sec"] == 1.0
        assert s_get.json()["auto_export_tail"] is True

        s_put = client.put("/api/settings", json={"min_clip_sec": 2.0, "disk_warn_gb": 8.0})
        assert s_put.status_code == 200
        assert s_put.json()["min_clip_sec"] == 2.0
        assert s_put.json()["disk_warn_gb"] == 8.0

        # 3. /ws/console init_snapshot & ping/pong
        with client.websocket_connect("/ws/console") as ws_c:
            init = ws_c.receive_json()
            assert init["type"] == "init_snapshot"
            assert init["data"]["connection_state"] == "idle"
            ws_c.send_json({"type": "ping"})
            pong = ws_c.receive_json()
            assert pong["type"] == "pong"

        # 4. Connect sim:portrait -> StreamHub receives valid FLV header + tags -> clean disconnect
        conn_p = client.post(
            "/api/session/connect",
            json={"room_ref": "sim:portrait", "room_name": "竖屏测试间"},
        )
        assert conn_p.status_code == 200
        p_data = conn_p.json()
        assert p_data["connection_state"] == "previewing"
        assert p_data["stream"]["orientation"] == "portrait"
        assert p_data["stream"]["display_width"] < p_data["stream"]["display_height"]
        assert p_data["stream"]["video_codec"] == "h264"

        rt = app.state.runtime
        pipe_p = rt._pipe
        assert pipe_p is not None and pipe_p.pid is not None
        pid_p = pipe_p.pid

        # Pull real FLV bytes over /ws/stream and parse them with FlvParser
        with client.websocket_connect("/ws/stream") as ws_s:
            parser = FlvParser()
            parsed_tags = []
            for _ in range(20):
                chunk = ws_s.receive_bytes()
                parsed_tags.extend(parser.feed(chunk))
                if parser.header is not None and any(t.is_keyframe for t in parsed_tags):
                    break
            assert parser.header is not None and parser.header[:3] == b"FLV"
            assert any(t.is_sequence_header for t in parsed_tags)
            assert any(t.is_keyframe for t in parsed_tags)

        assert rt.stream_hub.ready is True
        assert rt.stream_hub.bytes_in > 0

        # Rooms API reflects saved room, supports rename & archive
        rooms = client.get("/api/rooms").json()
        assert len(rooms) == 1
        assert rooms[0]["room_id"] == "sim:portrait"
        assert rooms[0]["name"] == "竖屏测试间"

        renamed = client.patch("/api/rooms/sim:portrait", json={"name": "我的竖屏间"})
        assert renamed.status_code == 200
        assert renamed.json()["name"] == "我的竖屏间"

        # Disconnect portrait & verify FFmpeg subprocess is completely reaped
        disc_p = client.post("/api/session/disconnect")
        assert disc_p.status_code == 200
        assert disc_p.json()["connection_state"] == "idle"
        assert not _pid_alive(pid_p)

        # 5. Connect sim:landscape -> verify landscape geometry & clean disconnect
        conn_l = client.post("/api/session/connect", json={"room_ref": "sim:landscape"})
        assert conn_l.status_code == 200
        l_data = conn_l.json()
        assert l_data["stream"]["orientation"] == "landscape"
        assert l_data["stream"]["display_width"] > l_data["stream"]["display_height"]

        pipe_l = rt._pipe
        assert pipe_l is not None and pipe_l.pid is not None
        pid_l = pipe_l.pid

        with client.websocket_connect("/ws/stream") as ws_s2:
            first_bytes = ws_s2.receive_bytes()
            assert first_bytes[:3] == b"FLV"

        disc_l = client.post("/api/session/disconnect")
        assert disc_l.status_code == 200
        assert disc_l.json()["connection_state"] == "idle"
        assert not _pid_alive(pid_l)

        # Delete (archive) room
        del_r = client.delete("/api/rooms/sim:portrait")
        assert del_r.status_code == 200
        remaining_ids = [r["room_id"] for r in client.get("/api/rooms").json()]
        assert "sim:portrait" not in remaining_ids
        assert "sim:landscape" in remaining_ids


async def test_ingest_pipe_stop_reaps_process_without_zombies() -> None:
    from app.services.media.ingest_pipe import IngestPipe, SimStreamSpec

    pipe = IngestPipe()
    spec = SimStreamSpec(width=160, height=120, fps=15.0, bitrate_kbps=300, realtime=True)
    await pipe.start_sim(spec)
    assert pipe.pid is not None
    pid = pipe.pid
    await asyncio.wait_for(pipe.first_data_event.wait(), timeout=5.0)
    assert pipe.bytes_flv > 0
    await pipe.stop()
    assert not _pid_alive(pid)
