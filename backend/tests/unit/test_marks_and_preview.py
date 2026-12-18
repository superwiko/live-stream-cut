"""Unit & real-FFmpeg integration tests for v0.2.1 recording marks and preview media."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app.config import AppConfig
from app.core.clock import FakeClock
from app.db.database import DatabaseManager
from app.main import create_app
from app.repositories import sessions_repo
from app.services.adapters.sim import SimAdapter
from app.services.media.preview import (
    FILMSTRIP_DIR_NAME,
    PREVIEW_CACHE_DIR_NAME,
    PREVIEW_MP4_NAME,
    _map_ts_to_part,
    extract_frame_jpeg,
)
from app.services.media.slicer import RawPartSliceInput


def _wait_prebuffer(rt: Any, timeout_sec: float = 5.0) -> None:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline and not rt.master_writer.has_prebuffer:
        time.sleep(0.05)


def _wait_elapsed_ms(client: TestClient, target_ms: int, timeout_sec: float = 12.0) -> int:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        snap = client.get("/api/session/snapshot").json()
        elapsed = int(snap["elapsed_ms"])
        if elapsed >= target_ms:
            return elapsed
        time.sleep(0.08)
    snap = client.get("/api/session/snapshot").json()
    raise AssertionError(
        f"Timed out waiting for elapsed_ms >= {target_ms}; got {snap['elapsed_ms']}"
    )


def _wait_master_ready(client: TestClient, session_id: str, timeout_sec: float = 20.0) -> None:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        detail = client.get(f"/api/sessions/{session_id}").json()
        if detail["master_export_status"] == "ready":
            return
        if detail["master_export_status"] == "failed":
            raise AssertionError(f"Master export failed: {detail['master_export_error']}")
        time.sleep(0.1)
    raise AssertionError(f"Timed out waiting for master MP4 ready on {session_id}")


def _receive_ws_event(ws: Any, expected_type: str, *, max_frames: int = 40) -> dict[str, Any]:
    for _ in range(max_frames):
        msg = ws.receive_json()
        if msg.get("type") == expected_type:
            return dict(msg)
    raise AssertionError(f"Did not receive WS event {expected_type!r} within {max_frames} frames")


def test_map_ts_to_part_boundaries_and_gaps() -> None:
    p1 = RawPartSliceInput(
        part_index=1,
        file_path=Path("/tmp/part_001.flv"),
        logical_start_ms=1000,
        logical_end_ms=5000,
    )
    p2 = RawPartSliceInput(
        part_index=2,
        file_path=Path("/tmp/part_002.flv"),
        logical_start_ms=8000,
        logical_end_ms=12000,
    )

    assert _map_ts_to_part(0, []) is None
    # Before first part -> clamp to start of p1
    assert _map_ts_to_part(200, [p1, p2]) == (p1, 0)
    # Inside p1
    assert _map_ts_to_part(2500, [p1, p2]) == (p1, 1500)
    # In gap (5000..8000): 6000 is closer to p1 end (1000ms) than p2 start (2000ms)
    assert _map_ts_to_part(6000, [p1, p2]) == (p1, 4000)
    # In gap (5000..8000): 7200 is closer to p2 start (800ms) than p1 end (2200ms)
    assert _map_ts_to_part(7200, [p1, p2]) == (p2, 0)
    # Inside p2
    assert _map_ts_to_part(10500, [p1, p2]) == (p2, 2500)
    # Past last part -> clamp to end of p2
    assert _map_ts_to_part(99000, [p1, p2]) == (p2, 4000)


async def test_session_marks_repo_crud_and_legacy_fallback(tmp_path: Path) -> None:
    clock = FakeClock()
    db = DatabaseManager(data_root=tmp_path, clock=clock)
    conn = await db.connect()
    _, applied = await db.migrate()
    assert 4 in applied

    ses = await sessions_repo.create_session(
        conn,
        room_id="room_marks",
        room_ref="sim:portrait",
        room_title="打点测试",
        dir_rel_path="2026-12-18_marks",
        base_dir=str(tmp_path / "recordings"),
        orientation="portrait",
        width=320,
        height=568,
        coded_width=320,
        coded_height=568,
        status="stopped",
        clock=clock,
    )
    sid = str(ses["id"])

    # Create out-of-order marks -> list_session_marks returns ts_ms ASC, created_at ASC
    m_late = await sessions_repo.create_session_mark(
        conn, session_id=sid, kind="mark", ts_ms=5000, clock=clock
    )
    clock.advance(1.0)
    m_early = await sessions_repo.create_session_mark(
        conn, session_id=sid, kind="cut", ts_ms=1500, clip_id="clp_001", clock=clock
    )
    clock.advance(1.0)
    m_mid = await sessions_repo.create_session_mark(
        conn, session_id=sid, kind="skip", ts_ms=3000, clock=clock
    )

    listed = await sessions_repo.list_session_marks(conn, sid)
    assert [m["id"] for m in listed] == [m_early["id"], m_mid["id"], m_late["id"]]
    assert listed[0]["clip_id"] == "clp_001"

    fetched = await sessions_repo.get_session_mark(conn, m_late["id"])
    assert fetched is not None and fetched["ts_ms"] == 5000

    assert await sessions_repo.delete_session_mark(conn, sid, m_late["id"]) is True
    assert await sessions_repo.delete_session_mark(conn, sid, m_late["id"]) is False
    assert len(await sessions_repo.list_session_marks(conn, sid)) == 2
    await db.close()

    # Legacy pre-v0.2.1 session with 0 SQLite marks falls back to session.json marks
    legacy_dir = tmp_path / "recordings" / "2026-12-18_legacy"
    legacy_dir.mkdir(parents=True, exist_ok=True)
    (legacy_dir / "session.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "marks": [
                    {"id": "mrk_legacy_2", "kind": "cut", "ts_ms": 4000, "clip_id": "clp_2"},
                    {"id": "mrk_legacy_1", "kind": "skip", "ts_ms": 1000, "clip_id": None},
                ],
            }
        ),
        encoding="utf-8",
    )

    cfg = AppConfig(mode="sim", data_root=tmp_path)
    app = create_app(config=cfg, clock=clock)
    with TestClient(app) as client:
        # Insert legacy session row without marks in session_marks table
        conn2 = app.state.db.conn
        legacy_ses = client.portal.call(
            lambda: sessions_repo.create_session(
                conn2,
                room_id="legacy_room",
                room_ref="sim:portrait",
                room_title="历史场次",
                dir_rel_path="2026-12-18_legacy",
                base_dir=str(tmp_path / "recordings"),
                orientation="portrait",
                width=320,
                height=568,
                coded_width=320,
                coded_height=568,
                status="stopped",
                clock=clock,
            )
        )
        detail = client.get(f"/api/sessions/{legacy_ses['id']}").json()
        assert [m["id"] for m in detail["marks"]] == ["mrk_legacy_1", "mrk_legacy_2"]


def test_marks_and_preview_end_to_end_with_real_ffmpeg(tmp_path: Path) -> None:
    cfg = AppConfig(mode="sim", data_root=tmp_path)
    app = create_app(
        config=cfg,
        adapter_factory=lambda _ref: SimAdapter(size_override=(320, 568), fps_override=20.0),
    )

    with TestClient(app) as client:
        # Mark while not recording -> 409
        assert client.post("/api/session/mark").status_code == 409

        # Connect & start recording
        conn_resp = client.post(
            "/api/session/connect",
            json={"room_ref": "sim:portrait", "room_name": "预览与打点测试"},
        )
        assert conn_resp.status_code == 200
        _wait_prebuffer(app.state.runtime)

        start_resp = client.post("/api/session/record/start")
        assert start_resp.status_code == 200
        session_id = start_resp.json()["session_id"]

        _wait_elapsed_ms(client, 1500)

        # 1. Live preview/prepare reports recording_live; live frame extraction returns valid JPEG
        prep_live = client.post(f"/api/sessions/{session_id}/preview/prepare")
        assert prep_live.status_code == 200
        prep_live_data = prep_live.json()
        assert prep_live_data["is_recording"] is True
        assert prep_live_data["has_preview_video"] is False
        assert prep_live_data["preview_video_url"] is None
        assert prep_live_data["preview_status"] == "recording_live"
        assert prep_live_data["duration_ms"] >= 1000

        # Live preview/media is 404 while recording
        assert client.get(f"/api/sessions/{session_id}/preview/media").status_code == 404

        live_frame = client.get(f"/api/sessions/{session_id}/preview/frame?ts_ms=1000")
        assert live_frame.status_code == 200
        assert live_frame.headers["content-type"] == "image/jpeg"
        assert live_frame.headers["cache-control"] == "no-store"
        assert live_frame.content[:2] == b"\xff\xd8"

        # 2. Manual mark during active recording (default ts & explicit ts) + WS mark_added
        with client.websocket_connect("/ws/console") as ws:
            init_msg = ws.receive_json()
            assert init_msg["type"] == "init_snapshot"
            cursor_before = int(client.get("/api/session/snapshot").json()["cursor_ms"])
            assert cursor_before == 0

            # Explicit ts_ms mark
            m1_resp = client.post("/api/session/mark", json={"ts_ms": 600})
            assert m1_resp.status_code == 200
            m1 = m1_resp.json()
            assert m1["kind"] == "mark"
            assert m1["ts_ms"] == 600
            assert m1["clip_id"] is None

            ev1 = _receive_ws_event(ws, "mark_added")
            assert ev1["data"]["mark"]["id"] == m1["id"]
            assert ev1["data"]["mark"]["kind"] == "mark"
            assert ev1["data"]["cursor_ms"] == cursor_before

            # Deduplication within 200ms returns the same mark without duplicating
            m1_dup = client.post("/api/session/mark", json={"ts_ms": 750})
            assert m1_dup.status_code == 200
            assert m1_dup.json()["id"] == m1["id"]

            # Default current ts_ms mark (no body)
            m2_resp = client.post("/api/session/mark")
            assert m2_resp.status_code == 200
            m2 = m2_resp.json()
            assert m2["kind"] == "mark"
            assert m2["ts_ms"] >= 1000
            assert m2["id"] != m1["id"]

            ev2 = _receive_ws_event(ws, "mark_added")
            assert ev2["data"]["mark"]["id"] == m2["id"]
            assert ev2["data"]["cursor_ms"] == cursor_before

            # Verify cursor_ms is UNCHANGED
            snap_after_marks = client.get("/api/session/snapshot").json()
            assert snap_after_marks["cursor_ms"] == cursor_before
            assert [m["id"] for m in snap_after_marks["marks"]] == [m1["id"], m2["id"]]

            # Perform a real cut & a reset_cursor (skip) so all 3 mark kinds are persisted
            cut_resp = client.post("/api/session/cut")
            assert cut_resp.status_code == 200
            cut_clip = cut_resp.json()

            _wait_elapsed_ms(client, int(cut_clip["end_ms"]) + 400)
            skip_resp = client.post("/api/session/reset-cursor")
            assert skip_resp.status_code == 200
            skip_mark = skip_resp.json()["mark"]

        # Verify persisted in GET /api/sessions/{id}, SQLite session_marks, and session.json
        detail_live = client.get(f"/api/sessions/{session_id}").json()
        live_kinds = {m["kind"] for m in detail_live["marks"]}
        assert live_kinds == {"mark", "cut", "skip"}

        session_dir = app.state.runtime._session_dir
        assert session_dir is not None
        session_json = json.loads((session_dir / "session.json").read_text(encoding="utf-8"))
        assert len(session_json["marks"]) == len(detail_live["marks"])

        _wait_elapsed_ms(client, int(skip_mark["ts_ms"]) + 700)

        # 3. Stop recording -> test stopped-session marks CRUD & protection of cut/skip marks
        stop_resp = client.post("/api/session/record/stop", json={"export_tail": False})
        assert stop_resp.status_code == 200

        # Missing ts_ms on stopped session -> 400
        assert client.post(f"/api/sessions/{session_id}/marks", json={}).status_code == 400

        # Add manual mark on stopped session + deduplication within 200ms
        m3_resp = client.post(f"/api/sessions/{session_id}/marks", json={"ts_ms": 200})
        assert m3_resp.status_code == 200
        m3 = m3_resp.json()
        assert m3["kind"] == "mark"
        assert m3["ts_ms"] == 200

        m3_dup = client.post(f"/api/sessions/{session_id}/marks", json={"ts_ms": 350})
        assert m3_dup.status_code == 200
        assert m3_dup.json()["id"] == m3["id"]

        # Cannot delete cut or skip marks -> 409
        detail_stopped = client.get(f"/api/sessions/{session_id}").json()
        cut_mark = next(m for m in detail_stopped["marks"] if m["kind"] == "cut")
        skip_mark_db = next(m for m in detail_stopped["marks"] if m["kind"] == "skip")
        assert (
            client.delete(f"/api/sessions/{session_id}/marks/{cut_mark['id']}").status_code == 409
        )
        assert (
            client.delete(f"/api/sessions/{session_id}/marks/{skip_mark_db['id']}").status_code
            == 409
        )

        # Delete manual mark -> 200 + WS mark_removed + removed from DB & session.json
        with client.websocket_connect("/ws/console") as ws_del:
            ws_del.receive_json()
            del_resp = client.delete(f"/api/sessions/{session_id}/marks/{m3['id']}")
            assert del_resp.status_code == 200
            ev_del = _receive_ws_event(ws_del, "mark_removed")
            assert ev_del["data"] == {"session_id": session_id, "mark_id": m3["id"]}

        detail_after_del = client.get(f"/api/sessions/{session_id}").json()
        assert m3["id"] not in [m["id"] for m in detail_after_del["marks"]]
        session_json_after = json.loads((session_dir / "session.json").read_text(encoding="utf-8"))
        assert m3["id"] not in [m["id"] for m in session_json_after["marks"]]

        # Deleting missing mark -> 404
        assert client.delete(f"/api/sessions/{session_id}/marks/mrk_nonexistent").status_code == 404

        # 4. Whole-track preview MP4 prepare + 200 + HTTP Range 206 partial content
        prep_stopped = client.post(f"/api/sessions/{session_id}/preview/prepare")
        assert prep_stopped.status_code == 200
        prep_data = prep_stopped.json()
        assert prep_data["is_recording"] is False
        assert prep_data["has_preview_video"] is True
        assert prep_data["preview_status"] == "ready"
        assert prep_data["preview_video_url"] is not None
        assert prep_data["preview_video_url"].startswith(
            f"/api/sessions/{session_id}/preview/media"
        )

        preview_mp4_path = session_dir / PREVIEW_CACHE_DIR_NAME / PREVIEW_MP4_NAME
        assert preview_mp4_path.is_file() and preview_mp4_path.stat().st_size > 0

        media_full = client.get(prep_data["preview_video_url"])
        assert media_full.status_code == 200
        assert media_full.headers["content-type"] == "video/mp4"
        assert len(media_full.content) == preview_mp4_path.stat().st_size

        media_range = client.get(
            f"/api/sessions/{session_id}/preview/media",
            headers={"Range": "bytes=0-1023"},
        )
        assert media_range.status_code == 206
        assert media_range.headers["content-range"].startswith("bytes 0-1023/")
        assert len(media_range.content) == 1024

        # 5. Filmstrip generation (count=8), valid JPEG magic bytes, and cache hit on 2nd call
        fs1 = client.get(f"/api/sessions/{session_id}/preview/filmstrip?count=8")
        assert fs1.status_code == 200
        fs1_data = fs1.json()
        assert fs1_data["session_id"] == session_id
        assert fs1_data["count"] == 8
        assert len(fs1_data["thumbs"]) == 8

        for idx, thumb in enumerate(fs1_data["thumbs"]):
            assert thumb["index"] == idx
            t_resp = client.get(thumb["url"])
            assert t_resp.status_code == 200
            assert t_resp.headers["content-type"] == "image/jpeg"
            assert "max-age=3600" in t_resp.headers["cache-control"]
            assert t_resp.content[:2] == b"\xff\xd8"

        # Path traversal & non-JPEG protection on thumbs endpoint
        assert client.get(f"/api/sessions/{session_id}/preview/thumbs/meta.json").status_code == 404
        assert (
            client.get(f"/api/sessions/{session_id}/preview/thumbs/..%2Fpreview_meta.json").status_code
            in (403, 404)
        )

        # Second filmstrip call with same count must hit cache without calling extract_frame_jpeg
        with patch(
            "app.services.media.preview.extract_frame_jpeg",
            side_effect=AssertionError("expected filmstrip cache hit"),
        ):
            fs2 = client.get(f"/api/sessions/{session_id}/preview/filmstrip?count=8")
            assert fs2.status_code == 200
            assert fs2.json() == fs1_data

        # 6. Stopped-session frame extraction (including near/past end fallback)
        stopped_frame = client.get(f"/api/sessions/{session_id}/preview/frame?ts_ms=1000")
        assert stopped_frame.status_code == 200
        assert stopped_frame.headers["content-type"] == "image/jpeg"
        assert stopped_frame.content[:2] == b"\xff\xd8"

        far_frame = client.get(f"/api/sessions/{session_id}/preview/frame?ts_ms=999999")
        assert far_frame.status_code == 200
        assert far_frame.content[:2] == b"\xff\xd8"

        # 7. purge_session_raw() cleans .preview_cache/ and accounts for its freed bytes
        preview_cache_dir = session_dir / PREVIEW_CACHE_DIR_NAME
        assert preview_cache_dir.is_dir()
        cache_bytes = sum(
            f.stat().st_size for f in preview_cache_dir.rglob("*") if f.is_file()
        )
        assert cache_bytes > 0
        raw_bytes = sum(
            f.stat().st_size for f in (session_dir / "raw").glob("*.flv") if f.is_file()
        )

        purge_resp = client.post(f"/api/sessions/{session_id}/purge-raw")
        assert purge_resp.status_code == 200
        purge_data = purge_resp.json()
        assert not preview_cache_dir.exists()
        assert purge_data["freed_bytes"] >= raw_bytes + cache_bytes

        # After purging raw (and without master MP4), preview/prepare reports unavailable
        prep_purged = client.post(f"/api/sessions/{session_id}/preview/prepare")
        assert prep_purged.status_code == 200
        assert prep_purged.json()["preview_status"] == "unavailable"
        assert prep_purged.json()["has_preview_video"] is False
        assert client.get(f"/api/sessions/{session_id}/preview/media").status_code == 404


def test_preview_falls_back_to_exported_master_after_raw_purge(tmp_path: Path) -> None:
    cfg = AppConfig(mode="sim", data_root=tmp_path)
    app = create_app(
        config=cfg,
        adapter_factory=lambda _ref: SimAdapter(size_override=(320, 568), fps_override=20.0),
    )

    with TestClient(app) as client:
        assert (
            client.post(
                "/api/session/connect",
                json={"room_ref": "sim:portrait", "room_name": "整场回退测试"},
            ).status_code
            == 200
        )
        _wait_prebuffer(app.state.runtime)
        session_id = client.post("/api/session/record/start").json()["session_id"]
        _wait_elapsed_ms(client, 1500)
        stop_r = client.post("/api/session/record/stop", json={"export_tail": False})
        assert stop_r.status_code == 200

        # Export master MP4, then purge raw FLVs
        assert client.post(f"/api/sessions/{session_id}/export-master").status_code == 200
        _wait_master_ready(client, session_id)
        assert client.post(f"/api/sessions/{session_id}/purge-raw").status_code == 200

        # Preview prepare, media Range, filmstrip, and frame must all succeed using master_*.mp4
        prep = client.post(f"/api/sessions/{session_id}/preview/prepare")
        assert prep.status_code == 200
        assert prep.json()["preview_status"] == "ready"
        assert prep.json()["has_preview_video"] is True

        media = client.get(
            f"/api/sessions/{session_id}/preview/media",
            headers={"Range": "bytes=0-511"},
        )
        assert media.status_code == 206
        assert len(media.content) == 512

        fs = client.get(f"/api/sessions/{session_id}/preview/filmstrip?count=4")
        assert fs.status_code == 200
        assert fs.json()["count"] == 4
        assert client.get(fs.json()["thumbs"][0]["url"]).content[:2] == b"\xff\xd8"

        frame = client.get(f"/api/sessions/{session_id}/preview/frame?ts_ms=500")
        assert frame.status_code == 200
        assert frame.content[:2] == b"\xff\xd8"


async def test_extract_frame_jpeg_fallback_to_zero_on_tiny_file(tmp_path: Path) -> None:
    """Seeking past actual duration cleanly falls back to -ss 0 and returns valid JPEG."""
    cfg = AppConfig(mode="sim", data_root=tmp_path)
    app = create_app(
        config=cfg,
        adapter_factory=lambda _ref: SimAdapter(size_override=(320, 180), fps_override=15.0),
    )
    with TestClient(app) as client:
        conn_r = client.post("/api/session/connect", json={"room_ref": "sim:landscape"})
        assert conn_r.status_code == 200
        _wait_prebuffer(app.state.runtime)
        session_id = client.post("/api/session/record/start").json()["session_id"]
        _wait_elapsed_ms(client, 1000)
        stop_r = client.post("/api/session/record/stop", json={"export_tail": False})
        assert stop_r.status_code == 200
        session_dir = app.state.runtime._session_dir
        assert session_dir is not None
        part_path = session_dir / "raw" / "part_001.flv"
        assert part_path.is_file()

        # Deliberately pass a logical_end_ms far beyond the real file length to trigger fallback
        fake_part = RawPartSliceInput(
            part_index=1,
            file_path=part_path,
            logical_start_ms=0,
            logical_end_ms=300_000,
        )
        jpeg = await extract_frame_jpeg(parts=[fake_part], ts_ms=250_000, max_width=320)
        assert jpeg[:2] == b"\xff\xd8"
        # Ensure filmstrip cache dir constant stays aligned
        assert FILMSTRIP_DIR_NAME == "filmstrip"
        assert session_id.startswith("ses_")


def test_deleting_last_mark_on_non_active_session_updates_session_json(tmp_path: Path) -> None:
    """Deleting the only mark on a non-active session clears marks in both DB and session.json."""
    cfg = AppConfig(mode="sim", data_root=tmp_path)
    app = create_app(
        config=cfg,
        adapter_factory=lambda _ref: SimAdapter(size_override=(320, 568), fps_override=15.0),
    )
    with TestClient(app) as client:
        conn_r = client.post("/api/session/connect", json={"room_ref": "sim:portrait"})
        assert conn_r.status_code == 200
        _wait_prebuffer(app.state.runtime)
        session_id = client.post("/api/session/record/start").json()["session_id"]
        _wait_elapsed_ms(client, 1000)
        stop_r = client.post("/api/session/record/stop", json={"export_tail": False})
        assert stop_r.status_code == 200
        session_dir = app.state.runtime._session_dir
        assert session_dir is not None
        # Disconnect so session_id != rt._session_id
        assert client.post("/api/session/disconnect").status_code == 200

        m = client.post(f"/api/sessions/{session_id}/marks", json={"ts_ms": 500})
        assert m.status_code == 200
        mark_id = m.json()["id"]

        sj1 = json.loads((session_dir / "session.json").read_text(encoding="utf-8"))
        assert [x["id"] for x in sj1["marks"]] == [mark_id]

        assert client.delete(f"/api/sessions/{session_id}/marks/{mark_id}").status_code == 200
        sj2 = json.loads((session_dir / "session.json").read_text(encoding="utf-8"))
        assert sj2["marks"] == []
        assert client.get(f"/api/sessions/{session_id}").json()["marks"] == []


@pytest.mark.parametrize("bad_count", [1, 3, 33, 100])
def test_filmstrip_count_query_validation(tmp_path: Path, bad_count: int) -> None:
    cfg = AppConfig(mode="sim", data_root=tmp_path)
    app = create_app(config=cfg)
    with TestClient(app) as client:
        resp = client.get(f"/api/sessions/ses_missing/preview/filmstrip?count={bad_count}")
        assert resp.status_code == 422
